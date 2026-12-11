"""Receiver-owned local inbox listener; no model polling, app launch or debug port.

The actual Codex chat starts this process with its own inherited desktop connection.
The connection stays in memory only. WorkBuddy only publishes ordinary inbox files.
"""
import argparse
import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
import completion_notify
import info_sync
import sys
import file_mailbox as mailbox


def now():
    return datetime.now(timezone.utc).isoformat()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def deliver(binding, message, node):
    try:
        r = subprocess.run([str(node), str(Path(__file__).with_name('sync_info_notify_bridge.cjs'))],
            input=json.dumps({'binding': binding, 'message': message}, ensure_ascii=True),
            capture_output=True, encoding='utf-8', timeout=55,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        result = json.loads(r.stdout)
        if result.get('status') not in {'WAITING_IDLE', 'DELIVERED', 'REPLIED', 'SUBMITTED_UNCONFIRMED', 'UNKNOWN', 'REJECTED', 'FAILED_BEFORE_SEND'}:
            raise ValueError('Invalid receiver bridge result')
        return result if message.get('control_task') else {k: v for k, v in result.items() if k != 'reply'}
    except Exception as e:
        return {'status': 'UNKNOWN', 'reason': type(e).__name__}


class Receiver:
    def __init__(self, project, binding, node, transport=deliver):
        self.prj, self.target = info_sync.route(project, os.environ.get('CODEX_THREAD_ID'))
        if os.environ.get('CODEX_THREAD_ID') != self.target or binding.get('thread_id') != self.target:
            raise ValueError('Actual receiver must match this project route')
        self.binding, self.node, self.transport = binding, node, transport
        self.states = info_sync.af.TASK_DIR / 'sync-notifications'
        self.states.mkdir(parents=True, exist_ok=True)

    def scan(self):
        current, target = info_sync.route(self.prj['project_id'], self.target)
        if target != self.target or current['project_root'] != self.prj['project_root']:
            raise ValueError('Receiver route changed; explicit rebind required')
        outcomes = []
        for path in sorted(info_sync.inbox().glob('*.json')):
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(record, dict):
                    continue
            except (OSError, ValueError):
                continue  # A bad file must not stop all other project messages.
            if record.get('project_id') != self.prj['project_id'] or record.get('target_thread_id') != self.target:
                continue
            mid = record.get('message_id')
            from session_control import incoming
            try:
                if incoming(self.prj['project_id'], mid, self.target):
                    continue  # Separate authorized task state machine; ordinary information never becomes a task.
            except (OSError,ValueError,KeyError):
                continue
            try:
                if info_sync.message_path(mid) != path:
                    continue
            except ValueError:
                continue
            state = self.states / (mid + '.json')
            if state.exists():
                try:
                    old = json.loads(state.read_text(encoding='utf-8'))
                    if not isinstance(old, dict) or old.get('message_id') != mid or not old.get('status'):
                        continue
                except (OSError, ValueError):
                    continue  # Existing uncertain state is never overwritten or replayed.
                if path.with_suffix('.read').exists() and old.get('status') != 'ACKNOWLEDGED':
                    self.ack_event(old); write(state, old)
                continue  # Includes unknown/rejected attempts: never replay.
            if path.with_suffix('.read').exists():
                continue
            event = {'message_id': mid, 'project_id': self.prj['project_id'],
                     'target_thread_id': self.target, 'nonce': uuid.uuid4().hex,
                     'status': 'SENDING', 'claimed_at': now(), 'published_at': record.get('created_at')}
            write(state, event)  # Claimed before any native request.
            event['send_started_at'] = now(); started = time.perf_counter()
            outcome = self.transport(self.binding, event, self.node)
            event.update(send_returned_at=now(), send_call_ms=round((time.perf_counter()-started)*1000,3))
            event.update(outcome, updated_at=now())
            if outcome.get('delivery_verified'):
                event['first_delivery_observed_at'] = now()
            event['publish_to_notification_ms'] = mailbox.elapsed_ms(event.get('published_at'), event.get('first_delivery_observed_at'))
            if path.with_suffix('.read').exists():
                self.ack_event(event)
            write(state, event); outcomes.append(event)
        return outcomes

    def scan_control(self):
        """Use only this recipient's connection; defer BUSY, never replay uncertain sends."""
        import desktop_sessions as desktop
        import session_control
        _,current_target=info_sync.route(self.prj['project_id'],self.target)
        if current_target!=self.target:raise ValueError('Controller inbox binding changed')
        outcomes=[]
        for path in sorted(info_sync.inbox().glob('*.json')):
            try:
                message=json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(message,dict) or message.get('project_id')!=self.prj['project_id'] or message.get('target_thread_id')!=self.target:
                    continue
                task=session_control.incoming(self.prj['project_id'],message['message_id'],self.target)
                if not task:continue
                if task['status']=='REPLIED':
                    session_control.return_result(task)
                    continue
                if task['status'] in {'FAILED_BEFORE_SEND','REJECTED','BUSY'}:continue
                state=self.states/(message['message_id']+'.json')
                old=json.loads(state.read_text(encoding='utf-8')) if state.exists() else {}
                operation='send' if not old or old.get('status')=='WAITING_IDLE' else 'poll'
                event={**old,'message_id':message['message_id'],'project_id':self.prj['project_id'],
                    'target_thread_id':self.target,'control_task':task,'operation':operation,
                    'nonce':task['nonce'],'status':'SENDING' if operation=='send' else old.get('status','UNKNOWN')}
                # Claim precedes the call. A crash here leads only to poll, never resend.
                write(state,event)
                if operation=='send':task.setdefault('send_started_at',now())
                started=time.perf_counter(); outcome=self.transport(self.binding,event,self.node)
                if outcome.get('status')=='WAITING_IDLE':
                    event.update(status='WAITING_IDLE',updated_at=now());write(state,event);continue
                if operation=='send':
                    task.update(send_returned_at=now(),send_call_ms=round((time.perf_counter()-started)*1000,3))
                for key in ('status','reason','send_accepted','delivery_verified','reply_verified','delivery_kind',
                            'destination_turn_id','destination_turn_status','reply','reply_item_id',
                            'target_turn_started_at','target_turn_completed_at','target_turn_duration_ms'):
                    if key in outcome:task[key]=outcome[key]
                if task['status']=='QUEUED_FOR_RECEIVER':task['status']='SUBMITTED_UNCONFIRMED'
                task['updated_at']=now();desktop.save(task)
                event.pop('control_task',None)
                event.update(status=task['status'],updated_at=now())
                write(state,event);outcomes.append({'message_id':message['message_id'],'status':task['status']})
            except (OSError,ValueError,KeyError):
                continue
        return outcomes

    def ack_event(self, event):
        at = info_sync.ack_time(event['message_id'])
        event.update(status='ACKNOWLEDGED')
        if at:
            event.setdefault('acknowledged_at', at)
            event['publish_to_ack_ms'] = mailbox.elapsed_ms(event.get('published_at'), at)

    def scan_health(self):
        """One alert per sustained outage; normal re-arms are silent machine state."""
        import workbuddy_managed_inbox as wb
        if info_sync.route(self.prj['project_id'])[1] != self.target:
            return []  # Additional task recipients do not duplicate primary health alerts.
        outcomes = []
        for path in (info_sync.af.TASK_DIR / 'wb-managed-inbox').glob('*/verified.json'):
            try:
                v = json.loads(path.read_text(encoding='utf-8'))
                if v.get('project_id') != self.prj['project_id'] or not wb.verified(v['session_id'], v['project_id']):
                    continue
                current = wb.receiver_health(v['session_id'], v['project_id'], inspect_native=True)
                saved = self.states / ('health-workbuddy-' + v['session_id'] + '.json')
                old = json.loads(saved.read_text(encoding='utf-8')) if saved.exists() else {}
                state = {**old, 'session_id': v['session_id'], 'project_id': v['project_id'],
                         'status': current['status'], 'checked_at': now()}
                if current['status'] == 'READY':
                    state.pop('first_unhealthy_at', None); state.pop('alert_message_id', None)
                    state.pop('alert_summary', None)
                elif current['status'] != 'WORKING_OR_REARMING':
                    state.setdefault('first_unhealthy_at', now())
                    age = mailbox.elapsed_ms(state['first_unhealthy_at'], now())
                    if age is not None and age >= 30_000 and (not state.get('alert_message_id') or
                            not info_sync.message_path(state['alert_message_id']).exists()):
                        mid = state.get('alert_message_id') or 'RX-HEALTH-' + uuid.uuid4().hex[:16]
                        # Record the ID first. An uncertain publication is reconciled, never re-sent under another ID.
                        state['alert_message_id'] = mid
                        state.setdefault('alert_summary', '原WorkBuddy托管收件器持续不可用：'+current['status']+
                            '。仅为接收器健康告警；不是业务派工或重放授权。保留待办，由原聊天自身续接收件；不要恢复CDP/RPC或新建Agent。')
                        write(saved, state)
                        info_sync.publish(v['project_id'], mid, state['alert_summary'],
                            'agentflow-health', v['session_id'])
                        outcomes.append({'message_id': mid, 'status': 'HEALTH_ALERT_QUEUED'})
                write(saved, state)
            except (OSError, ValueError, KeyError):
                continue
        return outcomes


def receiver_paths(project):
    prj, actual = info_sync.receiver(project, 'codex')
    base = info_sync.af.TASK_DIR / 'sync-notifications'; base.mkdir(parents=True, exist_ok=True)
    return prj, actual, base / ('receiver-' + actual + '.status'), base / ('receiver-' + actual + '.stop')


def health(project):
    prj, actual, path, stop = receiver_paths(project)
    sup_alive = False
    try:
        sup = json.loads(path.with_suffix('.supervisor').read_text(encoding='utf-8'))
        if sup.get('target_thread_id') != actual or sup.get('project_id') != prj['project_id']:
            raise ValueError('Supervisor binding changed')
        sup_alive = bool(sup.get('process_start') and info_sync.af.pid_identity(sup['pid']) == sup['process_start'])
    except (OSError, ValueError, KeyError):
        sup = {}
    try:
        s = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'status': 'STARTING' if sup_alive else 'NOT_RUNNING', 'healthy': False,
                'alive': False, 'target_thread_id': actual, 'supervisor_alive': sup_alive,
                'supervisor_pid': sup.get('pid')}
    if s.get('target_thread_id') != actual or s.get('project_id') != prj['project_id']:
        raise ValueError('Existing receiver status has a different project/chat binding')
    identity = info_sync.af.pid_identity(s['pid'])
    alive = identity is not None and (not identity or not s.get('process_start') or s['process_start'] == identity)
    matches = bool(identity and s.get('process_start') == identity)
    age = mailbox.elapsed_ms(s.get('heartbeat_at'), now())
    healthy = matches and age is not None and age < 120_000 and s.get('status') == 'LISTENING'
    return {'target_thread_id': actual, 'project_id': prj['project_id'], 'pid': s['pid'],
            'alive': alive, 'identity_matches': matches, 'healthy': healthy,
            'status': s.get('status') if healthy else ('NEEDS_REBIND' if alive else 'NOT_RUNNING'),
            'heartbeat_at': s.get('heartbeat_at'), 'heartbeat_age_ms': age,
            'wait_backend': s.get('wait_backend'), 'stop_requested': stop.exists(),
            'supervisor_alive': sup_alive, 'supervisor_pid': sup.get('pid'),
            'restart_count': sup.get('restart_count', 0)}


def verify_connection(binding, node):
    probe = subprocess.run([str(node), str(Path(__file__).with_name('codex_session_bridge.cjs'))],
        input=json.dumps({'operation': 'describe', 'binding': binding, 'session_id': binding['thread_id']}),
        capture_output=True, encoding='utf-8', timeout=20,
        env={**os.environ, 'ELECTRON_RUN_AS_NODE': '1'},
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    thread = json.loads(probe.stdout).get('thread', {})
    if thread.get('id') != binding['thread_id'] or thread.get('kind') != 'codex':
        raise ValueError('Actual receiving desktop connection could not be verified')


def ensure(project, turn, node, restart=False):
    """Restore this actual Codex chat's listener, never an app or another chat."""
    prj, actual, status_path, stop = receiver_paths(project)
    b = completion_notify.binding(actual, turn, 'sync-receiver-ensure@' + str(os.getpid()))
    # Read-only native preflight on the actual caller connection, before local lifecycle changes.
    verify_connection(b, node)
    import msvcrt
    with status_path.with_suffix('.start.lock').open('a+b') as lock:
        lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            old = health(project)
            if old['healthy'] and not restart:
                return {**old, 'action': 'ALREADY_RUNNING'}
            if old.get('supervisor_alive') and not old.get('alive') and not restart:
                return {**old, 'action': 'SUPERVISOR_RECOVERING_NO_DUPLICATE'}
            owned = []
            if old.get('alive') or old.get('supervisor_alive'):
                for pid in [old.get('pid') if old.get('alive') else None,
                            old.get('supervisor_pid') if old.get('supervisor_alive') else None]:
                    if pid:
                        owned.append((pid, info_sync.af.pid_identity(pid)))
                if any(not identity for pid, identity in owned):
                    return {**old, 'action': 'PROCESS_IDENTITY_UNCONFIRMED_NO_RESTART'}
                stop.touch(exist_ok=True)
                deadline = time.monotonic() + 8
                while any(info_sync.af.pid_identity(pid) == ident for pid, ident in owned) and time.monotonic() < deadline:
                    time.sleep(.1)
                if any(info_sync.af.pid_identity(pid) == ident for pid, ident in owned):
                    return {**old, 'action': 'STOPPING_NO_DUPLICATE_STARTED'}
            stop.unlink(missing_ok=True)
            cmd = [sys.executable, '-X', 'utf8', '-B', str(Path(__file__).resolve()),
                   '--project', prj['project_id'], '--turn', turn, '--node', str(node), '--supervise']
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True,
                creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                current = health(project)
                if current.get('supervisor_pid') == proc.pid and current['healthy']:
                    return {**current, 'action': 'STARTED_OWN_RECEIVER'}
                if proc.poll() is not None:
                    break
                time.sleep(.1)
            return {'status': 'START_UNCONFIRMED', 'healthy': False, 'pid': proc.pid,
                    'action': 'INSPECT_EXISTING_PROCESS_DO_NOT_SPAWN_AGAIN'}
        finally:
            lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def supervise(project, turn, node):
    """Bounded local worker recovery. Connection remains inherited in memory only."""
    prj, actual, status, stop = receiver_paths(project)
    import msvcrt
    with status.with_suffix('.supervisor.lock').open('a+b') as lock:
        lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        state = {'pid': os.getpid(), 'process_start': info_sync.af.pid_identity(os.getpid()),
                 'target_thread_id': actual, 'project_id': prj['project_id'],
                 'restart_count': 0, 'status': 'SUPERVISING'}
        child = None
        try:
            while not stop.exists():
                cmd = [sys.executable, '-X', 'utf8', '-B', str(Path(__file__).resolve()),
                       '--project', prj['project_id'], '--turn', turn, '--node', str(node)]
                child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                state.update(worker_pid=child.pid, heartbeat_at=now(), status='SUPERVISING')
                write(status.with_suffix('.supervisor'), state)
                while child.poll() is None:
                    state['heartbeat_at'] = now(); write(status.with_suffix('.supervisor'), state)
                    time.sleep(1)
                if stop.exists():
                    break
                state['restart_count'] += 1
                if state['restart_count'] > 3:
                    state['status'] = 'REQUIRES_DESKTOP_REBIND'; break
                state['status'] = 'RECOVERING_LOCAL_WORKER'
                write(status.with_suffix('.supervisor'), state)
                deadline = time.monotonic() + 2 ** (state['restart_count'] - 1)
                while not stop.exists() and time.monotonic() < deadline:
                    time.sleep(.1)
        finally:
            if child is not None and child.poll() is None:
                stop.touch(exist_ok=True)  # Graceful worker stop; never terminate an app.
            if state['status'] != 'REQUIRES_DESKTOP_REBIND':
                state['status'] = 'STOPPED'
            state['heartbeat_at'] = now(); write(status.with_suffix('.supervisor'), state)


def receiver_status(project):
    result = {'codex': health(project), 'workbuddy': []}
    import workbuddy_managed_inbox as wb
    for path in (info_sync.af.TASK_DIR / 'wb-managed-inbox').glob('*/verified.json'):
        try:
            v = json.loads(path.read_text(encoding='utf-8'))
            if v.get('project_id') == project and wb.verified(v['session_id'], project):
                result['workbuddy'].append(wb.receiver_health(v['session_id'], project, inspect_native=True))
        except (OSError, ValueError, KeyError):
            continue
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--turn', required=True, help='Actual origin turn from read_thread')
    parser.add_argument('--node', required=True)
    parser.add_argument('--ensure', action='store_true')
    parser.add_argument('--health', action='store_true')
    parser.add_argument('--restart', action='store_true', help='Gracefully replace only this chat-owned listener')
    parser.add_argument('--supervise', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    actual = os.environ.get('CODEX_THREAD_ID')
    if not actual:
        raise ValueError('Start from the actual receiving Codex chat')
    if args.health:
        print(json.dumps(receiver_status(args.project), ensure_ascii=True)); return
    if args.ensure:
        print(json.dumps(ensure(args.project, args.turn, args.node, args.restart), ensure_ascii=True)); return
    if args.supervise:
        supervise(args.project, args.turn, args.node); return
    binding = completion_notify.binding(actual, args.turn, 'sync-receiver@' + str(os.getpid()))
    verify_connection(binding, args.node)
    receiver = Receiver(args.project, binding, Path(args.node))
    base = info_sync.af.TASK_DIR / 'sync-notifications'
    status = base / ('receiver-' + actual + '.status')
    stop = base / ('receiver-' + actual + '.stop')
    # OS releases the lifetime lock after process exit; duplicate receivers cannot run.
    import msvcrt
    with (base / ('receiver-' + actual + '.lock')).open('a+b') as lock:
        lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        state = {'pid': os.getpid(), 'process_start': info_sync.af.pid_identity(os.getpid()),
                 'protocol_version': 2, 'project_id': receiver.prj['project_id'],
                 'target_thread_id': actual, 'origin_turn_id': args.turn,
                 'started_at': now(), 'status': 'LISTENING', 'model_polling': False}
        with mailbox.DirectorySignal(info_sync.inbox()) as signal:
            state['wait_backend'] = signal.mode
            try:
                while not stop.exists():
                    state.update(heartbeat_at=now())
                    write(status, state)
                    try:
                        receiver.scan_health()
                        events = receiver.scan_control() + receiver.scan()
                        if events:
                            state['last_events'] = [{k: e[k] for k in ('message_id', 'status')} for e in events]
                            state['updated_at'] = now()
                            if any(e['status'] in {'UNKNOWN','REJECTED','FAILED_BEFORE_SEND'} for e in events):
                                state.update(status='DEGRADED', reason='NATIVE_DELIVERY_NOT_CONFIRMED')
                    except (OSError, ValueError, KeyError) as exc:
                        state.update(status='DEGRADED', reason=type(exc).__name__)
                    write(status, state)
                    signal.wait(5)  # OS event wakeup plus bounded reconciliation; no model polling.
            except Exception as e:
                state.update(status='STOPPED_ERROR', reason=type(e).__name__, updated_at=now())
                write(status, state)
                raise
        state.update(status='STOPPED', updated_at=now()); write(status, state)


if __name__ == '__main__':
    main()
