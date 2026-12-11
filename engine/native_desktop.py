"""Thin existing-chat adapters. No runtime creation, model client, or DB writes.

Antigravity uses the installed agentapi and reads only its matching transcript.
WorkBuddy checks the exact formal desktop session and calls the original
renderer/daemon MessageChannel. Missing ports never create background fallbacks.
"""
from __future__ import annotations
import ctypes
import hashlib
import json
import os
import sqlite3
import subprocess
import uuid
import re
import socket
from contextlib import contextmanager
from pathlib import Path

AGY_HOME = Path.home()/'.gemini/antigravity'
WB_HOME = Path.home()/'.workbuddy'
AGY_EXE = Path(os.environ.get('LOCALAPPDATA', ''))/'Programs/antigravity/resources/bin/language_server.exe'
KNOWN_AGY_VERSION = '2.39.0'
SUPPORTED_AGY_VERSIONS = frozenset({'2.34.0', '2.36.0', '2.37.0', KNOWN_AGY_VERSION})
WB_EXE = Path(os.environ.get('LOCALAPPDATA', ''))/'Programs/WorkBuddy/WorkBuddy.exe'
WB_PORT = 18491
AGY_LAUNCHER = Path(os.environ.get('AF_AGY_LAUNCHER', '')) if os.environ.get('AF_AGY_LAUNCHER') else (Path.home()/'Desktop/Antigravity.cmd')


class AgyProxyError(ValueError):
    """A proxy preflight failure happens before any native send, never UNKNOWN."""


def agy_proxy():
    """Resolve optional local proxy from AF_AGY_PROXY or launcher file.

    Returns None when direct mode is allowed (no AF_AGY_PROXY, no launcher file,
    and AF_AGY_REQUIRE_PROXY != '1'). When a proxy is configured or required,
    validates a strict local proxy URL and never falls back to direct on error.
    """
    from urllib.parse import urlsplit
    explicit = os.environ.get('AF_AGY_PROXY', '').strip()
    required = os.environ.get('AF_AGY_REQUIRE_PROXY', '').strip() == '1'
    if explicit.lower() == 'none' and not required:
        return None
    proxy = explicit
    if not proxy:
        if not AGY_LAUNCHER.exists():
            if required:
                raise AgyProxyError('AGY_PROXY_CONFIG_UNVERIFIED: set AF_AGY_PROXY or configure launcher; no direct fallback')
            return None
        try:
            text = AGY_LAUNCHER.read_text(encoding='utf-8-sig')
            values = re.findall(r'^\s*set\s+"PROXY=([^"\r\n]+)"\s*$', text, re.I | re.M)
            if len(values) != 1:
                raise ValueError('One explicit launcher proxy required')
            proxy = values[0]
        except (OSError, ValueError):
            raise AgyProxyError('AGY_PROXY_CONFIG_UNVERIFIED: verify AF_AGY_PROXY or launcher; no direct fallback') from None
    u = urlsplit(proxy)
    if u.scheme not in {'http', 'https', 'socks5', 'socks5h'} or u.hostname not in {'127.0.0.1', 'localhost', '::1'} or not u.port or u.username or u.password or u.query or u.fragment or u.path not in {'', '/'}:
        raise AgyProxyError('AGY_PROXY_CONFIG_UNVERIFIED: expected explicit local proxy URL')
    return {'url': proxy, 'host': u.hostname, 'port': u.port}


def agy_proxy_runtime(pid):
    # Query only exact-process lineage. Do not return raw command lines or auth flags.
    script=r'''
$all=@(Get-CimInstance Win32_Process -ErrorAction Stop)
$currentPid=TARGET_PID
$seen=@{}
$rows=@()
for($i=0;$i -lt 16;$i++) {
 if($seen.ContainsKey($currentPid)){break}
 $seen[$currentPid]=$true
 $p=$all | Where-Object {$_.ProcessId -eq $currentPid} | Select-Object -First 1
 if(!$p){break}
 $m=[regex]::Match($p.CommandLine,'--proxy-server(?:=|\s+)(?:"([^"]+)"|([^\s"]+))')
 $rows += [pscustomobject]@{pid=$p.ProcessId;parent_pid=$p.ParentProcessId;image=$p.ExecutablePath;proxy=if($m.Success){$m.Groups[1].Value+$m.Groups[2].Value}else{$null};is_main=($p.Name -ieq 'Antigravity.exe' -and $p.CommandLine -notmatch '--type=')}
 if($p.ParentProcessId -eq 0){break}
 $parent=$all | Where-Object {$_.ProcessId -eq $p.ParentProcessId} | Select-Object -First 1
 if(!$parent -or $parent.CreationDate -gt $p.CreationDate){break}
 $currentPid=[int]$p.ParentProcessId
}
ConvertTo-Json -InputObject @($rows) -Compress
'''.replace('TARGET_PID',str(int(pid)))
    r=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],
        capture_output=True,encoding='utf-8',timeout=10,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if r.returncode:
        raise AgyProxyError('AGY_PROXY_RUNTIME_UNVERIFIED: no request sent')
    return json.loads(r.stdout)


def verify_agy_proxy(hub, proxy):
    try:
        rows=agy_proxy_runtime(hub['pid'])
        main_exe=AGY_EXE.parents[2]/'Antigravity.exe'
        if not rows or rows[0]['pid']!=hub['pid'] or os.path.normcase(str(Path(rows[0]['image']).resolve()))!=os.path.normcase(str(AGY_EXE.resolve())):
            raise ValueError('Original native host changed')
        mains=[r for r in rows if r.get('is_main') and os.path.normcase(str(Path(r['image']).resolve()))==os.path.normcase(str(main_exe.resolve()))]
        if len(mains)!=1 or mains[0].get('proxy')!=proxy['url']:
            raise ValueError('Exact original runtime lacks the designated proxy flag')
        with socket.create_connection((proxy['host'],proxy['port']),timeout=2):
            pass
        return {'proxy':proxy['url'],'native_pid':hub['pid'],'desktop_pid':mains[0]['pid'],
                'launch_proxy_verified':True,'proxy_listener_reachable':True,'remote_egress_verified':False}
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):
        raise AgyProxyError('AGY_PROXY_REQUIRED: original runtime/proxy listener not verified; no send, direct fallback or automatic app restart') from None


@contextmanager
def readonly(path):
    c = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=3)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA query_only=ON')
    try:
        yield c
    finally:
        c.close()


def process_image(pid):
    if os.name != 'nt':
        return None
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k.OpenProcess(0x1000, False, int(pid))
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768); size = ctypes.c_ulong(len(buf))
        return Path(buf.value) if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else None
    finally:
        k.CloseHandle(h)


def hubs(expected=None):
    for p in (AGY_HOME/'daemon').glob('hub_*.json'):
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
            if d['lsVersion'] not in SUPPORTED_AGY_VERSIONS or not 0 < int(d['httpPort']) < 65536:
                continue
            if expected and any(d.get(k) != expected.get(k) for k in ('pid', 'httpPort', 'lsVersion')):
                continue
            image = process_image(d['pid'])
            if image and os.path.normcase(str(image.resolve())) == os.path.normcase(str(AGY_EXE.resolve())):
                yield d
        except (OSError, ValueError, KeyError):
            continue


def agentapi(hub, command, sid, message=None):
    # Auth stays in the subprocess environment; never in argv, records, or errors.
    env = {**os.environ, 'ANTIGRAVITY_LS_ADDRESS': f"127.0.0.1:{hub['httpPort']}",
           'ANTIGRAVITY_CSRF_TOKEN': hub['csrfToken']}
    if command not in {'get-conversation-metadata', 'send-message'}:
        raise ValueError('Only existing-conversation operations are allowed')
    proxy = agy_proxy()
    if proxy:
        for key in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):
            env[key] = proxy['url']
        if command == 'send-message':
            verify_agy_proxy(hub, proxy)
    # Native desktop IPC always stays on loopback.
    env['NO_PROXY'] = env['no_proxy'] = 'localhost,127.0.0.1,::1'
    args = [str(AGY_EXE), 'agentapi', command, sid]
    if message is not None:
        args.append(message)
    try:
        r = subprocess.run(args, env=env, capture_output=True, encoding='utf-8', timeout=15,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise RuntimeError('Native request timed out; delivery outcome unknown') from None
    if r.returncode:
        raise RuntimeError('Native agentapi rejected request; raw auth-bearing diagnostics suppressed')
    return json.loads(r.stdout)


def agy_summary(sid):
    uuid.UUID(sid)
    with readonly(AGY_HOME/'conversation_summaries.db') as c:
        r = c.execute('SELECT conversation_id,title,workspace_uris,status,source,not_fully_idle,project_id '
                      'FROM conversation_summaries WHERE conversation_id=?', (sid,)).fetchone()
    if not r or r['source'] == 'CORTEX_TRAJECTORY_SOURCE_CLI':
        raise ValueError('Exact existing desktop conversation required; CLI imports are refused')
    return dict(r)


def max_step(sid):
    with readonly(AGY_HOME/'conversations'/(sid+'.db')) as c:
        return c.execute('SELECT COALESCE(MAX(idx),-1) FROM steps').fetchone()[0]


def describe_agy(sid, expected_hub=None):
    row = agy_summary(sid); matches = []
    for h in hubs(expected_hub):
        try:
            d = agentapi(h, 'get-conversation-metadata', sid)
            meta = d['response']['conversationMetadata']['metadata']
            if meta.get('rootConversationId') != sid or meta.get('parentConversationId'):
                continue
            uris = meta.get('workspaceUris') or []
            indexed = json.loads(row['workspace_uris'] or '[]')
            if uris != indexed:
                raise ValueError('Native metadata and indexed workspace binding disagree')
            matches.append((h, uris))
        except (RuntimeError, KeyError):
            continue
    if len(matches) != 1:
        raise ValueError('Expected one live native desktop host for the exact conversation')
    h, uris = matches[0]
    # Empty means this original desktop chat has no workspace; never invent cwd.
    from urllib.parse import unquote, urlparse
    paths = [unquote(urlparse(u).path).lstrip('/') for u in uris]
    if len(paths) > 1:
        raise ValueError('Multiple native workspaces require explicit routing support')
    idle = row['status'] == 'CASCADE_RUN_STATUS_IDLE' and not row['not_fully_idle']
    return {'thread': {'id': sid, 'kind': 'antigravity', 'cwd': paths[0] if paths else '',
                       'workspace_uris': uris, 'title': row['title'],
                       'status': {'type': 'idle' if idle else 'active'}},
            'native_binding': {'hub': {k: h[k] for k in ('pid','httpPort','lsVersion')},
                               'baseline_step': max_step(sid), 'workspace_uris': uris}}


def wire_fields(b):
    """Bounded protobuf reader; checked on 2.34.0, 2.36.0 and 2.37.0 transcript stores."""
    if len(b) > 2_000_000:
        raise ValueError('Transcript item exceeds readback bound')
    def var(i):
        n = s = 0
        while i < len(b) and s <= 63:
            x = b[i]; i += 1; n |= (x & 127) << s
            if x < 128:
                return n, i
            s += 7
        raise ValueError('Invalid protobuf varint')
    i = 0; out = []
    while i < len(b):
        tag, i = var(i); w = tag & 7
        if not tag >> 3:
            raise ValueError('Invalid protobuf tag')
        if w == 0:
            v, i = var(i)
        elif w in (1, 2, 5):
            if w == 2: size, i = var(i)
            else: size = 8 if w == 1 else 4
            if i + size > len(b):
                raise ValueError('Truncated protobuf field')
            v = b[i:i+size]; i += size
        else:
            raise ValueError('Unsupported protobuf wire type')
        out.append((tag >> 3, w, v))
    return out


def step_text(step_type, payload):
    # Full Step payload: userInput=19, plannerResponse=20.
    # Only role-specific visible text is eligible, never thinking/tool results.
    number = {14: 19, 15: 20}.get(step_type)
    if not number:
        return '', False
    inner = next((v for n,w,v in wire_fields(payload) if n == number and w == 2), None)
    if inner is None:
        return '', False
    parts = wire_fields(inner)
    if step_type == 15:
        return ('\n'.join(v.decode('utf-8') for n,w,v in parts if n == 1 and w == 2),
                any(n == 7 for n,w,v in parts))
    texts = [v.decode('utf-8') for n,w,v in parts if n == 1 and w == 2]
    for n,w,v in parts:
        if n == 3 and w == 2:
            texts.extend(s.decode('utf-8') for k,t,s in wire_fields(v) if k == 1 and t == 2)
    return '\n'.join(texts), False


def native_message(payload, sid):
    body = next((v for k,w,v in wire_fields(payload) if k == 114 and w == 2), None)
    if body is None:
        return None
    msg = next((v for k,w,v in wire_fields(body) if k == 4 and w == 2), None)
    if msg is None:
        return None
    ff = wire_fields(msg)
    strings = {k:v.decode('utf-8') for k,w,v in ff if w == 2 and k in (1,2,3,4)}
    if strings.get(2) != sid or strings.get(3) != 'system' or any(k == 11 and v for k,w,v in ff if w == 0):
        return None
    return strings.get(4, '')


def inspect_steps(rows, marker, nonce, idle, sid=''):
    found = None; delivery_kind = 'native_desktop_user_input'
    for r in rows:
        if r['step_format'] != 0:
            raise ValueError('Unsupported transcript encoding; not claiming delivery')
        text, tools = step_text(r['step_type'], r['step_payload'])
        incoming = native_message(r['step_payload'], sid) if r['step_type'] == 101 and sid else None
        if r['step_type'] == 14 or incoming is not None:
            if found is not None:
                break  # A later user turn cannot supply this task's reply.
            if incoming is not None:
                text = incoming
            if marker in text and nonce in text:
                found = r['idx']
                if incoming is not None:
                    delivery_kind = 'native_desktop_agent_message'
        elif found is not None and r['step_type'] == 15 and r['status'] == 3 and not tools and nonce in text and idle:
            return {'status': 'REPLIED', 'delivery_verified': True, 'reply_verified': True,
                    'destination_turn_id': str(found), 'reply_item_id': str(r['idx']),
                    'reply': text[:8000], 'delivery_kind': delivery_kind}
    return {'status': 'DELIVERED' if found is not None else 'SUBMITTED_UNCONFIRMED',
            'delivery_verified': found is not None, 'reply_verified': False,
            'destination_turn_id': str(found) if found is not None else None,
            'delivery_kind': delivery_kind if found is not None else None}


def poll_agy(record):
    sid = record['session_id']; meta = describe_agy(sid, record['native_binding']['hub'])
    if meta['native_binding']['workspace_uris'] != record['native_binding']['workspace_uris']:
        raise ValueError('Original conversation workspace changed')
    with readonly(AGY_HOME/'conversations'/(sid+'.db')) as c:
        rows = c.execute('SELECT idx,step_type,status,step_payload,step_format FROM steps '
                         'WHERE idx>? ORDER BY idx LIMIT 400', (record['native_binding']['baseline_step'],)).fetchall()
    return {**inspect_steps(rows, record['marker'], record['nonce'], meta['thread']['status']['type'] == 'idle', sid),
            'thread': meta['thread']}


def workbuddy_preflight(sid):
    uuid.UUID(sid)
    with readonly(WB_HOME/'workbuddy.db') as c:
        r = c.execute('SELECT id,cwd,title,custom_title,status,transport FROM sessions '
                      'WHERE id=? AND deleted_at IS NULL', (sid,)).fetchone()
    if not r or r['transport'] != 'local':
        raise ValueError('Exact existing local WorkBuddy desktop session required')
    exact = []
    for p in (WB_HOME/'sessions').glob('*.json'):
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
            if d.get('sessionId') == sid and d.get('endpoint'):
                exact.append(d)
        except (OSError, ValueError):
            continue
    return {'thread': {'id': sid, 'kind': 'workbuddy', 'cwd': r['cwd'],
                       'title': r['custom_title'] or r['title'],
                       'status': {'type': 'idle' if r['status'].casefold() == 'completed' else 'active'}},
            'blocked': True,
            'reason': 'ORIGINAL_SESSION_ENDPOINT_MISSING' if not exact else 'ORIGINAL_ACP_COMPATIBILITY_NOT_VERIFIED',
            'legacy_exact_endpoints': len(exact),
            'fallback_created': False}


def workbuddy_owner():
    """Validate all listeners on the fixed port; no scanning or app restart."""
    try:
        r = subprocess.run(['netstat','-ano','-p','TCP'], capture_output=True, text=True, timeout=6)
        owners = set()
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) < 5 or parts[0] != 'TCP' or parts[-2] != 'LISTENING':
                continue
            host, sep, port = parts[1].rpartition(':')
            if port != str(WB_PORT):
                continue
            if host not in {'127.0.0.1','[::1]'}:
                raise ValueError('WorkBuddy native port is not restricted to loopback')
            owners.add(int(parts[-1]))
        if not owners:
            return None
        if len(owners) != 1:
            raise ValueError('Ambiguous native port ownership')
        pid = next(iter(owners)); image = process_image(pid)
        if not image or os.path.normcase(str(image.resolve())) != os.path.normcase(str(WB_EXE.resolve())):
            raise ValueError('Native port is owned by another application')
        return {'pid':pid, 'port':WB_PORT}
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('Native port ownership could not be verified') from None


def workbuddy_native(operation, record):
    raise ValueError('WORKBUDDY_BRIDGE_PAUSED_BY_USER_ROLLBACK')
    owner = workbuddy_owner()
    if owner is None:
        raise ValueError('WORKBUDDY_NATIVE_PORT_REQUIRES_NORMAL_RESTART')
    bound = record.get('native_binding',{}).get('owner')
    if operation != 'describe' and bound != owner:
        raise ValueError('Original WorkBuddy desktop host changed; inspect before sending')
    exe = WB_HOME/'binaries/node/versions/22.22.2-6/node.exe'
    if not exe.is_file():
        raise ValueError('Bundled Node22 unavailable; no CLI Agent fallback')
    r = subprocess.run([str(exe),str(Path(__file__).with_name('workbuddy_desktop_bridge.cjs'))],
                       input=json.dumps({'operation':operation,'record':record},ensure_ascii=False),
                       capture_output=True,encoding='utf-8',timeout=50,
                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    result = json.loads(r.stdout)
    if operation == 'describe':
        if result.get('thread',{}).get('id') != record['session_id']:
            raise ValueError('Exact native desktop session could not be read')
        result['native_binding']['owner'] = owner
    return result


def describe_workbuddy(record):
    raise ValueError('WORKBUDDY_BRIDGE_PAUSED_BY_USER_ROLLBACK')
    original = workbuddy_preflight(record['session_id'])
    if workbuddy_owner() is None:
        original['reason'] = 'WORKBUDDY_NATIVE_PORT_REQUIRES_NORMAL_RESTART'
        return original
    native = workbuddy_native('describe',record)
    def key(p):return os.path.normcase(os.path.realpath(p))
    if key(native['thread']['cwd']) != key(original['thread']['cwd']):
        raise ValueError('Formal desktop session directory and native runtime disagree')
    native['thread']['title'] = original['thread']['title']
    return native


def workbuddy_capability():
    import workbuddy_managed_inbox
    managed = workbuddy_managed_inbox.capability()
    if managed is not None:
        return managed
    return {'available':False,'status':'MANAGED_RECEIVER_NOT_ARMED',
            'mode':'existing_desktop_managed_shell'}
    try:
        owner=workbuddy_owner()
        return {'available':bool(owner),'owner':owner,'status':'NATIVE_TRANSPORT_READY' if owner else 'NORMAL_RESTART_REQUIRED'}
    except ValueError as e:
        return {'available':False,'status':'NATIVE_TRANSPORT_REFUSED','reason':str(e)}


def send_response_summary(response):
    """Preserve explicit API failure/acknowledgement without logging raw secrets.

    An empty or unfamiliar response is not proof of acceptance or delivery.
    Only inspect response envelopes, never arbitrary message content.
    """
    raw = json.dumps(response, sort_keys=True, ensure_ascii=True).encode('utf-8')
    result = {'sha256': hashlib.sha256(raw).hexdigest(), 'outcome': 'unknown'}
    rejected = []; acknowledged = []
    def visit(value, path='', depth=0):
        if not isinstance(value, dict) or depth > 3:
            return
        for key in ('error', 'errors'):
            if value.get(key):
                rejected.append(path + key)
        if value.get('isError') is True:
            rejected.append(path + 'isError')
        for key in ('success', 'ok', 'accepted'):
            if value.get(key) is False:
                rejected.append(path + key)
            elif value.get(key) is True:
                acknowledged.append(path + key)
        if value.get('status') in ('REJECTED', 'FAILED', 'ERROR', 'rejected', 'failed', 'error'):
            rejected.append(path + 'status')
        for key in ('response', 'result'):
            visit(value.get(key), path + key + '.', depth + 1)
    visit(response)
    if rejected:
        result.update(outcome='rejected', rejection_fields=rejected)
    elif acknowledged:
        result.update(outcome='acknowledged', acknowledgement_fields=acknowledged)
    return result


def transport(operation, record):
    if record['app'] == 'workbuddy':
        import workbuddy_managed_inbox
        return workbuddy_managed_inbox.transport(operation, record)
    if record['app'] != 'antigravity':
        raise ValueError('Unknown native desktop app')
    if operation == 'describe':
        return describe_agy(record['session_id'])
    if operation == 'poll':
        return poll_agy(record)
    if operation != 'send':
        raise ValueError('Unsupported existing-session operation')
    bound = record['native_binding']; before = describe_agy(record['session_id'], bound['hub'])
    if before['native_binding'] != bound or before['thread']['status']['type'] != 'idle':
        return {'status': 'REJECTED', 'reason': 'Original target changed or became busy before send'}
    hs = list(hubs(bound['hub']))
    if len(hs) != 1:
        return {'status': 'FAILED_BEFORE_SEND', 'reason': 'Original native host unavailable'}
    try:
        # Windows native message delivery mangled non-ASCII argv in the installed
        # build. An ASCII JSON envelope preserves the user's Chinese task text.
        wire_message = 'Agentflow task JSON (decode JSON escapes before following instructions):\n' + json.dumps({'task':record['message']}, ensure_ascii=True)
        response = agentapi(hs[0], 'send-message', record['session_id'], wire_message)
    except AgyProxyError as exc:
        return {'status': 'FAILED_BEFORE_SEND', 'reason': str(exc), 'send_accepted': False,
                'delivery_verified': False, 'reply_verified': False}
    except Exception:
        return {'status': 'UNKNOWN', 'reason': 'Native submission uncertain; never automatically replay'}
    summary = send_response_summary(response)
    receipt = {'native_command_completed': True, 'native_response': summary,
               'send_accepted': True if summary['outcome'] == 'acknowledged' else None}
    if summary['outcome'] == 'rejected':
        return {**receipt, 'status': 'REJECTED', 'send_accepted': False,
                'reason': 'Native API returned an explicit rejection; not delivered or replayed'}
    try:
        readback = poll_agy(record)
        if readback.get('delivery_verified'):
            receipt['send_accepted'] = True
        return {**readback, **receipt}
    except Exception:
        return {**receipt, 'status': 'SUBMITTED_UNCONFIRMED',
                'reason': 'Native command completed; original transcript not yet verified'}
