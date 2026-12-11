"""Goal planning and independent review inside the existing iteration tick.

No scheduler or model client: all reasoning happens in bound original chats.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

import desktop_iterations as it


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def create_goal(spec, turn):
    caller = it.desktop.binding(turn)
    path = it.record_path(spec['id'])
    if path.exists():
        raise ValueError('Iteration already exists; read it without resending')
    prj, policy = it.peer.policy(spec['project'])
    if not spec.get('goal') or not spec.get('scope') or spec.get('steps'):
        raise ValueError('Provide a goal and scope, not preset execution steps')
    for name in ('max_steps', 'max_attempts'):
        if type(spec.get(name)) is not int or spec[name] < 1:
            raise ValueError('Positive bounded ' + name + ' required')
    output = Path(spec['output_root']).resolve()
    if not output.is_relative_to(Path(prj['project_root']).resolve()) or output.exists():
        raise ValueError('Use a new output directory inside this formal project')
    roles = {}
    for owner in [spec['planner'], *spec['owners'].values()]:
        if owner['app'] != 'workbuddy' or not owner.get('basis'):
            raise ValueError('Goal planner/writers must be responsible existing WorkBuddy members')
        _, meta = it.peer.member(prj, policy, owner['session_id'])
        if it.af.path_key(meta['cwd']) != it.af.path_key(owner['cwd']):
            raise ValueError('Original member cwd changed')
        roles[owner['session_id']] = {'role': 'goal_owner', 'send_to_roles': []}
    reviewer = spec['reviewer']
    if reviewer['app'] != 'codex' or not reviewer.get('basis'):
        raise ValueError('Independent reviewer uses an existing project Codex inbox')
    if reviewer['session_id'] in roles or reviewer['session_id'] == caller['thread_id']:
        raise ValueError('Reviewer must be independent of planner, writers and active controller')
    it.info_sync.route(spec['project'], reviewer['session_id'])
    meta = it.desktop.transport('describe', {'app': 'codex', 'session_id': reviewer['session_id'],
        'target_cwd': reviewer['cwd'], 'marker': '', 'nonce': ''}, turn)['thread']
    if meta['kind'] != 'codex' or meta['id'] != reviewer['session_id'] or it.af.path_key(meta['cwd']) != it.af.path_key(reviewer['cwd']):
        raise ValueError('Reviewer original chat identity/cwd changed')
    # The goal owner must be able to receive its terminal result, not just enqueue work.
    # Reuse the existing own-chat listener; never copy the reviewer's connection.
    it.info_sync.route(spec['project'], caller['thread_id'])
    import sync_receiver
    receiver = sync_receiver.ensure(spec['project'], turn,
        os.environ.get('AF_SESSION_NODE') or it.shutil.which('node'))
    # Two planner submissions, then each bounded writer attempt plus independent audit.
    budget = 2 + 2 * spec['max_steps'] * spec['max_attempts']
    it.peer.configure_root(spec['project'], spec['id'], roles, spec['scope'], turn, budget)
    output.mkdir(parents=True)
    spec = {**spec, 'goal_driven': True, 'steps': [], 'task_budget': budget, 'output_root': str(output)}
    state = {'spec': spec, 'project_root': prj['project_root'], 'status': 'PLANNING',
        'created_at': it.mailbox.now(), 'created_by': {'app': 'codex', 'thread_id': caller['thread_id'], 'turn_id': turn},
        'position': 0, 'attempts': {}, 'active_task_id': None, 'accepted': [], 'history': [],
        'result_receiver': receiver}
    it.mailbox.write(path, state, exclusive=True)
    return state


def send_owner(state, owner, task_id, prompt):
    spec = state['spec']
    prj, policy, _ = it.assignment(state)
    _, meta = it.peer.member(prj, policy, owner['session_id'])
    if meta['status']['type'] != 'idle':
        return None
    try:
        it.wb.ready(owner['session_id'], spec['project'])
    except (OSError, ValueError, KeyError) as exc:
        state.update(status='WAITING_OWNER', reason=str(exc)); it.save(state)
        return None
    caller = {'thread_id': state['created_by']['thread_id'], 'origin_app': 'agentflow-dispatcher'}
    result = it.desktop._send_bound('workbuddy', owner['session_id'], spec['project'],
        'GOAL: ' + spec['goal'] + '\nSCOPE: ' + spec['scope'] + '\n' + prompt +
        '\nOnly perform this task, no delegation. Re-arm your own managed receiver before final reply.',
        owner['cwd'], state['created_by']['turn_id'], task_id, 'existing-dispatcher-goal', it.desktop.transport, caller)
    result.update(iteration_id=spec['id'], authorized_by=state['created_by'])
    it.desktop.save(result)
    return result


def verified_reply(task_id):
    if not it.desktop.record_path(task_id).exists():
        return None
    r = it.desktop.get(task_id, 'existing-dispatcher-goal-readback')
    if r.get('status') in {'FAILED_BEFORE_SEND', 'REJECTED', 'BUSY'}:
        raise ValueError('Original request did not execute: ' + r.get('reason', r['status']))
    return r if r.get('status') == 'REPLIED' and r.get('reply_verified') else None


def normalize_plan(state, plan):
    spec = state['spec']; output = Path(spec['output_root'])
    steps = plan['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= spec['max_steps']:
        raise ValueError('Plan step count is outside the goal budget')
    normalized = []; ids = set(); outputs = set()
    for s in steps:
        it.desktop.record_path(s['id'])
        artifact = (output / s['artifact']).resolve()
        if s['id'] in ids or artifact in outputs or not artifact.is_relative_to(output) or artifact.exists():
            raise ValueError('Each planned deliverable must be a unique new file inside output_root')
        if not s.get('prompt') or not s.get('acceptance'):
            raise ValueError('Each planned task needs concrete work and acceptance criteria')
        owner = spec['owners'][s['owner']]
        normalized.append({'id': s['id'], 'owner': owner, 'artifact': str(artifact),
            'prompt': s['prompt'] + '\nDeclared artifact: ' + str(artifact) +
                '\nAcceptance criteria:\n' + s['acceptance'] + '\nExisting accepted inputs are recorded in ' + str(it.record_path(spec['id'])) +
                '\nIndependent auditor will inspect actual behavior; do not invent failures or prearrange a rejection.',
            'acceptance': s['acceptance'], 'max_attempts': spec['max_attempts'],
            # The model cannot inject executable acceptance argv.
            'validate_argv': [sys.executable, '-X', 'utf8', '-B', str(Path(__file__).resolve()), 'check', str(artifact)]})
        ids.add(s['id']); outputs.add(artifact)
    return normalized


def plan_tick(state, events=None):
    spec = state['spec']
    attempt = state.setdefault('planning_attempt', 1)
    task_id = spec['id'] + '.P.A' + str(attempt)
    plan_path = Path(spec['output_root']) / ('plan.A' + str(attempt) + '.json')
    if not it.desktop.record_path(task_id).exists():
        state.update(planning_task_id=task_id, status='PLANNING'); it.save(state)
        prompt = ('You are the project planning owner. Inspect the existing project and the supplied inputs, '
            'decompose the goal yourself; do not execute or prewrite implementation artifacts. '
            'Write a JSON plan at ' + str(plan_path) + '.\nINPUTS: ' + json.dumps(spec.get('inputs', []), ensure_ascii=False) +
            '\nOUTPUT_ROOT: ' + spec['output_root'] + '\nOWNERS: ' + json.dumps(spec['owners'], ensure_ascii=False) +
            '\nAt most ' + str(spec['max_steps']) + ' ordered meaningful tasks. Select their number, dependencies and deliverables from the goal; '
            'one task per artifact, each later task may use accepted earlier artifacts. '
            'Schema: {"rationale":"reasoning summary","steps":[{"id":"short-id","owner":"owner alias",'
            '"artifact":"relative.py or relative.md or relative.json","prompt":"specific work",'
            '"acceptance":"observable behavior and relevant negative cases"}]}. '
            'Do not prescribe shell commands, model permissions or a contrived invalid first draft. '
            'All planned writes must stay within output_root. Genuine independent review follows every implementation task.')
        if state.get('planning_findings'):
            prompt += '\nCorrect the previous plan contract: ' + state['planning_findings']
        if send_owner(state, spec['planner'], task_id, prompt):
            it.event(state, 'PLANNER_DISPATCHED', events, task_id=task_id, attempt=attempt); it.save(state)
        return
    r = verified_reply(task_id)
    if not r:
        return
    try:
        plan = json.loads(plan_path.read_text(encoding='utf-8-sig'))
        steps = normalize_plan(state, plan)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if attempt == 2:
            it.finish(state, 'BLOCKED', 'Planner contract failed: ' + str(exc), events); return
        state.update(planning_attempt=2, planning_findings=str(exc)); it.save(state); return
    state['spec']['steps'] = steps
    state.update(plan_accepted={'path': str(plan_path), 'sha256': digest(plan_path),
        'task_id': task_id, 'reply_item_id': r['reply_item_id']}, status='READY')
    it.event(state, 'PLAN_ACCEPTED', events, steps=[s['id'] for s in steps], plan_sha256=digest(plan_path)); it.save(state)


def enqueue_audit(state, record, prompt):
    spec = state['spec']; reviewer = spec['reviewer']
    r = {'task_id': record['task_id'], 'iteration_id': spec['id'], 'iteration_role': 'auditor',
        'execution_mode': 'existing_desktop_session', 'app': 'codex', 'session_id': reviewer['session_id'],
        'target_cwd': reviewer['cwd'], 'project_id': spec['project'], 'project_root': state['project_root'],
        'origin_app': 'agentflow-dispatcher', 'origin_thread_id': state['created_by']['thread_id'],
        'origin_turn_id': state['created_by']['turn_id'], 'created_at': it.mailbox.now(),
        'receiver_bridge_source_thread_id': reviewer['session_id'], 'transport_mode': 'recipient_owned_project_inbox',
        'status': 'QUEUED_FOR_RECEIVER', 'delivery_verified': False, 'reply_verified': False,
        'marker': '[AGENTFLOW_DESKTOP_TASK ' + record['task_id'] + ']', 'nonce': uuid.uuid4().hex}
    r['message'] = r['marker'] + '\nAF_NONCE=' + r['nonce'] + '\n' + prompt + '\nReply in this original chat with task_id and AF_NONCE; do not send another chat a message.'
    it.mailbox.write(it.desktop.record_path(r['task_id']), r, exclusive=True)
    it.info_sync.publish(spec['project'], r['task_id'], 'Independent original-chat audit for an authorized goal iteration.',
        'agentflow-dispatcher', state['created_by']['thread_id'], target_thread_id=reviewer['session_id'])


def authorize_incoming(task, project, target):
    state = json.loads(it.record_path(task['iteration_id']).read_text(encoding='utf-8'))
    spec = state['spec']; reviewer = spec['reviewer']; audit = state.get('audit', {})
    if (state['status'] in it.TERMINAL or spec['project'] != project or task['project_id'] != project
        or target != reviewer['session_id'] or task['session_id'] != target or task['app'] != 'codex'
        or task['task_id'] != audit.get('task_id') or task['origin_thread_id'] != state['created_by']['thread_id']
        or it.af.path_key(task['project_root']) != it.af.path_key(state['project_root'])
        or it.af.path_key(task['target_cwd']) != it.af.path_key(reviewer['cwd'])):
        raise ValueError('Iteration auditor/active request binding changed')
    it.assignment(state)
    return task


def audit_tick(state, step, check, events=None):
    spec = state['spec']; artifact = Path(step['artifact'])
    audit = state.get('audit')
    if not audit:
        task_id = state['active_task_id'] + '.R'
        review_path = Path(spec['output_root']) / '.audits' / (task_id + '.json')
        review_path.parent.mkdir(exist_ok=True)
        audit = {'task_id': task_id, 'path': str(review_path), 'artifact_sha256': digest(artifact), 'local_check': check}
        state.update(audit=audit, status='WAITING_AUDIT'); it.save(state)
    if digest(artifact) != audit['artifact_sha256']:
        it.finish(state, 'BLOCKED', 'Artifact changed during independent audit', events); return None
    if not it.desktop.record_path(audit['task_id']).exists():
        prompt = ('Independent auditor for project ' + spec['project'] + ' at ' + state['project_root'] +
            '\nGOAL: ' + spec['goal'] + '\nAUTHORIZED_SCOPE: ' + spec['scope'] +
            '\nINPUTS: ' + json.dumps(spec.get('inputs', []), ensure_ascii=False) +
            '\nPLAN/ACCEPTED INPUTS/PRIOR FINDINGS: ' + str(it.record_path(spec['id'])) +
            '\nReview this step against the original goal and actual behavior: ' + step['prompt'] +
            '\nArtifact: ' + str(artifact) + '\nExpected SHA256: ' + audit['artifact_sha256'] +
            '\nRead the real artifact, inspect relevant project contracts, exercise meaningful offline cases when applicable. '
            'Do not edit the writer artifact or business/config/production files. Use temporary fixtures for execution. '
            'Do not manufacture defects to demonstrate rework. Reject genuine issues with minimal reproducible examples; '
            'accept when requirements are met. Do not delegate or start another Agent. '
            'Write only this review JSON: ' + audit['path'] +
            '\nSchema: {"task_id":"this task ID","nonce":"this AF_NONCE","artifact_sha256":"expected digest",'
            '"verdict":"ACCEPTED or CHANGES_REQUESTED","findings":"specific evidence and necessary corrections",'
            '"checks":["actual checks performed"]}. At least one actual check required. '
            'This is independent review, not implementation. Dispatcher alone sends any rework/next task.')
        enqueue_audit(state, audit, prompt)
        it.event(state, 'AUDIT_DISPATCHED', events, task_id=audit['task_id'], artifact_sha256=audit['artifact_sha256']); it.save(state)
        return None
    r = verified_reply(audit['task_id'])
    if not r:
        return None
    try:
        review = json.loads(Path(audit['path']).read_text(encoding='utf-8-sig'))
        if (review['task_id'] != audit['task_id'] or review['nonce'] != r['nonce']
            or review['artifact_sha256'] != audit['artifact_sha256'] or not review.get('checks')
            or review['verdict'] not in {'ACCEPTED', 'CHANGES_REQUESTED'} or not isinstance(review.get('findings'), str)):
            raise ValueError('Independent audit contract does not match the actual request/artifact')
        if review['verdict'] == 'CHANGES_REQUESTED' and not review['findings'].strip():
            raise ValueError('Rework must have concrete findings')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        it.finish(state, 'BLOCKED', 'Invalid auditor result: ' + str(exc), events); return None
    audit.update(verdict=review['verdict'], review_sha256=digest(audit['path']), reply_item_id=r['reply_item_id'])
    it.event(state, 'AUDIT_COMPLETED', events, **{k:v for k,v in audit.items() if k != 'local_check'})
    return {**check, 'exit_code': 0 if review['verdict'] == 'ACCEPTED' else 1,
        'output': review['findings'], 'audit_task_id': audit['task_id']}


if __name__ == '__main__':
    # Structural checks are fixed by the controller. Semantic acceptance is the independent chat's job.
    if len(sys.argv) != 3 or sys.argv[1] != 'check':
        raise SystemExit('Usage: desktop_goals.py check artifact')
    artifact = Path(sys.argv[2]); content = artifact.read_text(encoding='utf-8-sig')
    if not content.strip():
        raise SystemExit('Empty artifact')
    if artifact.suffix == '.py':
        ast.parse(content, filename=str(artifact))
    elif artifact.suffix == '.json':
        json.loads(content)
    print('Structural check passed; semantic independent audit still required')
