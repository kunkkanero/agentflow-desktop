"""Dispatch to an existing desktop chat. No worker, new thread, or model client.

Records stay under the existing workbench task directory. An uncertain submission
cannot be retried with the same task ID; inspect the original destination first.
"""
from __future__ import annotations
import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
import agentflow as af
import native_desktop
import time
import file_mailbox as mailbox

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")

def now():
    return datetime.now(timezone.utc).isoformat()

def capabilities():
    connected=bool(os.environ.get("CODEX_THREAD_ID") and os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"))
    inbound = False
    if not connected and (os.environ.get('CODEBUDDY_SESSION_ID') or os.environ.get('ANTIGRAVITY_CONVERSATION_ID')):
        import session_control
        try:
            config=json.loads(session_control.peer.POLICY_PATH.read_text(encoding='utf-8'))
            for project in config.get('projects',{}):
                try:
                    prj,p,source,grant=session_control.caller(project)
                    _,target=session_control.info_sync.route(project)
                    inbound = target in grant.get('targets',[]) and p.get('control_targets',{}).get(target,{}).get('app')=='codex'
                    if inbound: break
                except (OSError,ValueError,KeyError): continue
        except (OSError,ValueError): pass
    wb = native_desktop.workbuddy_capability()
    paused = wb.get("status") == "PAUSED_BY_USER_ROLLBACK"
    managed = wb.get('mode') == 'existing_desktop_managed_shell'
    return {"codex": {"available": connected or inbound, "mode": "existing_desktop_thread" if connected else "recipient_owned_project_inbox",
                "requires": "Own Codex desktop connection/turn, or native WB/AGY caller with project grant and task root; exact target identity/cwd and recipient availability",
                "caller_scope": "Native Codex connection or project-authorized WorkBuddy/Antigravity controller; no shared connections",
                "unavailable_reason": None if connected or inbound else "NATIVE_CALLER_AND_PROJECT_GRANT_REQUIRED",
                "cross_app_inbound_supported": True,
                "delivery_note": "Inbound queue is not delivery; target receiver checks native identity/cwd/idle and reads the same-turn final"},
            "antigravity": {"available": native_desktop.AGY_EXE.is_file() and bool(list(native_desktop.hubs())),
                "mode": "existing_desktop_agentapi", "checked_version": native_desktop.KNOWN_AGY_VERSION,
                "supported_versions": sorted(native_desktop.SUPPORTED_AGY_VERSIONS),
                "verification": "exact native metadata + same-conversation visible agent message and final response",
                "support_status": "Native Sidecar interface; external orchestration is not endorsed for consumer plans",
                "source": "https://antigravity.google/docs/sidecars"},
            "workbuddy": {**wb, "checked_version": "5.9.2",
                "mode": wb.get('mode', 'existing_desktop_messagechannel'),
                "requires": "verified original chat with its own live managed shell receiver; matching project/session/cwd" if managed else "Paused; do not enable debugging or restore this bridge",
                "reason": "Managed shell completion returns tasks to the same original chat; old CDP/RPC route remains paused" if managed else "User-authorized security rollback; no automatic restart or fallback",
                "source": "https://www.codebuddy.ai/docs/cli/tools-reference" if managed else "https://github.com/wuxuanren2008-ux/codex-workbuddy-gateway-windows"}}

def record_path(task_id):
    if not ID_RE.fullmatch(task_id):
        raise ValueError("Invalid desktop task ID")
    return af.TASK_DIR / "desktop" / (task_id + ".json")

def save(record):
    p=record_path(record["task_id"])
    with p.with_suffix('.lock').open('a+b') as lock:
        if af.msvcrt:
            lock.seek(0);af.msvcrt.locking(lock.fileno(),af.msvcrt.LK_LOCK,1)
        try:
            previous=json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
            merged={**previous,**record}
            # Concurrent readbacks can add evidence, never erase stronger evidence.
            if previous.get('reply_verified'):
                for key in ('status','delivery_verified','reply_verified','delivery_kind','destination_turn_id','destination_turn_status','reply','reply_item_id'):
                    if key in previous:merged[key]=previous[key]
            elif previous.get('delivery_verified') and not merged.get('delivery_verified'):
                merged.update(status='DELIVERED',delivery_verified=True)
            mailbox.observations(previous, merged)
            temp=p.with_name(p.name+'.'+uuid.uuid4().hex+'.tmp')
            temp.write_text(json.dumps(merged,ensure_ascii=False,indent=2),encoding="utf-8")
            os.replace(temp,p);record.clear();record.update(merged)
        finally:
            if af.msvcrt:
                lock.seek(0);af.msvcrt.locking(lock.fileno(),af.msvcrt.LK_UNLCK,1)

def binding(origin_turn_id):
    thread=os.environ.get("CODEX_THREAD_ID", "")
    pipe=os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "")
    if not thread or not pipe:
        raise ValueError("CODEX_DESKTOP_CALLER_REQUIRED: actual sending Codex chat connection required; "
                         "Other native callers use their project-authorized recipient-owned inbox route. "
                         "Do not copy another chat's connection or fabricate its thread/turn.")
    if not origin_turn_id:
        raise ValueError("Actual current Codex origin turn required")
    uuid.UUID(thread);uuid.UUID(origin_turn_id)
    return {"thread_id":thread,"origin_turn_id":origin_turn_id,"pipe_path":pipe}

def transport(operation,record,origin_turn_id):
    if record.get('app') != 'codex':
        return native_desktop.transport(operation,record)
    exe=Path(os.environ.get("AF_SESSION_NODE") or (Path(os.environ["LOCALAPPDATA"])/"Programs/WorkBuddy/WorkBuddy.exe"))
    request={"operation":operation,"binding":binding(origin_turn_id),"session_id":record["session_id"],
             "expected_cwd":record["target_cwd"],"marker":record["marker"],"nonce":record["nonce"],
             "prompt":record.get("message", ""),
             "allow_creation_input":record.get('execution_mode')=='new_user_visible_session' and record.get('native_creation_completed') is True}
    try:
        result=subprocess.run([str(exe),str(Path(__file__).with_name("codex_session_bridge.cjs"))],
            input=json.dumps(request,ensure_ascii=False),capture_output=True,encoding="utf-8",
            timeout=55,env={**os.environ,"ELECTRON_RUN_AS_NODE":"1"},
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        return json.loads(result.stdout)
    except Exception as e:
        return {"status":"UNKNOWN" if operation=="send" else "READ_FAILED","reason":type(e).__name__}

def send(app,session_id,project,prompt,target_cwd,origin_turn_id,task_id=None,controller_instance="",_transport=transport,root_task_id=""):
    if os.environ.get('CODEBUDDY_SESSION_ID') or os.environ.get('ANTIGRAVITY_CONVERSATION_ID'):
        import session_control
        return session_control.send(app,session_id,project,prompt,target_cwd,root_task_id,
                                    task_id or 'D'+uuid.uuid4().hex[:12],controller_instance)
    caller=binding(origin_turn_id)
    return _send_bound(app,session_id,project,prompt,target_cwd,origin_turn_id,task_id,
                       controller_instance,_transport,caller)


def _send_bound(app,session_id,project,prompt,target_cwd,origin_turn_id,task_id,
                controller_instance,_transport,caller):
    """Shared transport implementation; public entry points validate their own caller."""
    if app not in {'codex','antigravity','workbuddy'}:
        raise ValueError('Unknown desktop app; background fallback forbidden')
    uuid.UUID(session_id)
    if not prompt.strip() or len(prompt)>12000:
        raise ValueError("Prompt must contain 1-12000 characters")
    if app==caller.get('origin_app','codex') and caller["thread_id"]==session_id:
        raise ValueError("Cannot self-dispatch into the active controlling chat; select another existing idle chat")
    prj=af.resolve_project(project)
    cwd=af.normalize_dir(target_cwd) if target_cwd else None
    if cwd is None and app!='antigravity':
        raise ValueError('Explicit target chat cwd required')
    if cwd is not None and not cwd.is_dir():
        raise ValueError("Expected target chat cwd does not exist")
    if not controller_instance:
        raise ValueError("Explicit controller instance required")
    task_id=task_id or "D"+uuid.uuid4().hex[:12]
    p=record_path(task_id);p.parent.mkdir(parents=True,exist_ok=True)
    record={"task_id":task_id,"execution_mode":"existing_desktop_session","app":app,
            "session_id":session_id,"host_id":"local","target_cwd":str(cwd) if cwd else '',
            "project_id":prj["project_id"],"project_root":prj["project_root"],
            "controller_instance":controller_instance,"origin_thread_id":caller["thread_id"],
            "origin_turn_id":origin_turn_id,"created_at":now(),"status":"VALIDATING",
            "marker":"[AGENTFLOW_DESKTOP_TASK "+task_id+"]","nonce":uuid.uuid4().hex,
            "delivery_verified":False,"reply_verified":False}
    record['origin_app']=caller.get('origin_app','codex')
    if caller.get('control_root'): record['control_root']=caller['control_root']
    if caller.get('peer'):
        record['peer']=caller['peer']
    # Exclusive reservation before ANY network operation; repeated IDs never send.
    with p.open("x",encoding="utf-8") as f:
        json.dump(record,f,ensure_ascii=False,indent=2)
    record["message"]=(f"{record['marker']}\nAF_NONCE={record['nonce']}\n"
        f"所属项目：{record['project_id']}\n正式项目目录：{record['project_root']}\n"
        f"这是一项在本原桌面聊天内执行的用户授权任务。保持此聊天现有模型与权限；不要新建或派生会话。\n"
        f"任务：\n{prompt}\n\n请在本聊天直接回复结果，并在结果中原样带回 AF_NONCE。不要向发送方聊天再次发消息；主控会读取这里的实际回复。")
    try:
        meta=_transport("describe",record,origin_turn_id)
        thread=meta.get("thread") or {}
        if thread.get("id")!=session_id or thread.get("kind")!=app:
            raise ValueError("Target identity not verified")
        actual_cwd=thread.get('cwd','')
        if bool(actual_cwd)!=bool(cwd) or (cwd and af.path_key(actual_cwd)!=af.path_key(cwd)):
            raise ValueError("Target chat cwd differs from explicit binding")
        record["target_title"]=thread.get("title")
        if meta.get('blocked'):
            record.update(status='FAILED_BEFORE_SEND',reason=meta['reason'],
                          legacy_exact_endpoints=meta.get('legacy_exact_endpoints',0),fallback_created=False)
            save(record);return record
        if 'native_binding' in meta:
            record['native_binding']=meta['native_binding']
        if thread.get("status",{}).get("type") not in {"idle","notLoaded"}:
            record.update(status="BUSY",reason="Existing target is active; not interrupted or silently rerouted")
            save(record);return record
        record["status"]="SUBMITTING";record['send_started_at']=now();save(record)
        started = time.perf_counter()
        receipt=_transport("send",record,origin_turn_id)
        record['send_returned_at']=now()
        record['send_call_ms']=round((time.perf_counter()-started)*1000,3)
        for k in ("status","reason","send_accepted","native_command_completed","native_response","delivery_verified","reply_verified","delivery_kind","destination_turn_id","destination_turn_status","reply","reply_item_id"):
            if k in receipt:record[k]=receipt[k]
        for k in ('queued_at','native_delivery_at','native_reply_at','target_turn_started_at','target_turn_completed_at','target_turn_duration_ms'):
            if receipt.get(k) is not None:record[k]=receipt[k]
        if record["status"] not in {"REPLIED","DELIVERED","SUBMITTED_UNCONFIRMED","REJECTED","UNKNOWN","FAILED_BEFORE_SEND"}:
            record.update(status="UNKNOWN",reason="Unrecognized desktop transport receipt")
        record["updated_at"]=now();save(record);return record
    except Exception as e:
        record.update(status="UNKNOWN" if record["status"]=="SUBMITTING" else "FAILED_BEFORE_SEND",reason=str(e),updated_at=now());save(record);raise

def get(task_id,origin_turn_id="",_transport=transport):
    record=json.loads(record_path(task_id).read_text(encoding="utf-8"))
    if (record.get('control_root') or record.get('iteration_role') == 'auditor') and record.get('app')=='codex':
        return record  # Recipient-owned listener persists genuine readback; never borrow its connection.
    if not origin_turn_id or record["status"] in {"BUSY","FAILED_BEFORE_SEND","REJECTED"}:
        return record
    # Read-only refresh never calls send. Unknown submissions remain non-replayable.
    try:
        receipt=_transport("poll",record,origin_turn_id)
    except Exception as e:
        record['last_read_error']=str(e);save(record);return record
    if receipt.get("thread",{}).get("id")!=record["session_id"]:
        record["last_read_error"]=receipt.get("reason","Target readback unavailable")
    elif receipt.get("status") in {"DELIVERED","REPLIED"}:
        for k in ("status","delivery_verified","reply_verified","delivery_kind","destination_turn_id","destination_turn_status","reply","reply_item_id"):
            if k in receipt:record[k]=receipt[k]
        for k in ('native_delivery_at','native_reply_at','target_turn_started_at','target_turn_completed_at','target_turn_duration_ms'):
            if receipt.get(k) is not None:record[k]=receipt[k]
        record["last_read_at"]=now()
    save(record);return record

def slim(record):
    return {k:v for k,v in record.items() if k!="message"}

def main():
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest="command",required=True)
    s=sub.add_parser("send");s.add_argument("--app",required=True);s.add_argument("--session",required=True)
    s.add_argument("--project",required=True);s.add_argument("--cwd",required=True);s.add_argument("--turn",default="")
    s.add_argument("--root",default="",help="Explicit configured root for native WorkBuddy/Antigravity controllers")
    s.add_argument("--instance",required=True);s.add_argument("--id");s.add_argument("--prompt-file",required=True)
    g=sub.add_parser("get");g.add_argument("task_id");g.add_argument("--turn",default="")
    sub.add_parser("capabilities");a=p.parse_args()
    if a.command=="send":r=slim(send(a.app,a.session,a.project,Path(a.prompt_file).read_text(encoding="utf-8"),a.cwd,a.turn,a.id,a.instance,root_task_id=a.root))
    elif a.command=="get":r=slim(get(a.task_id,a.turn))
    else:r=capabilities()
    print(json.dumps(r,ensure_ascii=True))
if __name__=="__main__":main()
