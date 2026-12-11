#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agentflow MCP Server v3（stdio 为主，HTTP 可选；纯标准库）
=========================================================
把派工器暴露为统一 MCP 服务，供 Codex / Antigravity 主控会话直接调用。

传输：
  * stdio：Codex 与 Antigravity 均可用，由主控按需 spawn，**无需常驻服务**；
  * HTTP Streamable：可选，绑定 127.0.0.1，带 Host/Origin 校验与可选 token。

v3 关键修复：
  * stdio 显式 UTF-8 + ASCII 转义：此前中文工具描述在 Windows 默认编码下让
    Codex 判定 MCP 初始化失败，误以为「必须常驻 HTTP 服务」。修复后 stdio 直连。
  * 主控身份 = 规范化角色 + 会话实例 ID；所有修改操作做所有权校验。
  * get_result 对失败/取消/未完成/跨轮旧结果一律返回结构化错误（isError）。

v3.1 共享目录协作增补（措辞已于 3.1.1 纠正）：
  * shared_root 是「约定项目范围 / cwd 参数校验基准」，不是文件访问隔离：
    submit 的 cwd 参数与任务 project_path 字段须落在其中，越界的 cwd 参数被拒；
    但执行器子进程仅以 cwd=shared_root 启动，OS 层面仍可读写范围外路径，
    派工器不提供、也不声称「越界读写被阻止」。实测见 SHARED-COLLAB-ACCEPTANCE.md。
  * 主控只传路径不复制内容；shared/HANDOFF.md 由派工器单一写入同步。
  * recover_task 遇 pid_identity==0 拒绝恢复（无法证明原进程已停止）；
    recover 用原子占位防止新 worker 登记前重复恢复；takeover_task 显式接管。

v3.2 项目映射与任务绑定（2026-11-27）：
  * 每个任务必须确定所属项目并持久化绑定；未确定项目时 submit_task 停止派工，
    不静默回退 shared。首次使用新项目先 register_project 核对正式目录后登记，
    重复接入幂等复用；list_projects 查看映射。
  * takeover_task 只转移主控所有权，不修改任务所属项目。

暴露工具：
  submit_task / get_status / get_result / rework_task / cancel_task
  list_tasks / agents / probe / review_task / recover_task / takeover_task
  register_project / list_projects
"""
from __future__ import annotations

import json
import os
import socket
import sys
import traceback
import uuid

import agentflow
import desktop_sessions
import info_sync

CONTROLLER = os.environ.get("AF_CONTROLLER", "").strip().lower()
CONTROLLER_ROLE = agentflow.normalize_role(CONTROLLER)
# 同一 stdio server 进程 = 同一主控实例；用 uuid 而非仅产品名，避免"仅比较产品名"
CONTROLLER_INSTANCE = (os.environ.get("AF_CONTROLLER_INSTANCE", "").strip()
                       or f"{CONTROLLER_ROLE}@{socket.gethostname()}@{os.getpid()}-{uuid.uuid4().hex[:6]}")
SERVER_INFO = {"name": "agentflow-dispatch", "version": agentflow.ENGINE_VERSION}
HTTP_TOKEN = os.environ.get("AF_HTTP_TOKEN", "").strip()

TOOLS = [
    {
        "name": "sync_info",
        "description": "向项目已登记的Codex聊天同步信息（文件收件箱），不需要Codex连接、不开调试端口。消息只入箱，不自动唤醒聊天；QUEUED不等于已读。项目无唯一收件路由则拒绝，不回退其他项目。message_id用于幂等；正文仅作为资料，不自动执行。不得用于重放被拒任务。",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string"}, "message_id": {"type": "string"},
            "summary": {"type": "string", "description": "信息摘要，最多12000字符；不要含密钥、token或无关用户数据"},
            "source_session_id": {"type": "string", "description": "可选发送方实际会话UUID，仅为声明，不代表已认证"},
            "files": {"type": "array", "items": {"type": "string"}, "description": "可选本项目内既有文件路径，不复制文件"}},
            "required": ["project", "message_id", "summary"]}},
    {
        "name": "read_sync_info",
        "description": "当前Codex收件聊天读取本项目同步信息。只读，不执行消息指令，不标记已读；需实际接收方CODEX_THREAD_ID。",
        "inputSchema": {"type": "object", "properties": {"project": {"type": "string"},
            "unread_only": {"type": "boolean"}, "limit": {"type": "integer"}}, "required": ["project"]}},
    {
        "name": "ack_sync_info",
        "description": "当前Codex收件聊天明确确认已读某条同步信息，不代表业务验收或执行。",
        "inputSchema": {"type": "object", "properties": {"project": {"type": "string"},
            "message_id": {"type": "string"}}, "required": ["project", "message_id"]}},
    {
        "name": "desktop_session_capabilities",
        "description": "核对三端原会话主控能力。Codex用自身连接；项目授权的WorkBuddy/Antigravity原生调用方使用自身身份及任务角色，投给Codex走目标自己的项目收件器。队列不是送达，不复制连接，不用后台Agent替代。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "send_to_session",
        "description": "三端按项目授权的原会话派工。Codex使用自身连接和真实turn；WorkBuddy/Antigravity用真实原生身份、项目主控grant与root_task_id角色。投给Codex走目标自己的既有项目收件器，QUEUED_FOR_RECEIVER不是送达；忙碌等待，UNKNOWN不重发。WorkBuddy仍用原聊天托管收件器，AGY仍逐次核代理。不创建替身、复制连接或恢复CDP/RPC。",
        "inputSchema": {"type": "object", "properties": {
            "app": {"type": "string", "enum": ["codex", "antigravity", "workbuddy"]},
            "session_id": {"type": "string", "description": "实际原桌面聊天的完整ID，不按最近聊天猜测"},
            "target_cwd": {"type": "string", "description": "从原桌面聊天元数据核对的实际绝对cwd；Antigravity无workspace的聊天必须明确传空字符串，不伪造目录"},
            "project": {"type": "string", "description": "明确的已登记项目ID"},
            "prompt": {"type": "string"}, "task_id": {"type": "string"},
            "root_task_id": {"type": "string", "description": "WorkBuddy/Antigravity主控已配置的任务角色root；不由AF_CONTROLLER自称获得授权"},
            "origin_turn_id": {"type": "string", "description": "调用方当前聊天的真实turn ID"}},
            "required": ["app", "session_id", "target_cwd", "project", "prompt"]},
    },
    {
        "name": "get_session_task",
        "description": "读取原桌面会话派工记录；提供当前真实origin_turn_id时只读刷新目标聊天。区分SUBMITTED_UNCONFIRMED、DELIVERED、REPLIED；REPLIED要求在同一收件turn内读到带随机标记的最终回复，不等于主控验收。绝不重发任务。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string"}, "origin_turn_id": {"type": "string"}},
            "required": ["task_id"]},
    },
    {
        "name": "ack_completion_notification",
        "description": "收到完成事件后确认本聊天已读。只登记送达，不执行/重派/验收业务任务。thread_id必须是实际收到事件的绑定Codex聊天。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string"}, "event_id": {"type": "string"},
            "thread_id": {"type": "string"}},
            "required": ["task_id", "event_id", "thread_id"]},
    },
    {
        "name": "submit_task",
        "description": "提交一个后台任务给指定执行者(codex/agy/wb/wb_agent)，立即返回 task_id。必须先确定所属项目（project 参数 = project_id 或项目目录；省略时若 cwd 落在唯一已登记项目内可反查，否则停止派工，不静默回退 shared）。项目绑定持久化到任务记录，status/result/rework/cancel/recover/takeover 均沿用该绑定；接管不改项目。禁止把当前主控自己作为执行者。wb_agent 接受完整自然语言任务，通过独立 WorkBuddy 原生 ACP 会话读取项目文件、执行文件任务并返回成果，不用 Computer Use。wb 是 WorkBuddy 桌面端已登录连接器的【只读工具代理】，不是完整 WorkBuddy Agent；wb 的 prompt 必须是结构化 JSON {\"tool\":\"...\",\"arguments\":{...}}，工具需在只读白名单内。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["codex", "agy", "wb", "wb_agent"], "description": "执行者"},
                "prompt": {"type": "string", "description": "任务指令；wb 必须传结构化 JSON"},
                "project": {"type": "string", "description": "所属项目：project_id 或项目目录绝对路径（别名按 realpath+大小写归一）。首次使用新项目请先 register_project"},
                "subject": {"type": "string", "description": "短主题（可选）"},
                "cwd": {"type": "string", "description": "子进程工作目录参数（可选，默认所属项目根；须落在项目根内，越界参数被拒）。仅做 cwd 参数校验：这不是文件访问权限隔离，执行器仍可读写范围外路径"},
                "task_id": {"type": "string", "description": "可选：显式任务 ID，防重复派工；已存在则拒绝"},
                "executor_instance": {"type": "string", "description": "可选：执行实例 ID；实例级防循环，省略则自动生成"},
                "notification_thread_id": {"type": "string", "description": "用户已授权接收完成通知的原 Codex 聊天 ID，不得猜测或填其他任务"},
                "notification_turn_id": {"type": "string", "description": "原聊天真实派工 turn ID；启用结束事件推送，须从实际聊天读取，不得伪造。非模型轮询"},
                "require_visible_session": {"type": "boolean", "description": "要求原生WorkBuddy窗口会话可见；当前5.9.2不支持，true时派工前明确拒绝，不自动退回不可见执行"},
                "timeout_seconds": {"type": "integer", "description": "超时秒数（可选，默认900）"},
                "resource_lock": {"type": "string", "description": "可选资源 key；同项目同 key 只允许一个活动任务。协作锁，不是 OS 文件访问隔离；不传则无锁"},
                "model": {"type": "string", "description": "可选：仅 wb_agent 生效。WorkBuddy 模型 ID，如 GLM-5.3；传给独立会话 --model custom-local:<id>，不改桌面已有会话"},
            },
            "required": ["agent", "prompt"],
        },
    },
    {
        "name": "retry_upstream",
        "description": "对 failed 任务做有界重试：仅 failure_category=upstream/timeout 适用，默认最多 2 次；auth 必须先重新授权再显式 rework。校验、资源占位、次数与新轮次原子提交，拒绝不扣次数。成功调用已启动一个worker，不要再手动运行_execute。沿用任务所有权与项目绑定，不换目录。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string"}, "note": {"type": "string"},
            "max_retries": {"type": "integer", "default": 2}},
            "required": ["task_id"]},
    },
    {
        "name": "get_status",
        "description": "查询任务进度：状态、尝试次数、主控及实例、真实退出码、超时、取消确认、成果轮次与结果类型。",
        "inputSchema": {
            "type": "object", "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "get_result",
        "description": "取得【本轮成功】成果文本。任务未完成、失败、取消、或只有诊断产物时返回错误，不会返回上一轮旧成果。",
        "inputSchema": {
            "type": "object", "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "rework_task",
        "description": "返工：同一 task_id，attempt+1，旧成果归档保留，可换执行者。wb 任务的结构化工具名/参数会保留；自然语言返工意见会被桥接明确拒绝，若要改变连接器调用请用 goal 传新的结构化 JSON。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "note": {"type": "string", "description": "复核/返工意见"},
                "agent": {"type": "string", "enum": ["codex", "agy", "wb", "wb_agent"], "description": "可选：换执行者"},
                "goal": {"type": "string", "description": "可选：覆盖任务目标；wb 用结构化 JSON 字符串"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cancel_task",
        "description": "取消任务：标记 cancelling，终止进程树并核实进程确已停止（含创建时间防 PID 复用）。确认后为 cancelled；未确认则为 cancel_failed，绝不宣称已取消。",
        "inputSchema": {
            "type": "object", "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "list_tasks",
        "description": "列出任务。all=false 只列非终态任务。",
        "inputSchema": {
            "type": "object", "properties": {"all": {"type": "boolean", "default": False}},
        },
    },
    {
        "name": "agents",
        "description": "列出全部执行者及能力说明；含当前 MCP 服务的主控角色与实例 ID；明确 WorkBuddy 执行端与 CodeBuddy CLI 的区别。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "probe",
        "description": "机器可读健康探针：回显 nonce、工作台指纹、代理活性、执行器就绪、WorkBuddy 网关活性、队列快照。",
        "inputSchema": {"type": "object", "properties": {"nonce": {"type": "string"}}},
    },
    {
        "name": "review_task",
        "description": "标记验收结论（accepted / changes_requested）。仅成功状态可用，且需为任务所有者。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["accepted", "changes_requested"]},
                "note": {"type": "string"},
            },
            "required": ["task_id", "decision"],
        },
    },
    {
        "name": "recover_task",
        "description": "重启后恢复中断任务：仅当 worker/executor 进程确已停止时重新派发当前 attempt；不增加 attempt、不重复执行已完成成果。pid_identity==0(进程仍存在但创建时间未知)一律拒绝恢复；恢复用原子占位，新 worker 登记前重复 recover 会被拒。需为任务所有者。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "takeover_task",
        "description": "显式接管旧任务：主控实例重启或换会话后移交所有权。必须给出任务当前 controller_instance 作为 old_instance，以及 reason。接管只转移主控所有权，不修改任务所属项目（project_id/project_root 不变）。接管后旧实例的 rework/review/cancel/recover 一律被所有权校验拒绝。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "old_instance": {"type": "string", "description": "任务当前 controller_instance（先用 get_status 读取）"},
                "reason": {"type": "string", "description": "显式接管原因"},
            },
            "required": ["task_id", "old_instance", "reason"],
        },
    },
    {
        "name": "register_project",
        "description": "首次接入项目：核对正式目录存在后登记到工作台项目映射（agentflow/projects.json，仅派工路由配置，不替代统一登记表）。project_root 必须是绝对路径且真实存在；重复登记同一映射幂等复用；project_id 或目录已被其他映射占用时报歧义并拒绝，不覆盖。路径按 realpath（符号链接/目录联接）+ 大小写归一识别同一目录别名。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "稳定 project_id（字母/数字/._-，≤64 字符）"},
                "project_root": {"type": "string", "description": "正式项目根目录（绝对路径，必须存在）"},
                "rules_entry": {"type": "string", "description": "该项目规则入口文件（可选）"},
                "handoff": {"type": "string", "description": "该项目任务/交接记录位置（可选）"},
                "outputs": {"type": "string", "description": "该项目成果/交付位置（可选）"},
                "registered_by": {"type": "string", "description": "登记者（可选）"},
                "notes": {"type": "string", "description": "备注（可选）"},
            },
            "required": ["project_id", "project_root"],
        },
    },
    {
        "name": "list_projects",
        "description": "列出已登记项目映射：project_id、正式 project_root、规则入口、成果位置及映射文件路径。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

TOOLS.extend([
    {"name":"configure_session_root","description":"已获项目主控资格的WorkBuddy/Antigravity，在自身原生聊天配置本次角色、允许边、范围和次数；不添加主控资格、不改已活动root。缺真实原生会话上下文时使用同模块CLI，不伪造环境。",
     "inputSchema":{"type":"object","properties":{"project":{"type":"string"},"root_task_id":{"type":"string"},"roles":{"type":"object"},"scope":{"type":"string"},"max_tasks":{"type":"integer"}},"required":["project","root_task_id","roles","scope"]}},
    {"name": "ensure_sync_receiver",
     "description": "当前Codex原聊天用自己的真实连接核对并恢复本项目收件器；只管理本聊天本地接收进程，不重启桌面app、不重放UNKNOWN。",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"},
        "origin_turn_id": {"type": "string"}, "restart": {"type": "boolean"}},
        "required": ["project", "origin_turn_id"]}},
    {"name": "get_receiver_health",
     "description": "只读本项目/本Codex聊天的接收器PID身份、心跳、后台恢复状态及已验收WorkBuddy收件健康；健康记录不代表业务送达。",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}, "required": ["project"]}},
])

SYNC_ONLY = os.environ.get('AF_SYNC_ONLY') == '1'
if SYNC_ONLY:
    TOOLS = [t for t in TOOLS if t['name'] in {'sync_info', 'list_projects','desktop_session_capabilities','configure_session_root','send_to_session','get_session_task'}]


def _slim_task(t: dict) -> dict:
    keys = ["task_id", "subject", "status", "agent", "controller", "controller_raw",
            "controller_instance", "controller_identity", "request_mode",
            "structured_request", "attempt", "revision", "exit_code", "timed_out",
            "failure_reason", "created_at", "started_at", "finished_at",
            "executor_pid", "worker_pid", "review_note", "rework_note",
            "result_attempt", "result_kind", "cancelled_confirmed",
            "unconfirmed_pids", "pid_reused", "project_path",
            "project_id", "project_root", "project_rules", "project_outputs",
            "resource_lock", "failure_category", "upstream_retry_count",
            "last_retry_category", "execution_attempt", "execution_owner_pid",
            "takeover_count", "recover_count", "takeover_history",
            "recovered_attempt", "controller_identity",
            "recovery_pending", "recovery_token", "recovery_claimed_by",
            "executor_instance", "same_role_cross_instance"]
    keys.append("remote_stop")
    keys.extend(["completion_notification", "completion_events", "desktop_visible"])
    out = {k: t.get(k) for k in keys}
    if out.get("completion_notification"):
        out["completion_notification"] = {k:v for k,v in out["completion_notification"].items() if k != "pipe_path"}
    out["archived_results"] = t.get("archived_results", [])
    out["history"] = t.get("history", [])
    out["result_file"] = t.get("result_file")
    out["shared_root"] = str(agentflow.shared_root()) if agentflow.shared_root() else None
    return out


def _require_controller() -> None:
    if not CONTROLLER:
        raise ValueError("MCP 服务未配置 AF_CONTROLLER，拒绝派工（主控身份缺失）")


def call_tool(name: str, args: dict) -> tuple[str, bool]:
    args = agentflow.clean_obj(args or {})
    try:
        if SYNC_ONLY and name not in {t['name'] for t in TOOLS}:
            raise ValueError('This connector only supports information sync and project lookup')
        if name == 'sync_info':
            _require_controller()
            result = info_sync.publish(str(args.get('project', '')), str(args.get('message_id', '')),
                args.get('summary', ''), CONTROLLER_ROLE,
                source_session_id=str(args.get('source_session_id', '')), files=args.get('files'))
            return json.dumps({'ok': True, **result}, ensure_ascii=False), False
        if name in {'ensure_sync_receiver', 'get_receiver_health'}:
            _require_controller()
            if CONTROLLER_ROLE != 'codex':
                raise ValueError('Actual receiving Codex chat required')
            import sync_receiver
            if name == 'get_receiver_health':
                result = sync_receiver.receiver_status(str(args.get('project', '')))
            else:
                import shutil
                node = os.environ.get('AF_SESSION_NODE') or shutil.which('node')
                if not node:
                    raise ValueError('Local Node executable not found')
                result = sync_receiver.ensure(str(args.get('project', '')), str(args.get('origin_turn_id', '')),
                                              node, bool(args.get('restart', False)))
            return json.dumps({'ok': True, 'receiver': result}, ensure_ascii=False), False
        if name == 'read_sync_info':
            result = info_sync.read(str(args.get('project', '')), CONTROLLER_ROLE,
                args.get('unread_only', True), args.get('limit', 20))
            return json.dumps({'ok': True, **result}, ensure_ascii=False), False
        if name == 'ack_sync_info':
            result = info_sync.acknowledge(str(args.get('project', '')), str(args.get('message_id', '')), CONTROLLER_ROLE)
            return json.dumps({'ok': True, **result}, ensure_ascii=False), False
        if name == "desktop_session_capabilities":
            return json.dumps({"ok": True, "apps": desktop_sessions.capabilities()}, ensure_ascii=False), False
        if name == "send_to_session":
            _require_controller()
            record = desktop_sessions.send(
                str(args.get("app", "")), str(args.get("session_id", "")),
                str(args.get("project", "")), str(args.get("prompt", "")),
                str(args.get("target_cwd", "")), str(args.get("origin_turn_id", "")),
                task_id=args.get("task_id"), controller_instance=CONTROLLER_INSTANCE,
                root_task_id=str(args.get('root_task_id','')))
            return json.dumps({"ok": record["status"] in {"REPLIED", "DELIVERED", "SUBMITTED_UNCONFIRMED", "QUEUED_FOR_RECEIVER"},
                               "task": desktop_sessions.slim(record)}, ensure_ascii=False), record["status"] not in {"REPLIED", "DELIVERED", "SUBMITTED_UNCONFIRMED", "QUEUED_FOR_RECEIVER"}
        if name == 'configure_session_root':
            import session_control
            result=session_control.configure_root(str(args.get('project','')),str(args.get('root_task_id','')),
                args.get('roles'),args.get('scope'),args.get('max_tasks',8))
            return json.dumps({'ok':True,**result},ensure_ascii=False),False
        if name == "get_session_task":
            record = desktop_sessions.get(str(args.get("task_id", "")), str(args.get("origin_turn_id", "")))
            return json.dumps({"ok": True, "task": desktop_sessions.slim(record)}, ensure_ascii=False), False
        if name == "ack_completion_notification":
            _require_controller()
            t = agentflow.completion_notify.acknowledge(
                str(args.get("task_id", "")), str(args.get("event_id", "")),
                str(args.get("thread_id", "")), agentflow.locked_update, CONTROLLER_INSTANCE)
            return json.dumps({"ok": True, "task": _slim_task(t)}, ensure_ascii=False), False
        if name == "submit_task":
            _require_controller()
            agent = str(args.get("agent", "")).strip().lower()
            t = agentflow.api_submit(
                agent=agent, prompt=str(args.get("prompt", "")),
                subject=str(args.get("subject", "")), cwd=str(args.get("cwd", "")),
                project=str(args.get("project", "")),
                controller=CONTROLLER, controller_instance=CONTROLLER_INSTANCE,
                task_id=(str(args.get("task_id", "")) or None),
                executor_instance=(str(args.get("executor_instance", "")) or None),
                timeout_seconds=args.get("timeout_seconds"),
                notification_thread_id=str(args.get("notification_thread_id", "")),
                notification_turn_id=str(args.get("notification_turn_id", "")),
                require_visible_session=bool(args.get("require_visible_session", False)),
                resource_lock=str(args.get("resource_lock", "")),
                model=str(args.get("model", "")),
            )
            return json.dumps({"ok": True, "task": _slim_task(t),
                               "hint": "用 get_status 查进度；review 状态后用 get_result 取成果"},
                              ensure_ascii=False), False

        if name == "retry_upstream":
            _require_controller()
            t = agentflow.api_retry_upstream(
                str(args.get("task_id", "")), controller=CONTROLLER,
                controller_instance=CONTROLLER_INSTANCE,
                note=str(args.get("note", "")),
                max_retries=int(args.get("max_retries", 2)))
            return json.dumps({"ok": True, "task": _slim_task(t)}, ensure_ascii=False), False

        if name == "get_status":
            t = agentflow.api_status(str(args.get("task_id", "")))
            return json.dumps({"ok": True, "task": _slim_task(t)}, ensure_ascii=False), False

        if name == "get_result":
            tid = str(args.get("task_id", ""))
            try:
                txt = agentflow.api_result(tid)
            except Exception as e:
                t = agentflow.api_status(tid)
                return json.dumps({"ok": False, "task_id": tid, "status": t["status"],
                                   "failure_reason": t.get("failure_reason"),
                                   "error": f"{type(e).__name__}: {e}"},
                                  ensure_ascii=False), True
            return json.dumps({"ok": True, "task_id": tid, "result": txt},
                              ensure_ascii=False), False

        if name == "rework_task":
            _require_controller()
            t = agentflow.api_rework(
                str(args.get("task_id", "")), note=str(args.get("note", "")),
                agent=(str(args["agent"]).lower() if args.get("agent") else None),
                goal=(str(args["goal"]) if args.get("goal") else None),
                controller=CONTROLLER, controller_instance=CONTROLLER_INSTANCE,
            )
            return json.dumps({"ok": True, "task": _slim_task(t)}, ensure_ascii=False), False

        if name == "cancel_task":
            _require_controller()
            t = agentflow.api_cancel(str(args.get("task_id", "")),
                                     controller=CONTROLLER,
                                     controller_instance=CONTROLLER_INSTANCE)
            return json.dumps({"ok": True, "task": _slim_task(t),
                               "note": "仅当 cancelled_confirmed=true 且 status=cancelled 才算确已停止"},
                              ensure_ascii=False), False

        if name == "list_tasks":
            items = [{"task_id": t.get("task_id"), "status": t.get("status"),
                      "agent": t.get("agent"), "controller": t.get("controller"),
                      "attempt": t.get("attempt"), "subject": t.get("subject")}
                     for t in agentflow.api_list(bool(args.get("all", False)))]
            return json.dumps({"ok": True, "tasks": items, "count": len(items)},
                              ensure_ascii=False), False

        if name == "agents":
            return json.dumps({"ok": True, "controller": CONTROLLER or None,
                               "controller_role": CONTROLLER_ROLE,
                               "controller_instance": CONTROLLER_INSTANCE,
                               "wb_scope": "wb=只读连接器代理；wb_agent=完整自然语言Agent，独立原生ACP会话",
                               "agents": agentflow.api_agents()}, ensure_ascii=False), False

        if name == "probe":
            d = agentflow.api_probe(str(args.get("nonce", "")))
            d["controller"] = CONTROLLER or None
            d["controller_instance"] = CONTROLLER_INSTANCE
            return json.dumps(d, ensure_ascii=False), False

        if name == "review_task":
            _require_controller()
            t = agentflow.api_review(
                str(args.get("task_id", "")), str(args.get("decision", "")),
                note=str(args.get("note", "")), reviewer=CONTROLLER or "user",
                controller=CONTROLLER, controller_instance=CONTROLLER_INSTANCE)
            return json.dumps({"ok": True, "task": _slim_task(t)}, ensure_ascii=False), False

        if name == "recover_task":
            _require_controller()
            t = agentflow.api_recover(str(args.get("task_id", "")),
                                      controller=CONTROLLER,
                                      controller_instance=CONTROLLER_INSTANCE)
            return json.dumps({"ok": True, "task": _slim_task(t),
                               "note": "仅当进程确已停止才恢复；attempt 不变"}, ensure_ascii=False), False

        if name == "takeover_task":
            _require_controller()
            t = agentflow.api_takeover(
                str(args.get("task_id", "")), str(args.get("old_instance", "")),
                reason=str(args.get("reason", "")),
                controller=CONTROLLER, controller_instance=CONTROLLER_INSTANCE)
            return json.dumps({"ok": True, "task": _slim_task(t),
                               "note": "接管后旧实例的修改操作将被所有权校验拒绝"},
                              ensure_ascii=False), False

        if name == "register_project":
            _require_controller()
            e = agentflow.api_register_project(
                project_id=str(args.get("project_id", "")),
                project_root=str(args.get("project_root", "")),
                rules_entry=str(args.get("rules_entry", "")),
                handoff=str(args.get("handoff", "")),
                outputs=str(args.get("outputs", "")),
                registered_by=f"{CONTROLLER}@{CONTROLLER_INSTANCE}",
                notes=str(args.get("notes", "")),
            )
            tag = "reused_idempotent" if e.get("reused") else "registered"
            return json.dumps({"ok": True, "outcome": tag, "project": {
                k: e.get(k) for k in ("project_id", "project_root", "rules_entry",
                                      "handoff", "outputs", "registered_at",
                                      "last_reused_at")}}, ensure_ascii=False), False

        if name == "list_projects":
            return json.dumps({"ok": True, **agentflow.api_list_projects()},
                              ensure_ascii=False), False

        return json.dumps({"ok": False, "error": f"unknown tool: {name}"},
                          ensure_ascii=False), True
    except Exception as e:
        return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                          ensure_ascii=False), True


def handle(msg: dict) -> dict | None:
    method = msg.get("method", "")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        client_ver = params.get("protocolVersion", "2024-11-05")
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": client_ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name", ""))
        args = params.get("arguments") or {}
        text, is_error = call_tool(name, args)
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
        }}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}}
    if mid is not None:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return None


def serve_http(host: str, port: int):
    """可选 HTTP 传输：绑定回环 + Host/Origin 校验 + 可选 token。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _forbidden(self, reason: str):
            body = json.dumps({"error": "forbidden", "reason": reason}).encode()
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            host = (self.headers.get("Host") or "").strip()
            origin = (self.headers.get("Origin") or "").strip()
            if host not in allowed_hosts:
                return self._forbidden("host not allowed")
            if origin and not (origin.startswith("http://127.0.0.1") or
                               origin.startswith("http://localhost")):
                return self._forbidden("cross-origin request denied")
            if HTTP_TOKEN and self.headers.get("X-Agentflow-Token") != HTTP_TOKEN:
                return self._forbidden("missing or invalid token")
            try:
                length = int(self.headers.get("Content-Length", "0"))
                msg = json.loads(self.rfile.read(length).decode("utf-8"))
                resp = handle(msg)
                if resp is None:
                    # MCP Streamable HTTP 规范：notification -> 202 Accepted、空体
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = (json.dumps(resp, ensure_ascii=True) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                body = json.dumps({"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32700, "message": str(e)}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_GET(self):
            host = (self.headers.get("Host") or "").strip()
            if host not in allowed_hosts:
                return self._forbidden("host not allowed")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"agentflow-mcp-http-ok"}\n')

    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"[agentflow-mcp] HTTP listening on http://{host}:{port}/mcp "
          f"controller={CONTROLLER_ROLE} instance={CONTROLLER_INSTANCE}", flush=True)
    srv.serve_forever()


def main():
    if "--http" in sys.argv:
        i = sys.argv.index("--http")
        host = sys.argv[i + 1] if len(sys.argv) > i + 1 else "127.0.0.1"
        port = int(sys.argv[i + 2]) if len(sys.argv) > i + 2 else 57123
        serve_http(host, port)
        return
    # Windows stdio 管道默认可能是 cp936；中文工具描述会让 Codex 判为非法 JSON-RPC。
    # 显式 UTF-8 + ASCII 转义是 stdio 通道能工作的关键。
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        try:
            resp = handle(msg)
        except Exception:
            resp = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                "content": [{"type": "text", "text": "INTERNAL_ERROR: " + traceback.format_exc(limit=3)}],
                "isError": True,
            }}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=True) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
