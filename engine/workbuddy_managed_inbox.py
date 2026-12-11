"""Original-chat receiver using WorkBuddy's managed shell completion.

Run listen INSIDE the target WorkBuddy chat with run_in_background=true.
This module never sends desktop RPC, opens a debug port, or launches an Agent.
Production routing requires a verified same-chat nonce response and live receiver.
"""
import argparse
import hashlib
import json
import os
import re
import time
import uuid
import subprocess
import sys
import tempfile
from pathlib import Path
import agentflow as af
import native_desktop as native
import file_mailbox as mailbox


def base(sid):
    uuid.UUID(sid)
    return af.TASK_DIR / 'wb-managed-inbox' / sid


def log_path(sid):
    paths = list((native.WB_HOME / 'projects').glob('*/' + sid + '.jsonl'))
    if len(paths)>1:
        # Existing directory junctions can leave an archived transcript alongside
        # the current one. Bind to the actual canonical native cwd, never mtime.
        cwd=str(af.normalize_dir(meta(sid)['cwd'])).replace('\\','/')
        key=cwd.replace(':','').replace('/','-').casefold()
        paths=[p for p in paths if p.parent.name.casefold()==key]
    if len(paths) != 1:
        raise ValueError('Exact original session transcript not uniquely located')
    return paths[0]


def meta(sid):
    # Read-only formal session metadata, not the paused transport.
    return native.workbuddy_preflight(sid)['thread']


def ready(sid, project):
    root = base(sid)
    state = json.loads((root / 'receiver.json').read_text(encoding='utf-8'))
    prj = af.resolve_project(project)
    if state['session_id'] != sid or state['project_id'] != prj['project_id']:
        raise ValueError('Original managed receiver binding differs')
    if not state.get('process_start') or af.pid_identity(state['pid']) != state['process_start']:
        raise ValueError('Original managed receiver is not alive; do not spawn a substitute')
    if state.get('protocol_version', 1) >= 2:
        age = mailbox.elapsed_ms(state.get('heartbeat_at'), mailbox.now())
        if age is None or age > 120_000:
            raise ValueError('Original managed receiver heartbeat stale')
    if state.get('protocol_version', 1) >= 3:
        if af.pid_identity(state.get('supervisor_pid')) != state.get('supervisor_start') or not state.get('supervisor_start'):
            raise ValueError('Original managed task supervisor no longer alive')
    return state


def health_path(sid):
    uuid.UUID(sid)
    return af.TASK_DIR / 'receiver-health' / ('workbuddy-' + sid + '.json')


def receiver_health(sid, project, inspect_native=False):
    """Machine health is separate from immutable business messages and never wakes a model."""
    try:
        state = ready(sid, project)
        return {'session_id': sid, 'project_id': project, 'status': 'READY',
                'available': True, 'pid': state['pid'], 'heartbeat_at': state.get('heartbeat_at'),
                'protocol_version': state.get('protocol_version', 1),
                'supervisor_pid': state.get('supervisor_pid'), 'restart_count': state.get('restart_count', 0)}
    except (OSError, ValueError, KeyError) as exc:
        reason_type = type(exc).__name__
        # Our binding/liveness errors explain what stopped; a bare ValueError hid it.
        reason = str(exc)
    try:
        last = json.loads(health_path(sid).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        last = {}
    status = 'NEEDS_REARM'
    if last.get('project_id') == project and last.get('phase') == 'PROCESSING':
        age = mailbox.elapsed_ms(last.get('updated_at'), mailbox.now())
        if age is not None and age < 60_000:
            status = 'WORKING_OR_REARMING'
    if inspect_native:
        try:
            if meta(sid)['status']['type'] == 'active':
                status = 'WORKING_OR_REARMING'  # Includes a v1 receiver being upgraded.
        except (OSError, ValueError, KeyError):
            status = 'APP_UNAVAILABLE'
    diagnostic = {}
    try:
        supervisor = json.loads((base(sid) / 'supervisor.json').read_text(encoding='utf-8'))
        if supervisor.get('project_id') == project:
            diagnostic = {k: supervisor[k] for k in ('status', 'last_worker_exit') if k in supervisor}
    except (OSError, ValueError):
        pass
    return {'session_id': sid, 'project_id': project, 'status': status,
            'available': False, 'reason': reason, 'reason_type': reason_type,
            'last_phase': last.get('phase'), 'supervisor': diagnostic}


def verified(sid, project):
    if not sid or not project:
        return False
    try:
        v = json.loads((base(sid) / 'verified.json').read_text(encoding='utf-8'))
        proof = json.loads((af.TASK_DIR / 'desktop' / (v['probe_task_id'] + '.json')).read_text(encoding='utf-8'))
        prj = af.resolve_project(project)
        return (v.get('status') == 'VERIFIED' and v['session_id'] == sid and v['project_id'] == project
                and proof.get('session_id') == sid and proof.get('project_id') == project
                and af.path_key(v['project_root']) == af.path_key(prj['project_root'])
                and af.path_key(proof['project_root']) == af.path_key(prj['project_root'])
                and af.path_key(v['target_cwd']) == af.path_key(proof['target_cwd'])
                and proof.get('status') == 'REPLIED' and proof.get('reply_verified') is True
                and proof.get('delivery_kind') == 'original_managed_shell_completion')
    except (OSError, ValueError, KeyError):
        return False


def capability():
    sessions = []
    for path in (af.TASK_DIR / 'wb-managed-inbox').glob('*/verified.json'):
        try:
            v = json.loads(path.read_text(encoding='utf-8'))
            if not verified(v['session_id'], v['project_id']):
                continue
            entry = {k: v[k] for k in ('session_id', 'project_id', 'target_cwd')}
            try:
                state = ready(v['session_id'], v['project_id'])
                if af.path_key(state['target_cwd']) != af.path_key(v['target_cwd']) or af.path_key(meta(v['session_id'])['cwd']) != af.path_key(v['target_cwd']):
                    raise ValueError('Original receiver cwd changed')
                entry.update(ready=True, receiver_pid=state['pid'])
            except (OSError, ValueError, KeyError):
                entry['ready'] = False
                entry['health'] = receiver_health(v['session_id'], v['project_id'], inspect_native=True)
            sessions.append(entry)
        except (OSError, ValueError, KeyError):
            continue
    if not sessions:
        return None
    available = any(s['ready'] for s in sessions)
    return {'available': available, 'status': 'MANAGED_RECEIVER_READY' if available else 'MANAGED_RECEIVER_NOT_ARMED',
            'mode': 'existing_desktop_managed_shell', 'verified_sessions': sessions,
            'legacy_debug_bridge_paused': True}


def describe(sid, project):
    thread = meta(sid)
    try:
        state = ready(sid, project)
    except FileNotFoundError:
        raise ValueError('WORKBUDDY_MANAGED_RECEIVER_NOT_READY: original session receiver is not armed for this project') from None
    if af.path_key(state['target_cwd']) != af.path_key(thread['cwd']):
        raise ValueError('Managed receiver cwd no longer matches the original chat')
    return {'thread': thread, 'native_binding': {'mode': 'managed_shell_completion',
        'receiver_id': state['receiver_id'], 'receiver_pid': state['pid'],
        'receiver_start': state['process_start'], 'log_offset': log_path(sid).stat().st_size,
        'log_path': str(log_path(sid))}}


def send(record):
    state = ready(record['session_id'], record['project_id'])
    binding = record['native_binding']
    if binding['receiver_id'] != state['receiver_id']:
        raise ValueError('Original receiver changed before queueing')
    if af.path_key(state['target_cwd']) != af.path_key(record['target_cwd']):
        raise ValueError('Managed receiver cwd differs from explicit target')
    if af.path_key(meta(record['session_id'])['cwd']) != af.path_key(record['target_cwd']):
        raise ValueError('Original session cwd changed')
    path = base(record['session_id']) / (record['task_id'] + '.request.json')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', record['task_id']):
        raise ValueError('Invalid task ID')
    if path.with_suffix('.claimed').exists():
        raise ValueError('Task already claimed; never replay')
    request = {k: record[k] for k in ('task_id', 'session_id', 'project_id', 'project_root',
        'target_cwd', 'marker', 'nonce', 'message')}
    request['receiver_id'] = state['receiver_id']
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return {'status': 'SUBMITTED_UNCONFIRMED', 'queued_at': mailbox.now(), 'delivery_verified': False,
            'reply_verified': False, 'managed_request_queued': True}


def poll(record):
    sid = record['session_id']; thread = meta(sid)
    path = log_path(sid); offset = record['native_binding']['log_offset']
    if record['native_binding'].get('log_path') and af.path_key(path)!=af.path_key(record['native_binding']['log_path']):
        raise ValueError('Original transcript binding changed; no automatic path fallback')
    if path.stat().st_size < offset:
        raise ValueError('Original transcript truncated; no delivery claim')
    # Require a genuine visible final response in the exact original transcript.
    # No queued/claimed file, reasoning or tool output is promoted to REPLIED.
    delivered_turns = set()
    delivered_at = {}
    for row in transcript_rows(path, offset):
        if row.get('sessionId') != sid:
            continue
        request_id = (row.get('providerData') or {}).get('conversationRequestId')
        if row.get('type') == 'function_call_result' and row.get('name') == 'TaskOutput' and row.get('status') == 'completed':
            visible = json.dumps(row.get('output'), ensure_ascii=False)
            if request_id and record['marker'] in visible and record['nonce'] in visible:
                delivered_turns.add(request_id)
                delivered_at[request_id] = mailbox.native_time(row.get('timestamp'))
        if row.get('role') != 'assistant' or row.get('type') != 'message':
            continue
        blocks = row.get('content') or []
        text = '\n'.join(b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'output_text')
        has_tools = any(isinstance(b, dict) and b.get('type') in ('function_call', 'tool_use') for b in blocks)
        final_usage = bool((row.get('message') or {}).get('usage'))
        if (row.get('status') == 'completed' and final_usage and not has_tools
                and request_id in delivered_turns and thread['status']['type'] == 'idle'
                and record['nonce'] in text and record['task_id'] in text):
            return {'status': 'REPLIED', 'delivery_verified': True, 'reply_verified': True,
                    'reply': text[:8000], 'reply_item_id': row.get('id'),
                    'native_delivery_at': delivered_at.get(request_id),
                    'native_reply_at': mailbox.native_time(row.get('timestamp')),
                    'destination_turn_id': request_id,
                    'delivery_kind': 'original_managed_shell_completion', 'thread': thread}
    return {'status': 'DELIVERED' if delivered_turns else 'SUBMITTED_UNCONFIRMED',
            'delivery_verified': bool(delivered_turns), 'reply_verified': False,
            'native_delivery_at': next((v for v in delivered_at.values() if v), None),
            'destination_turn_id': sorted(delivered_turns)[0] if delivered_turns else None, 'thread': thread}


def transcript_rows(path, offset):
    # Stream the actual task tail: a long job must not hide its final beyond 2 MB.
    with path.open('rb') as f:
        f.seek(offset)
        for line in f:
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row
            except ValueError:
                continue


def transport(operation, record, origin_turn_id=''):
    if record.get('app') != 'workbuddy':
        raise ValueError('Only the exact original WorkBuddy session is supported')
    if operation == 'describe':
        return describe(record['session_id'], record['project_id'])
    if operation == 'send':
        return send(record)
    if operation == 'poll':
        return poll(record)
    raise ValueError('Unsupported managed inbox operation')


def listen(project, sid, lease=None):
    actual = os.environ.get('CODEBUDDY_SESSION_ID', '')
    if actual != sid:
        raise ValueError('Start through the original WorkBuddy chat managed Bash/PowerShell tool; actual CODEBUDDY_SESSION_ID must match')
    thread = meta(sid); prj = af.resolve_project(project)
    root = base(sid); root.mkdir(parents=True, exist_ok=True)
    import msvcrt
    with (root / 'receiver.lock').open('a+b') as lock:
        lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        state = {'session_id': sid, 'project_id': prj['project_id'], 'target_cwd': thread['cwd'],
                 'pid': os.getpid(), 'process_start': af.pid_identity(os.getpid()),
                 'receiver_id': lease['receiver_id'] if lease else uuid.uuid4().hex, 'status': 'LISTENING_UNVERIFIED',
                 'protocol_version': 2, 'heartbeat_at': mailbox.now()}
        if lease:
            if lease['session_id'] != sid or lease['project_id'] != prj['project_id'] or af.pid_identity(lease['pid']) != lease['process_start']:
                raise ValueError('Managed parent identity no longer matches')
            state.update(protocol_version=3, supervisor_pid=lease['pid'],
                         supervisor_start=lease['process_start'], restart_count=lease['restart_count'])
        path = root / 'receiver.json'
        temp = path.with_suffix('.tmp'); temp.write_text(json.dumps(state), encoding='utf-8'); os.replace(temp, path)
        with mailbox.DirectorySignal(root) as signal:
            state['wait_backend'] = signal.mode
            mailbox.write(health_path(sid), {**state, 'phase': 'WAITING', 'updated_at': mailbox.now()})
            last_heartbeat = 0.0
            try:
                while True:
                    if time.monotonic() - last_heartbeat >= 10:
                        state['heartbeat_at'] = mailbox.now()
                        mailbox.write(path, state)
                        mailbox.write(health_path(sid), {**state, 'phase': 'WAITING', 'updated_at': mailbox.now()})
                        last_heartbeat = time.monotonic()
                    for request in sorted(root.glob('*.request.json')):
                        try:
                            data = json.loads(request.read_text(encoding='utf-8'))
                            if not isinstance(data, dict):
                                raise ValueError('Invalid request shape')
                        except (OSError, ValueError):
                            state['last_bad_request'] = request.name
                            continue  # A malformed file must not kill the original receiver.
                        if data.get('receiver_id') != state['receiver_id'] or data.get('session_id') != sid or data.get('project_id') != prj['project_id']:
                            continue  # Never take an old receiver's uncertain work.
                        if not isinstance(data.get('message'), str) or not data.get('task_id'):
                            state['last_bad_request'] = request.name
                            continue
                        os.rename(request, request.with_suffix('.claimed'))
                        mailbox.write(health_path(sid), {**state, 'phase': 'PROCESSING',
                            'task_id': data['task_id'], 'updated_at': mailbox.now()})
                        print(data['message'], flush=True)
                        print('\n保持本原聊天与原权限，最终回复必须带task_id及nonce。完成后立即用原生run_in_background=true续接同一收件命令。'
                              '接收器自动更新机器健康文件，不要另发纯READY通知；业务成果照常同步。不要另建Agent或轮询TaskOutput。', flush=True)
                        return
                    signal.wait(5)  # Event wakeup; timeout reconciles missed events and heartbeat.
            finally:
                path.unlink(missing_ok=True)


def claimed_for(root, receiver_id):
    """A consumed request is uncertain until the native original-chat readback proves it."""
    matches=[]
    for path in root.glob('*.request.claimed'):
        try:
            item=json.loads(path.read_text(encoding='utf-8'))
            if item.get('receiver_id') == receiver_id:
                matches.append(item)
        except (OSError, ValueError, AttributeError):
            raise ValueError('Claim receipt unreadable; cannot safely restart')
    return matches


def supervise(project, sid):
    """Same original managed shell owns child recovery; never starts another AI Agent."""
    if os.environ.get('CODEBUDDY_SESSION_ID') != sid:
        raise ValueError('Supervisor must be started by the actual original chat')
    thread=meta(sid); prj=af.resolve_project(project)
    root=base(sid); root.mkdir(parents=True,exist_ok=True)
    import msvcrt
    with (root/'supervisor.lock').open('a+b') as lock:
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        lease={'session_id':sid,'project_id':prj['project_id'],'target_cwd':thread['cwd'],
               'pid':os.getpid(),'process_start':af.pid_identity(os.getpid()),
               'receiver_id':uuid.uuid4().hex,'restart_count':0,'status':'STARTING'}
        path=root/'supervisor.json'
        child=None
        try:
            while True:
                lease.update(status='LISTENING',heartbeat_at=mailbox.now())
                mailbox.write(path,lease)
                # Output is held until exit, preserving one original native completion notification.
                with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                    child=subprocess.Popen([sys.executable,'-X','utf8','-B',str(Path(__file__).resolve()),
                        'listen','--project',prj['project_id'],'--session',sid,'--worker'],
                        stdin=subprocess.DEVNULL,stdout=output,stderr=errors,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    lease.update(worker_pid=child.pid,heartbeat_at=mailbox.now());mailbox.write(path,lease)
                    heartbeat=time.monotonic()
                    while child.poll() is None:
                        if time.monotonic()-heartbeat >= 5:
                            lease['heartbeat_at']=mailbox.now();mailbox.write(path,lease)
                            heartbeat=time.monotonic()
                        time.sleep(.2)
                    output.seek(0);text=output.read().decode('utf-8',errors='replace')
                    errors.seek(0, 2); error_size = errors.tell()
                    errors.seek(max(0, error_size - 4096)); error_tail = errors.read()
                # Keep exit evidence, not raw stderr, prompts or environment values.
                names = re.findall(rb'(?m)^([A-Za-z_][A-Za-z_0-9]*(?:Error|Exception)|KeyboardInterrupt):', error_tail)
                lease['last_worker_exit'] = {
                    'code': child.returncode, 'at': mailbox.now(),
                    'stderr_bytes': error_size,
                    'stderr_tail_sha256': hashlib.sha256(error_tail).hexdigest(),
                    'exception_type': names[-1].decode('ascii') if names else None}
                mailbox.write(path, lease)
                claims=claimed_for(root,lease['receiver_id'])
                if child.returncode == 0 and len(claims)==1 and all(claims[0].get(k) and claims[0][k] in text for k in ['marker','nonce','task_id']):
                    lease.update(status='TASK_RETURNED',task_id=claims[0]['task_id'])
                    print(text,flush=True)
                    return
                if claims:
                    lease.update(status='DELIVERY_UNKNOWN',task_id=claims[0].get('task_id'))
                    print('原托管收件器已领取任务但输出未确认。不得执行或重放；保留原记录核对，不把本诊断当收件成功。',flush=True)
                    return 2
                lease['restart_count']+=1
                if lease['restart_count']>3:
                    lease['status']='NEEDS_ORIGINAL_REARM'
                    print('原托管收件子进程连续退出，有界恢复已用尽。请本原聊天按接收器技能检查实际错误后续接；不重放业务任务、不另开Agent。',flush=True)
                    return 1
                lease.update(status='RECOVERING',heartbeat_at=mailbox.now());mailbox.write(path,lease)
                time.sleep(2**(lease['restart_count']-1))
        finally:
            lease['heartbeat_at']=mailbox.now();mailbox.write(path,lease)
            if lease['status'] in {'NEEDS_ORIGINAL_REARM', 'DELIVERY_UNKNOWN'}:
                mailbox.write(health_path(sid), {**lease, 'phase': lease['status'],
                                               'updated_at': mailbox.now()})
            # Native task cancellation owns its process tree. Never detach a replacement task.
            if child is not None and child.poll() is None:
                child.terminate()


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=['listen']); p.add_argument('--project', required=True)
    p.add_argument('--session', required=True)
    p.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.worker:
        lease=json.loads((base(a.session)/'supervisor.json').read_text(encoding='utf-8'))
        listen(a.project,a.session,lease)
    else:
        raise SystemExit(supervise(a.project,a.session))
