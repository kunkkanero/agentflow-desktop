"""Bounded original-chat iterations, ticked ONLY by the existing Dispatcher.

No loop, scheduler, model client or desktop connection is created here.
The controlling chat binds original owners and acceptance commands once.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import agentflow as af
import desktop_sessions as desktop
import file_mailbox as mailbox
import info_sync
import workbuddy_managed_inbox as wb
import workbuddy_peer as peer


TERMINAL = {'ACCEPTED', 'BLOCKED'}


def record_path(plan_id):
    desktop.record_path(plan_id)  # Reuse existing ID/path validation.
    return af.TASK_DIR / 'iterations' / (plan_id + '.json')


def create(spec, origin_turn_id):
    caller = desktop.binding(origin_turn_id)
    path = record_path(spec['id'])
    if path.exists():
        raise ValueError('Iteration already exists; inspect it, never reseed or replay')
    prj, policy = peer.policy(spec['project'])
    if not spec.get('goal') or not spec.get('scope') or not spec.get('steps'):
        raise ValueError('Goal, authorized scope and ordered steps required')
    roles, outputs = {}, set()
    for step in spec['steps']:
        desktop.record_path(step['id'])
        owner = step['owner']
        if owner['app'] != 'workbuddy':
            raise ValueError('This increment supports existing WorkBuddy owners; no background fallback')
        _, meta = peer.member(prj, policy, owner['session_id'])
        if af.path_key(meta['cwd']) != af.path_key(owner['cwd']) or not owner.get('basis'):
            raise ValueError('Original owner cwd and responsibility evidence required')
        roles[owner['session_id']] = {'role': 'project_owner', 'send_to_roles': []}
        artifact = Path(step['artifact']).resolve()
        if not artifact.is_relative_to(Path(prj['project_root']).resolve()) or artifact in outputs:
            raise ValueError('Each step must have its own artifact inside the formal project')
        if artifact.exists():
            raise ValueError('Use a new output path; do not overwrite an existing delivery')
        outputs.add(artifact)
        argv = step.get('validate_argv')
        if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x for x in argv):
            raise ValueError('Explicit acceptance argv required; commands never come from agent replies')
        if type(step.get('max_attempts', 1)) is not int or step.get('max_attempts', 1) < 1:
            raise ValueError('Positive bounded attempt count required')
    budget = sum(s.get('max_attempts', 1) for s in spec['steps'])
    peer.configure_root(spec['project'], spec['id'], roles, spec['scope'], origin_turn_id, budget)
    state = {'spec': spec, 'project_root': prj['project_root'], 'status': 'READY',
             'created_at': mailbox.now(), 'created_by': {'app': 'codex',
             'thread_id': caller['thread_id'], 'turn_id': origin_turn_id},
             'position': 0, 'attempts': {}, 'active_task_id': None,
             'accepted': [], 'history': []}
    mailbox.write(path, state, exclusive=True)
    return state


def save(state):
    state['updated_at'] = mailbox.now()
    state['last_dispatcher_pid'] = os.getpid()
    mailbox.write(record_path(state['spec']['id']), state)


def event(state, name, events=None, **fields):
    entry = {'at': mailbox.now(), 'event': name, 'dispatcher_pid': os.getpid(), **fields}
    state['history'].append(entry)
    if events:
        events.write('DESKTOP_ITERATION_' + name, iteration=state['spec']['id'], **fields)


def assignment(state):
    spec = state['spec']
    prj, policy = peer.policy(spec['project'])
    root = policy.get('root_assignments', {}).get(spec['id'], {})
    if spec['id'] not in policy.get('authorized_roots', []):
        raise ValueError('Iteration authorization was closed or removed')
    if root.get('scope') != spec['scope'] or root.get('authorized_by', {}).get('thread_id') != state['created_by']['thread_id']:
        raise ValueError('Iteration owner/scope changed; no automatic rerouting')
    if root['max_tasks'] != spec.get('task_budget', sum(s.get('max_attempts', 1) for s in spec['steps'])):
        raise ValueError('Iteration task budget changed')
    return prj, policy, root


def notify(state):
    if state.get('notification'):
        return
    spec = state['spec']
    summary = ('Original-chat iteration ' + spec['id'] + ': ' + state['status'] + '.\n'
               'Goal: ' + spec['goal'] + '\nResult record: ' + str(record_path(spec['id'])) +
               '\nAccepted steps: ' + str(len(state['accepted'])) + '/' + str(len(spec['steps'])) +
               '\n' + state.get('reason', 'Completed and independently checked by the bound acceptance commands.') +
               '\nDo not rerun this completed iteration or replay its original requests.')
    try:
        receipt = info_sync.publish(spec['project'], 'ITERRET-' + spec['id'], summary,
            'agentflow-dispatcher', files=[x['artifact'] for x in state['accepted']],
            target_thread_id=state['created_by']['thread_id'])
        state['notification'] = receipt
        state.pop('notification_error', None)
    except (OSError, ValueError) as exc:
        state['notification_error'] = str(exc)
    save(state)


def close_grant(state):
    if state.get('grant_closed'):
        return
    # Close only this task's grant, preserving all other roots and the audit trail.
    with peer.project_lock('_policy'):
        config = json.loads(peer.POLICY_PATH.read_text(encoding='utf-8'))
        roots = config['projects'][state['spec']['project']].get('authorized_roots', [])
        if state['spec']['id'] in roots:
            roots.remove(state['spec']['id'])
            mailbox.write(peer.POLICY_PATH, config)
    state['grant_closed'] = True
    save(state)


def finish(state, status, reason='', events=None):
    state.update(status=status, reason=reason, completed_at=mailbox.now())
    event(state, status, events, reason=reason)
    save(state)
    close_grant(state)
    notify(state)


def validate(step, state):
    try:
        proc = subprocess.run(step['validate_argv'], cwd=state['project_root'],
            capture_output=True, encoding='utf-8', errors='replace', timeout=30,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return {'exit_code': proc.returncode, 'output': (proc.stdout + proc.stderr)[-2400:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'exit_code': None, 'output': type(exc).__name__ + ': acceptance command could not complete'}


def tick(state, events=None):
    if state['status'] in TERMINAL:
        close_grant(state)
        if not state.get('notification'):
            notify(state)
        return
    spec = state['spec']
    prj, policy, root = assignment(state)
    if spec.get('goal_driven'):
        import desktop_goals
        if not state.get('plan_accepted'):
            desktop_goals.plan_tick(state, events)
            return
    step = spec['steps'][state['position']]
    owner = step['owner']
    _, meta = peer.member(prj, policy, owner['session_id'])
    if owner['session_id'] not in root['roles']:
        raise ValueError('Step owner is outside this authorized iteration')
    task_id = state.get('active_task_id')
    if task_id and desktop.record_path(task_id).exists():
        result = desktop.get(task_id, 'existing-dispatcher-iteration-readback')
        if result.get('status') in {'FAILED_BEFORE_SEND', 'REJECTED', 'BUSY'}:
            finish(state, 'BLOCKED', 'Original send did not execute: ' + result.get('reason', result['status']), events)
            return
        if not result.get('reply_verified') or result.get('status') != 'REPLIED':
            # Includes UNKNOWN: get is read-only, and this branch NEVER sends again.
            return
        check = dict(state['audit']['local_check']) if state.get('audit') else validate(step, state)
        artifact = Path(step['artifact'])
        check.update(step=step['id'], task_id=task_id, attempt=state['attempts'][step['id']],
                     reply_item_id=result.get('reply_item_id'))
        if check['exit_code'] == 0 and not artifact.is_file():
            check.update(exit_code=1, output='Acceptance returned zero but the declared artifact is absent')
        if not state.get('audit'):
            event(state, 'VALIDATED', events, **check)
        if check['exit_code'] == 0 and spec.get('reviewer'):
            import desktop_goals
            check = desktop_goals.audit_tick(state, step, check, events)
            if check is None:
                return
        if check['exit_code'] == 0:
            accepted = {'step': step['id'], 'task_id': task_id, 'artifact': str(artifact),
                        'sha256': hashlib.sha256(artifact.read_bytes()).hexdigest(), 'accepted_at': mailbox.now()}
            if state.get('audit'):
                accepted['audit'] = state.pop('audit')
            state['accepted'].append(accepted)
            state.update(position=state['position'] + 1, active_task_id=None, status='READY')
            event(state, 'STEP_ACCEPTED', events, **accepted)
            if state['position'] == len(spec['steps']):
                finish(state, 'ACCEPTED', events=events)
            else:
                save(state)  # The next Dispatcher tick, not a human message, advances it.
            return
        if check['exit_code'] is None:
            finish(state, 'BLOCKED', check['output'], events)
            return
        if artifact.is_file():
            archive = record_path(spec['id']).parent / spec['id'] / (task_id + artifact.suffix)
            archive.parent.mkdir(parents=True, exist_ok=True)
            if not archive.exists():
                shutil.copy2(artifact, archive)
            check['archived_artifact'] = str(archive)
        if state['attempts'][step['id']] >= step.get('max_attempts', 1):
            finish(state, 'BLOCKED', 'Bounded rework exhausted: ' + check['output'], events)
            return
        state.update(active_task_id=None, status='READY', rework=check)
        state.pop('audit', None)
        event(state, 'REWORK_REQUESTED', events, step=step['id'], previous_task=task_id, findings=check['output'])
        save(state)
        return
    # Reserve before sending. On recovery, an existing task record is only read;
    # absent record proves _send_bound never reached its pre-network reservation.
    if meta['status']['type'] != 'idle':
        if state['status'] != 'WAITING_OWNER':
            state.update(status='WAITING_OWNER', reason='Original owner is busy; not replaced')
            save(state)
        return
    try:
        wb.ready(owner['session_id'], spec['project'])
    except (OSError, ValueError, KeyError) as exc:
        if state.get('reason') != str(exc):
            state.update(status='WAITING_OWNER', reason=str(exc))
            save(state)
        return
    for accepted in state['accepted']:
        if hashlib.sha256(Path(accepted['artifact']).read_bytes()).hexdigest() != accepted['sha256']:
            finish(state, 'BLOCKED', 'Accepted input changed before the dependent step', events)
            return
    if not task_id:
        attempt = state['attempts'].get(step['id'], 0) + 1
        task_id = spec['id'] + '.S' + str(state['position'] + 1) + '.A' + str(attempt)
        desktop.record_path(task_id)
        state['attempts'][step['id']] = attempt
        state.update(active_task_id=task_id, status='DISPATCHING')
        save(state)
    attempt = state['attempts'][step['id']]
    prompt = ('ITERATION=' + spec['id'] + '\nSTEP=' + step['id'] + '\nITERATION_ATTEMPT=' + str(attempt) +
        '\nGOAL:\n' + spec['goal'] + '\nAUTHORIZED_SCOPE:\n' + spec['scope'] + '\nTASK:\n' + step['prompt'] +
        '\nOnly this original project owner should execute this bounded task. Do not redispatch, start agents or resume old work. '
        'Before final reply, re-arm your own original managed receiver using run_in_background=true. '
        'The Dispatcher verifies the artifact and sends any rework or next item; do not run later steps yourself.')
    if state.get('rework', {}).get('step') == step['id']:
        prompt += '\nREWORK of ' + state['rework']['task_id'] + '\nAcceptance findings (apply to this revision):\n' + state['rework']['output']
    caller = {'thread_id': state['created_by']['thread_id'], 'origin_app': 'agentflow-dispatcher'}
    result = desktop._send_bound('workbuddy', owner['session_id'], spec['project'], prompt,
        owner['cwd'], state['created_by']['turn_id'], task_id, 'existing-dispatcher-iteration',
        desktop.transport, caller)
    result.update(iteration_id=spec['id'], iteration_step=step['id'], iteration_attempt=attempt,
                  authorized_by=state['created_by'])
    desktop.save(result)
    state.update(status='WAITING_REPLY', reason='Waiting for the same original chat final reply')
    event(state, 'DISPATCHED', events, step=step['id'], task_id=task_id, attempt=attempt,
          owner=owner['session_id'], transport_status=result['status'])
    save(state)


def service(module_dir, events=None):
    if Path(module_dir).resolve() != Path(__file__).resolve().parent:
        raise ValueError('Existing Dispatcher agentflow module binding differs')
    outcomes = []
    with peer.project_lock('_iterations'):
        for path in sorted((af.TASK_DIR / 'iterations').glob('*.json')):
            state = json.loads(path.read_text(encoding='utf-8'))
            try:
                tick(state, events)
            except Exception as exc:
                # Leave the reserved request intact. Next tick can inspect it, not replay it.
                state['last_error'] = type(exc).__name__ + ': ' + str(exc)
                save(state)
                if events:
                    events.write('DESKTOP_ITERATION_ERROR', iteration=state['spec']['id'], error=state['last_error'])
            outcomes.append({'id': state['spec']['id'], 'status': state['status']})
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('create'); add.add_argument('--file', required=True); add.add_argument('--turn', required=True)
    goal = sub.add_parser('goal'); goal.add_argument('--file', required=True); goal.add_argument('--turn', required=True)
    get = sub.add_parser('status'); get.add_argument('id')
    args = parser.parse_args()
    if args.command == 'goal':
        from desktop_goals import create_goal
        value = create_goal(json.loads(Path(args.file).read_text(encoding='utf-8')), args.turn)
    elif args.command == 'create':
        value = create(json.loads(Path(args.file).read_text(encoding='utf-8')), args.turn)
    else:
        value = json.loads(record_path(args.id).read_text(encoding='utf-8'))
    print(json.dumps(value, ensure_ascii=True))


if __name__ == '__main__':
    main()
