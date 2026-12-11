"""Project-authorized native principals; Codex inbound uses its OWN receiver.

No desktop connection is published, copied or impersonated. Same local-user
trust boundary as the existing peer policy; not an OS security sandbox.
"""
import json
import os
import uuid
from pathlib import Path
import agentflow as af
import desktop_sessions as desktop
import file_mailbox as mailbox
import info_sync
import workbuddy_peer as peer
import workbuddy_managed_inbox as wb
import native_desktop as native


def policy(project):
    prj, p = peer.policy(project)
    return prj, p


def caller(project):
    prj, p = policy(project)
    # A native environment identifies the caller; AF_CONTROLLER alone does not.
    candidates = [(app, os.environ.get(key, '')) for app, key in (
        ('workbuddy', 'CODEBUDDY_SESSION_ID'),
        ('antigravity', 'ANTIGRAVITY_CONVERSATION_ID')) if os.environ.get(key)]
    if len(candidates) != 1:
        raise ValueError('One actual WorkBuddy/Antigravity native caller required')
    app, sid = candidates[0]; uuid.UUID(sid)
    grant = p.get('controllers', {}).get(sid, {})
    if grant.get('app') != app or not grant.get('enabled'):
        raise ValueError('Native caller is not an enabled project controller')
    if app == 'workbuddy':
        source, member, turn = peer.sender(prj, p)
        meta = wb.meta(source)
    else:
        meta = native.describe_agy(sid)['thread']
        if meta['status']['type'] != 'active':
            raise ValueError('Antigravity command must run inside its active original chat')
        # Bind the read-only transcript frontier, not a made-up Codex turn.
        turn = 'agy-step-' + str(native.max_step(sid))
    cwd = meta.get('cwd', '')
    if bool(cwd) != bool(grant.get('cwd')) or (cwd and af.path_key(cwd) != af.path_key(grant['cwd'])):
        raise ValueError('Controller original cwd changed')
    return prj, p, {'thread_id': sid, 'origin_app': app, 'origin_turn_id': turn}, grant


def configure_root(project, root, roles, scope, max_tasks=8):
    prj, p, source, grant = caller(project)
    desktop.record_path(root)
    if not isinstance(scope, str) or not scope.strip() or len(scope) > 4000:
        raise ValueError('Explicit task scope required')
    if type(max_tasks) is not int or not 1 <= max_tasks <= int(grant.get('max_tasks', 8)):
        raise ValueError('Controller task budget exceeded')
    allowed = set(grant.get('targets', [])) | {source['thread_id']}
    if not isinstance(roles, dict) or source['thread_id'] not in roles or set(roles) - allowed:
        raise ValueError('Task roles must stay within this controller target grant')
    names = set()
    for role in roles.values():
        if not isinstance(role, dict) or not isinstance(role.get('role'), str) or not role['role'].strip():
            raise ValueError('Named task roles required')
        names.add(role['role'])
    for role in roles.values():
        edges = role.get('send_to_roles', [])
        if not isinstance(edges, list) or any(not isinstance(x, str) for x in edges) or set(edges) - names:
            raise ValueError('Role edge outside this task')
    value = {'roles': roles, 'scope': scope.strip(), 'max_tasks': max_tasks,
             'authorized_by': {'app': source['origin_app'], 'thread_id': source['thread_id'],
                               'turn_id': source['origin_turn_id']}}
    with peer.project_lock('_policy'):
        config = json.loads(peer.POLICY_PATH.read_text(encoding='utf-8'))
        current = config['projects'][prj['project_id']]
        if current.get('controllers', {}).get(source['thread_id']) != grant:
            raise ValueError('Controller grant changed')
        old = current.get('root_assignments', {}).get(root)
        if old:
            if root not in current.get('authorized_roots', []) or any(old.get(k) != value[k] for k in ('roles','scope','max_tasks')) or old['authorized_by']['thread_id'] != source['thread_id']:
                raise ValueError('Existing/closed root cannot change its roles or owner')
            return {'status': 'REUSED', 'root_task_id': root}
        if desktop.record_path(root).exists():
            raise ValueError('Existing/unknown task ID cannot authorize a new root')
        current.setdefault('root_assignments', {})[root] = value
        current.setdefault('authorized_roots', []).append(root)
        mailbox.write(peer.POLICY_PATH, config)
    return {'status': 'CONFIGURED', 'root_task_id': root, 'origin_app': source['origin_app']}


def authorize(prj, p, source, grant, app, sid, cwd, root):
    if not grant.get('enabled') or grant.get('app')!=source['origin_app']:
        raise ValueError('Controller grant was disabled or changed')
    target = p.get('control_targets', {}).get(sid, {})
    if target.get('app') != app or sid not in grant.get('targets', []):
        raise ValueError('Target is outside this project controller grant')
    if sid == source['thread_id']:
        raise ValueError('Self dispatch forbidden')
    if bool(cwd) != bool(target.get('cwd')) or (cwd and af.path_key(cwd) != af.path_key(target['cwd'])):
        raise ValueError('Exact registered target cwd required')
    assignment = p.get('root_assignments', {}).get(root, {})
    if root not in p.get('authorized_roots', []) or assignment.get('authorized_by', {}).get('thread_id') != source['thread_id'] or assignment['authorized_by'].get('app') != source['origin_app']:
        raise ValueError('Explicit original-controller root assignment required')
    roles = assignment['roles']
    if source['thread_id'] not in roles or sid not in roles or roles[sid]['role'] not in roles[source['thread_id']].get('send_to_roles', []):
        raise ValueError('Target role edge not authorized')
    return assignment


def send(app, sid, project, prompt, cwd, root, task_id, instance):
    prj, p, source, grant = caller(project)
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 12000 or not instance:
        raise ValueError('Bounded prompt and explicit controller instance required')
    uuid.UUID(sid)
    with peer.project_lock(prj['project_id']):
        # Reload after acquiring the same project task lock as the existing peers.
        prj, p = policy(project)
        grant = p.get('controllers', {}).get(source['thread_id'], {})
        assignment = authorize(prj, p, source, grant, app, sid, cwd, root)
        count = 0
        for path in (af.TASK_DIR/'desktop').glob('*.json'):
            try: r = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError): continue
            if isinstance(r, dict) and r.get('control_root') == root: count += 1
        if count >= assignment['max_tasks']:
            raise ValueError('Controller root task budget exhausted')
        bound_prompt = ('ROOT_TASK=' + root + '\nTASK_SCOPE:\n' + assignment['scope'] +
                        '\nYOUR_ROLE=' + assignment['roles'][sid]['role'] + '\n\n' + prompt)
        if app != 'codex':
            source = {**source, 'control_root': root}
            return desktop._send_bound(app, sid, project, bound_prompt, cwd,
                source['origin_turn_id'], task_id, instance, desktop.transport, source)
        _, receiver = info_sync.route(project, sid)
        if receiver != sid:
            raise ValueError('Codex target must own the existing project inbox; no fallback')
        path = desktop.record_path(task_id); path.parent.mkdir(parents=True, exist_ok=True)
        record = {'task_id': task_id, 'execution_mode': 'existing_desktop_session',
            'app': app, 'session_id': sid, 'target_cwd': cwd, 'project_id': prj['project_id'],
            'project_root': prj['project_root'], 'origin_app': source['origin_app'],
            'origin_thread_id': source['thread_id'], 'origin_turn_id': source['origin_turn_id'],
            'controller_instance': instance, 'control_root': root, 'created_at': mailbox.now(),
            'transport_mode': 'recipient_owned_project_inbox', 'receiver_bridge_source_thread_id': sid,
            'status': 'QUEUED_FOR_RECEIVER', 'delivery_verified': False, 'reply_verified': False,
            'marker': '[AGENTFLOW_DESKTOP_TASK '+task_id+']', 'nonce': uuid.uuid4().hex}
        record['message'] = (record['marker']+'\nAF_NONCE='+record['nonce']+
            '\n项目：'+prj['project_id']+'\n正式目录：'+prj['project_root']+
            '\n原主控：'+source['origin_app']+'/'+source['thread_id']+
            '\n这是项目授权的原会话协作任务，保持本聊天模型/审批，不新建替身。\n'+bound_prompt+
            '\n请直接在本聊天给出最终结果并带回task_id和AF_NONCE；主控读取记录，不另行回派。')
        mailbox.write(path, record, exclusive=True)
        try:
            info_sync.publish(project, task_id, '原会话主控任务；按当前项目授权和角色核验后执行。',
                              source['origin_app'], source['thread_id'], target_thread_id=sid)
        except Exception:
            record.update(status='FAILED_BEFORE_SEND', reason='Inbox publication failed; inspect before retry')
            desktop.save(record); raise
        return record


def incoming(project, message_id, target):
    """Revalidate persisted project grants at the receiving side; never trust a title."""
    path = desktop.record_path(message_id)
    if not path.exists(): return None
    r = json.loads(path.read_text(encoding='utf-8'))
    if isinstance(r, dict) and r.get('iteration_role') == 'auditor':
        from desktop_goals import authorize_incoming
        return authorize_incoming(r, project, target)
    if not isinstance(r, dict) or not r.get('control_root'): return None
    prj, p = policy(project)
    if r.get('app') != 'codex' or r.get('session_id') != target or r.get('project_id') != prj['project_id'] or af.path_key(r['project_root']) != af.path_key(prj['project_root']):
        raise ValueError('Inbound controller task project/target mismatch')
    source = {'thread_id': r['origin_thread_id'], 'origin_app': r['origin_app']}
    grant = p.get('controllers', {}).get(source['thread_id'], {})
    if not grant.get('enabled') or grant.get('app') != source['origin_app']:
        raise ValueError('Controller is disabled or changed')
    authorize(prj, p, source, grant, 'codex', target, r['target_cwd'], r['control_root'])
    return r


def return_result(task):
    """Existing receiver returns a genuine final to the original native controller once."""
    if task.get('status')!='REPLIED' or not task.get('reply_verified'):return None
    if task.get('iteration_role') == 'auditor':return None  # Existing Dispatcher consumes this final.
    prj,p=policy(task['project_id'])
    source=task['origin_thread_id']; app=task['origin_app']
    grant=p.get('controllers',{}).get(source,{})
    if not grant.get('enabled') or grant.get('app')!=app or task['control_root'] not in p.get('authorized_roots',[]):return None
    callback='CTRLRET-'+task['task_id']
    if len(callback)>96:
        import hashlib
        callback='CTRLRET-'+hashlib.sha256(task['task_id'].encode()).hexdigest()[:40]
    if desktop.record_path(callback).exists():
        return desktop.get(callback,'recipient-readback')  # Read only, including UNKNOWN.
    if app=='workbuddy':
        meta=wb.meta(source)
        if meta['status']['type']!='idle' or not wb.verified(source,prj['project_id']):return None
        try:wb.ready(source,prj['project_id'])
        except (OSError,ValueError,KeyError):return None
    else:
        meta=native.describe_agy(source)['thread']
        if meta['status']['type']!='idle':return None
    prompt=('CONTROLLER_RESULT_INFORMATION: task '+task['task_id']+' has a verified final in original '+task['app']+' chat '+task['session_id']+'.\n'
        'Original result record: '+str(desktop.record_path(task['task_id']))+'\n'
        'Read the final and artifacts, assess within your original root scope. This receipt is not new business authorization. '
        'Do not replay UNKNOWN or start replacement chats. If this is a TEST, only confirm the result and stop; otherwise follow the authorized root scope. '
        'WorkBuddy: re-arm your own managed receiver before final reply.\n'+task.get('reply','')[:6500])
    return desktop._send_bound(app,source,prj['project_id'],prompt,grant['cwd'],'recipient-result-event',
        callback,'existing-receiver-control-return',desktop.transport,
        {'thread_id':task['session_id'],'origin_app':'agentflow-receiver'})


if __name__ == '__main__':
    import argparse
    a = argparse.ArgumentParser(description=__doc__); s = a.add_subparsers(dest='command', required=True)
    c=s.add_parser('configure-root'); c.add_argument('--project', required=True); c.add_argument('--id',required=True)
    c.add_argument('--roles-file',required=True); c.add_argument('--scope-file',required=True); c.add_argument('--max-tasks',type=int,default=8)
    opts=a.parse_args()
    print(json.dumps(configure_root(opts.project,opts.id,json.loads(Path(opts.roles_file).read_text(encoding='utf-8-sig')),
        Path(opts.scope_file).read_text(encoding='utf-8-sig'),opts.max_tasks),ensure_ascii=True))
