"""One completion event per attempt; no model polling or task replay.

The desktop's own tool endpoint enforces its normal tool/approval handling.
No app database writes, daemon bootstrap, or queue-success inference is used.
"""
from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path


TERMINAL = {"review", "failed", "cancelled", "cancel_failed"}


def binding(thread_id="", turn_id="", controller_instance=""):
    actual_thread = os.environ.get("CODEX_THREAD_ID", "")
    if actual_thread and thread_id and thread_id != actual_thread:
        raise ValueError("Notification origin does not match the actual Codex chat")
    thread_id = thread_id or actual_thread
    if not thread_id or not turn_id:
        raise ValueError("Both actual origin thread and turn are required for completion push")
    if not controller_instance:
        raise ValueError("Completion push requires an explicit controller instance")
    # These are genuine origin IDs supplied by the invoking chat, never invented.
    uuid.UUID(thread_id)
    uuid.UUID(turn_id)
    pipe = os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "")
    if not pipe:
        raise ValueError("Desktop tool connection missing; cannot enable completion push")
    return {"thread_id": thread_id, "origin_turn_id": turn_id,
            "controller_instance": controller_instance, "pipe_path": pipe,
            "transport": "codex_desktop_tools_v1"}


def deliver(task, event):
    target = task["completion_notification"]
    install = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "WorkBuddy"
    node = Path(os.environ.get("AF_NOTIFY_NODE") or install / "WorkBuddy.exe")
    if not node.is_file():
        return {"status": "FAILED_BEFORE_SEND", "reason": "notification_node_missing"}
    request = {"binding": target, "event": event}
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        result = subprocess.run(
            [str(node), str(Path(__file__).with_name("codex_completion_bridge.cjs"))],
            input=json.dumps(request, ensure_ascii=False), encoding="utf-8",
            capture_output=True, timeout=45, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # Only the bridge's bounded status, not arbitrary process output, is saved.
        data = json.loads(result.stdout)
        if data.get("status") not in {"DELIVERED", "SUBMITTED_UNCONFIRMED", "UNKNOWN", "FAILED_BEFORE_SEND", "REJECTED"}:
            raise ValueError("invalid notification result")
        return data
    except Exception as exc:
        # A timeout can follow successful submission: never blindly send again.
        return {"status": "UNKNOWN", "reason": type(exc).__name__}


def emit(task_id, attempt, load_task, locked_update, transport=deliver):
    task = load_task(task_id)
    target = task.get("completion_notification")
    if not target or task.get("attempt") != attempt or task.get("status") not in TERMINAL:
        return
    phase = "cancel_failed" if task["status"] == "cancel_failed" else "completion"
    key = f"{task_id}:a{attempt}:{phase}"
    claimed = []

    def claim(current):
        if current.get("attempt") != attempt or current.get("status") != task["status"]:
            return
        events = current.setdefault("completion_events", {})
        if key in events:
            return
        event = {"event_id": key, "task_id": task_id, "attempt": attempt,
                 "agent": current.get("agent"), "task_status": current["status"],
                 "result_kind": current.get("result_kind"),
                 "result_file": (current.get("result_file") if current.get("result_kind") == "success"
                                 else (current.get("attempt_files") or {}).get("stderr")),
                 "failure_reason": current.get("failure_reason"),
                 "project_id": current.get("project_id"),
                 "finished_at": current.get("finished_at"), "status": "SENDING"}
        if task_id == "AF-NOTIFY-E2E-20261128" and current.get("notification_probe") is True:
            event["probe"] = True
        if target.get("controller_instance") != current.get("controller_instance"):
            event.update(status="OWNER_CHANGED", reason="explicit_rebinding_required")
        else:
            claimed.append(event.copy())
        events[key] = event

    locked_update(task_id, claim)
    if not claimed:
        return
    outcome = transport(task, claimed[0])

    def finish(current):
        event = current.get("completion_events", {}).get(key)
        if event and event.get("status") == "SENDING":
            event.update(outcome)
    locked_update(task_id, finish)


def acknowledge(task_id, event_id, thread_id, locked_update, controller_instance):
    def update(task):
        target = task.get("completion_notification") or {}
        if not controller_instance or controller_instance != target.get("controller_instance") or controller_instance != task.get("controller_instance"):
            raise ValueError("Acknowledgement owner must match bound and current task owner")
        actual_thread = os.environ.get("CODEX_THREAD_ID", "")
        if actual_thread and actual_thread != thread_id:
            raise ValueError("Acknowledgement chat does not match actual Codex context")
        if not thread_id or thread_id != target.get("thread_id"):
            raise ValueError("Completion acknowledgement must come from its bound recipient chat")
        event = task.get("completion_events", {}).get(event_id)
        if not event or event.get("status") not in {"SENDING", "DELIVERED", "SUBMITTED_UNCONFIRMED", "UNKNOWN", "ACKNOWLEDGED"}:
            raise ValueError("No submitted completion event to acknowledge")
        event.update(status="ACKNOWLEDGED", recipient_thread_id=thread_id,
                     model_response_verified=True)
    return locked_update(task_id, update)
