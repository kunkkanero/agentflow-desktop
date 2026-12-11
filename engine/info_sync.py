"""Local project-bound information inbox. No desktop transport or model calls."""
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
import agentflow as af
import file_mailbox as mailbox

ROUTES_PATH = Path(__file__).with_name('sync_routes.json')
ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$')


def route(project, target_thread_id=None):
    prj = af.resolve_project(project)
    entries = json.loads(ROUTES_PATH.read_text(encoding='utf-8'))['routes']
    matches = [x for x in entries if x['project_id'] == prj['project_id']]
    if len(matches) != 1:
        raise ValueError('No unique information-sync receiver registered for this project; no fallback')
    target = matches[0]['target_thread_id']
    if target_thread_id and target_thread_id != target:
        extra=matches[0].get('task_receivers', [])
        if not isinstance(extra,list) or target_thread_id not in extra:
            raise ValueError('No explicit project binding for this task receiver; no fallback')
        target = target_thread_id
    uuid.UUID(target)
    return prj, target


def inbox():
    return af.TASK_DIR / 'sync'


def message_path(message_id):
    if not isinstance(message_id, str) or not ID.fullmatch(message_id):
        raise ValueError('Invalid message_id')
    return inbox() / (message_id + '.json')


def publish(project, message_id, summary, source_app, source_session_id='', files=None, target_thread_id=None):
    prj, target = route(project, target_thread_id) if target_thread_id else route(project)
    path = message_path(message_id)
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 12000:
        raise ValueError('summary must contain 1-12000 characters')
    if not source_app or source_app == 'unspecified':
        raise ValueError('Configured sender identity required')
    if source_session_id:
        uuid.UUID(source_session_id)
    files = files or []
    if not isinstance(files, list) or len(files) > 20:
        raise ValueError('files must be a list of at most 20 existing project files')
    root = Path(prj['project_root']).resolve()
    paths = []
    for value in files:
        p = Path(value)
        p = (p if p.is_absolute() else root / p).resolve()
        if not p.is_relative_to(root) or not p.is_file():
            raise ValueError('Referenced file must exist inside the bound project')
        paths.append(str(p))
    data = dict(message_id=message_id, kind='information_only', project_id=prj['project_id'],
                project_root=str(root), target_thread_id=target, source_app=source_app,
                source_session_id_declared=source_session_id, summary=summary, files=paths,
                automatic_execution=False)
    inbox().mkdir(parents=True, exist_ok=True)
    # Serialize the entire record before exclusive publication. Same IDs cannot
    # overwrite; matching retries return the existing receipt without duplicating.
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    record = {**data, 'created_at': datetime.now(timezone.utc).isoformat()}
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        try:
            os.link(temp, path)
        except FileExistsError:
            old = json.loads(path.read_text(encoding='utf-8'))
            if any(old.get(k) != v for k, v in data.items()):
                raise ValueError('message_id already exists with different content')
    finally:
        temp.unlink(missing_ok=True)
    return {'message_id': message_id, 'project_id': prj['project_id'],
            'target_thread_id': target, 'status': 'READ' if path.with_suffix('.read').exists() else 'QUEUED',
            'chat_woken': False, 'receipt_path': str(path)}


def receiver(project, controller):
    if controller != 'codex' or not os.environ.get('CODEX_THREAD_ID'):
        raise ValueError('Actual receiving Codex chat context required')
    prj, target = route(project, os.environ['CODEX_THREAD_ID'])
    if os.environ['CODEX_THREAD_ID'] != target:
        raise ValueError('This project inbox belongs to another Codex chat')
    return prj, target


def read(project, controller, unread_only=True, limit=20):
    prj, target = receiver(project, controller)
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError('limit must be 1-100')
    messages = []
    for path in inbox().glob('*.json'):
        try:
            item = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(item, dict) or not all(k in item for k in ['project_id','target_thread_id','message_id','created_at']):
            continue
        if item['project_id'] == prj['project_id'] and item['target_thread_id'] == target:
            seen = path.with_suffix('.read').exists()
            if not unread_only or not seen:
                messages.append({**item, 'status': 'READ' if seen else 'QUEUED'})
    messages.sort(key=lambda x: (x['created_at'], x['message_id']))
    return {'project_id': prj['project_id'], 'target_thread_id': target,
            'messages': messages[:limit], 'remaining': max(0, len(messages) - limit)}


def acknowledge(project, message_id, controller):
    prj, target = receiver(project, controller)
    path = message_path(message_id)
    item = json.loads(path.read_text(encoding='utf-8'))
    if item['project_id'] != prj['project_id'] or item['target_thread_id'] != target:
        raise ValueError('Message does not belong to this project/chat')
    marker = path.with_suffix('.read')
    try:
        mailbox.write(marker, {'message_id': message_id, 'project_id': prj['project_id'],
            'target_thread_id': target, 'acknowledged_at': mailbox.now()}, exclusive=True)
    except FileExistsError:
        pass
    at = ack_time(message_id)
    return {'message_id': message_id, 'status': 'READ', 'business_accepted': False,
            'acknowledged_at': at, 'published_to_ack_ms': mailbox.elapsed_ms(item.get('created_at'), at)}


def ack_time(message_id):
    try:
        return json.loads(message_path(message_id).with_suffix('.read').read_text(encoding='utf-8')).get('acknowledged_at')
    except (OSError, ValueError, AttributeError):
        return None  # Old empty markers do not have an exact acknowledgement time.


if __name__ == '__main__':
    import argparse
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('publish', help='Read project/message_id/summary/files as JSON from stdin')
    r = sub.add_parser('read'); r.add_argument('--project', required=True)
    a = sub.add_parser('ack'); a.add_argument('--project', required=True); a.add_argument('--id', required=True)
    args = parser.parse_args()
    try:
        controller = af.normalize_role(os.environ.get('AF_CONTROLLER', ''))
        if args.command == 'publish':
            data = json.load(sys.stdin)
            result = publish(data['project'], data['message_id'], data['summary'], controller,
                             data.get('source_session_id', ''), data.get('files'))
        elif args.command == 'read':
            result = read(args.project, controller)
        else:
            result = acknowledge(args.project, args.id, controller)
        print(json.dumps({'ok': True, **result}, ensure_ascii=True))
    except (ValueError, KeyError, OSError) as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=True))
        sys.exit(1)
