#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agentflow - Windows 多 Agent 派工器 (v3, 核查整改版)
=====================================================
一个入口下达任务，指定执行工具（codex / agy / wb / wb_agent），后台无界面执行。
不使用 Computer Use，不抢键鼠，不切换用户窗口。

主控（controller）= 用户正在使用的 Codex 或 Antigravity 会话；WorkBuddy 只是
可被调用的执行端：wb 是只读连接器代理，wb_agent 是独立原生 ACP 完整任务通道。
每个任务记录唯一主控角色 + 实例 ID；禁止主控把自己当执行者（防循环委派）。

v3 修复（对应《多Agent主控改造核查_2026-11-26》）：
  P1-1 非零退出 / 超时 / 桥接错误一律判 failed，不因结果文件非空进 review
  P1-2 每轮独立日志与结果文件；失败轮删除主成果，杜绝读到上一轮成果
  P1-3 取消需核实整个进程树停止（含进程创建时间防 PID 复用），
       未确认时为 cancel_failed，绝不宣称 cancelled
  P1-4 角色别名规范化（antigravity <-> agy / codex / wb）+ 会话实例 ID，
       rework/cancel/review 均校验任务所有者
  P1-5 结构化工具请求与自然语言返工分离；wb 返工不再丢失原工具名/参数
  P1-6 只读白名单下移到 wb_connector_bridge.py 强制执行
  另：api_rework 全状态转移与成果归档收进同一把锁；api_result 校验终态与本轮成果；
      controller_identity 使用实例 ID 而非仅产品名；probe 实测网关活性。

v3.2 项目映射与任务绑定（2026-11-27）：
  * 工作台内轻量项目映射 agentflow/projects.json（仅派工路由配置，不替代统一登记表）：
    首次接入核对后登记（register_project），重复接入幂等复用；路径归一用
    realpath（解符号链接/目录联接）+ 大小写折叠，同一目录别名识别为同一项目。
  * 每个任务持久化绑定 project_id/project_root/rules_entry；status/result/rework/
    cancel/review/recover/takeover 全部使用任务保存的绑定；接管只转移主控所有权，
    不修改任务所属项目。多项目环境未确定项目时停止派工，绝不静默回退到 shared。
  * shared 试点降级为普通项目；HANDOFF.md 只同步属于 shared 的任务。
  * 语义边界保持不变：cwd/project_path 校验仅是参数校验，不是文件访问隔离。

v3.3.1 可靠性加固（2026-11-29，不扩框架）：
  * 可选资源锁 resource_lock：同一 project_id + 同一资源 key 只允许一个活动任务；
    不传则行为完全不变。返工沿用任务锁，不换个 key 绕过。
  * 失败分类 failure_category（auth/upstream/timeout/runtime_unconfirmed/bridge/local）
    基于 failure_reason 与本轮日志；`retry_upstream` 仅对 upstream/timeout 生效，
    有界（默认 2 次），auth 必须先重新授权；主控仍可显式 api_rework 覆盖。
  * 只读状态看板 `dashboard`：由任务 JSON 生成单文件 HTML 快照，无服务、无守护。

命令:
  submit / list / status / result / rework / retry-upstream / cancel / review
  agents / doctor / probe / register-project / projects / dashboard
  _execute <task_id> <attempt>   内部 worker：亲自 spawn 执行器并等待，回收真实退出码
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
import completion_notify
from contextlib import contextmanager, nullcontext
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

try:
    import msvcrt  # Windows only
except ImportError:  # pragma: no cover
    msvcrt = None

ROOT = Path(__file__).resolve().parent
# 支持环境变量覆盖数据目录：回归测试在隔离目录运行，且 worker 子进程继承同一套路径
TASK_DIR = Path(os.environ.get("AF_TASK_DIR") or (ROOT / "tasks"))
LOG_DIR = Path(os.environ.get("AF_LOG_DIR") or (ROOT / "logs"))
CFG_PATH = Path(os.environ.get("AF_CFG_PATH") or (ROOT / "agents.json"))
PROJECTS_PATH = Path(os.environ.get("AF_PROJECTS_PATH") or (ROOT / "projects.json"))
ENGINE_VERSION = "3.3.3"   # 文件事件收件、心跳/本聊天worker恢复、纯就绪静默与首次投递计时
DEFAULT_TIMEOUT = 900


def shared_root() -> Path | None:
    """共享项目目录（唯一授权范围）。从当前 cfg 动态读取，兼容回归隔离目录。"""
    try:
        v = load_cfg().get("shared_root")
    except Exception:
        return None
    return Path(v).resolve() if v else None


def _within_scope(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 项目映射（轻量派工路由配置；不替代统一登记表，不是资产归属登记）
# ---------------------------------------------------------------------------
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def normalize_dir(raw) -> Path:
    """目录别名归一：绝对路径 → realpath（解符号链接/目录联接）→ 去尾分隔符。
    返回真实路径用于展示与落盘；比较请用 path_key（Windows 大小写不敏感）。"""
    s = str(raw).strip().strip('"')
    if not s:
        raise ValueError("路径为空")
    p = Path(os.path.expandvars(s)).expanduser()
    if not p.is_absolute():
        raise ValueError(f"路径必须为绝对路径: {p}")
    rp = Path(os.path.realpath(str(p)))
    return Path(os.path.normpath(str(rp)))


def path_key(raw) -> str:
    return str(normalize_dir(raw)).casefold()


def load_projects() -> dict:
    if not PROJECTS_PATH.exists():
        return {"version": 1, "projects": []}
    with open(PROJECTS_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_projects(d: dict) -> None:
    PROJECTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROJECTS_PATH.with_name(
        f"{PROJECTS_PATH.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROJECTS_PATH)


def _project_entry_key(e: dict) -> str:
    # Recompute from the real path: a cached key must not hide a changed junction.
    return path_key(e["project_root"])


def _project_location(raw: str, root: Path, field: str, projects: list[dict]) -> str:
    """Resolve project metadata without creating files or directories.

    Outputs and handoffs belong to this project. An existing AGENTS.md/GEMINI.md
    in an ancestor directory may be explicitly referenced as a shared rule.
    """
    if not raw:
        return ""
    p = Path(os.path.expandvars(clean_str(raw))).expanduser()
    p = Path(os.path.realpath(str(p if p.is_absolute() else root / p)))
    inside = _within_scope(p, root)
    ancestor_rule = (field == "rules_entry" and p.name.upper() in {"AGENTS.MD", "GEMINI.MD"}
                     and _within_scope(root, p.parent) and p.is_file())
    if not inside and not ancestor_rule:
        raise ValueError(f"{field} 路径不属于项目 {root}: {p}；跨项目路径拒绝")
    for other in projects:
        other_root = normalize_dir(other["project_root"])
        if path_key(other_root) == path_key(root):
            continue
        # A registered child is a separate project, even inside a larger repo.
        if inside and _within_scope(other_root, root) and _within_scope(p, other_root):
            raise ValueError(f"{field} 指向其他已登记项目 {other['project_id']}: {p}")
    if field == "rules_entry" and not p.is_file():
        raise ValueError(f"rules_entry 必须是已存在的规则文件: {p}")
    if field == "outputs" and p.exists() and not p.is_dir():
        raise ValueError(f"outputs 必须是目录路径: {p}")
    return str(p)


def api_register_project(project_id: str, project_root: str, rules_entry: str = "",
                         handoff: str = "", outputs: str = "",
                         registered_by: str = "", notes: str = "") -> dict:
    """首次接入：核对目录存在后登记映射；重复接入幂等复用；冲突报歧义不覆盖。
    本映射只是派工路由配置，项目资产归属仍以唯一登记表 AGENT_REGISTRY.md 为准。"""
    project_id = clean_str(project_id or "").strip()
    if not _PROJECT_ID_RE.match(project_id):
        raise ValueError(f"project_id 不合法(字母/数字/._-，≤64 字符): {project_id!r}")
    root = normalize_dir(clean_str(project_root or ""))
    if not root.is_dir():
        raise ValueError(f"project_root 不存在或不是目录: {root}")
    rules_entry = clean_str(rules_entry or "")
    handoff = clean_str(handoff or "")
    outputs = clean_str(outputs or "")
    registered_by = clean_str(registered_by or "")
    notes = clean_str(notes or "")
    key = path_key(root)
    lock = PROJECTS_PATH.parent / f"{PROJECTS_PATH.name}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+b") as lf:
        if msvcrt:
            lf.seek(0)
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        try:
            data = load_projects()
            projects = data.setdefault("projects", [])
            by_id = [p for p in projects if p.get("project_id", "").casefold() == project_id.casefold()]
            by_path = [p for p in projects if _project_entry_key(p) == key]
            if len(by_id) > 1 or len(by_path) > 1:
                raise ValueError("现有项目映射存在 ID/目录歧义；拒绝覆盖或派工")
            if by_id:
                e = by_id[0]
                if _project_entry_key(e) != key:
                    raise ValueError(
                        f"映射歧义: project_id={e['project_id']} 已绑定 {e['project_root']}，"
                        f"不能复用于不同目录 {root}；不覆盖")
                if by_path and by_path[0] is not e:
                    raise ValueError(
                        f"映射歧义: project_id={project_id} 已存在(根 {e['project_root']})，"
                        f"但该目录已被 {by_path[0]['project_id']} 登记；报告歧义，不覆盖")
                supplied = {k: _project_location(v, root, k, projects) for k, v in
                            (("rules_entry", rules_entry), ("handoff", handoff), ("outputs", outputs)) if v}
                changed = [f"{k}: 已={e.get(k) or ''} 新={v}" for k, v in
                           list(supplied.items()) + [("notes", notes)] if v and (
                               path_key(e[k]) != path_key(v) if k != "notes" and e.get(k)
                               else e.get(k, "") != v)]
                if changed:
                    raise ValueError(
                        f"project_id={project_id} 已登记且字段与本次提供不一致，报告歧义不覆盖；"
                        f"差异: {'; '.join(changed)}")
                e["last_reused_at"] = now()
                save_projects(data)
                e["reused"] = True     # 幂等复用标记（不落盘）
                return e
            if by_path:
                raise ValueError(
                    f"映射歧义: 目录 {root} 已被 project_id={by_path[0]['project_id']} 登记，"
                    f"不得再以 {project_id} 重复登记；报告歧义，不覆盖")
            locations = {k: _project_location(v, root, k, projects) for k, v in
                         (("rules_entry", rules_entry), ("handoff", handoff), ("outputs", outputs))}
            entry = {
                "project_id": project_id,
                "project_root": str(root),
                "path_key": key,
                **locations,
                "registered_at": now(),
                "registered_by": registered_by,
                "notes": notes,
            }
            projects.append(entry)
            save_projects(data)
            return entry
        finally:
            if msvcrt:
                lf.seek(0)
                try:
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def api_list_projects() -> dict:
    data = load_projects()
    return {"mapping_file": str(PROJECTS_PATH), "projects": data.get("projects", []),
            "note": "仅派工路由配置；项目资产归属以唯一登记表 AGENT_REGISTRY.md 为准"}


def resolve_project(ref: str) -> dict:
    """按 project_id 或目录别名（大小写/尾分隔符/联接归一后）解析唯一项目。
    多个候选或未登记时报歧义并停止，不擅自选择。"""
    ref = clean_str(ref or "").strip()
    if not ref:
        raise ValueError("project 为空")
    projects = load_projects().get("projects", [])
    if not projects:
        raise ValueError("项目映射为空：首次使用请先 register_project 核对并登记正式目录，再派工")
    by_id = [p for p in projects if p.get("project_id", "").casefold() == ref.casefold()]
    by_path: list[dict] = []
    try:
        key = path_key(ref)
        by_path = [p for p in projects if _project_entry_key(p) == key]
    except Exception:
        pass
    matches = list(by_id) + [p for p in by_path if p not in by_id]
    if len(matches) > 1:
        ids = [p["project_id"] for p in matches]
        raise ValueError(f"项目歧义: {ref} 同时匹配 {ids}；报告歧义并停止派工，不擅自选择")
    if not matches:
        known = ", ".join(p.get("project_id", "?") for p in projects)
        raise ValueError(f"未登记项目: {ref}。已登记: {known}。"
                         f"首次使用请先 register_project 核对正式目录后再派工")
    result = dict(matches[0])
    root = normalize_dir(result["project_root"])
    if not root.is_dir():
        raise ValueError(f"项目目录缺失，不自动换目录重试: {root}")
    for field in ("rules_entry", "handoff", "outputs"):
        result[field] = _project_location(result.get(field, ""), root, field, projects)
    return result


def _match_project_by_cwd(cwd: str) -> dict | None:
    """cwd 反查已登记项目：cwd 等于或位于某 project_root 内。多个命中报歧义。"""
    target = normalize_dir(cwd)
    hits = [p for p in load_projects().get("projects", [])
            if _project_entry_key(p) == path_key(target)
            or _within_scope(target, Path(p["project_root"]))]
    if len(hits) > 1:
        ids = [p["project_id"] for p in hits]
        raise ValueError(f"项目歧义: cwd={target} 同时落在 {ids} 的项目范围内；"
                         f"报告歧义并停止派工，不擅自选择")
    return hits[0] if hits else None


def assert_project_scope(project_path: Path, project_root: Path, project_id: str = "") -> None:
    """【仅 cwd 参数 / project_path 字段校验】任务工作目录必须落在所属项目根内。
    语义边界（重要，勿夸大）：这里校验的只是派工器传给执行器子进程的 cwd 参数与
    任务记录字段，是路径约定，不是 OS/沙箱级文件访问权限隔离；执行器进程在 OS
    层面仍可能读写范围外路径。文档一律称「cwd 参数校验」，不得写「目录隔离」。"""
    if not _within_scope(project_path, project_root):
        raise ValueError(
            f"cwd 参数越界(仅参数校验，非文件访问隔离): {project_path} "
            f"不在项目 {project_id or '?'} 范围 {project_root} 内")


def _sync_handoff() -> None:
    """由派工器单一写入 shared/HANDOFF.md；独立文件锁避免多任务并发覆盖。"""
    root = shared_root()
    if not root:
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / "outputs").mkdir(parents=True, exist_ok=True)
        hp = root / "HANDOFF.md"
        lock = root / "HANDOFF.md.lock"
        with open(lock, "a+b") as lf:
            if msvcrt:
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            try:
                all_tasks = []
                for p in sorted(TASK_DIR.glob("*.json"),
                                key=lambda x: x.stat().st_mtime, reverse=True):
                    try:
                        all_tasks.append(json.loads(p.read_text(encoding="utf-8")))
                    except Exception:
                        continue
                # 只同步属于 shared 试点的任务；其他项目的任务留在工作台任务记录，
                # 不混入本交接文件（任务绑定 project_id，不串项目）。
                def _in_shared(t: dict) -> bool:
                    pr = t.get("project_root")
                    if pr:
                        try:
                            return _within_scope(Path(pr), root)
                        except Exception:
                            return False
                    pp = t.get("project_path")
                    try:
                        return bool(pp) and _within_scope(Path(pp), root)
                    except Exception:
                        return False
                tasks = [t for t in all_tasks if _in_shared(t)]
                active = [t for t in tasks if t.get("status") in UNFINISHED_STATES]
                notable = [t for t in tasks if t.get("status") in
                           ("review", "changes_requested", "accepted")]
                # 当前任务优先指向需要接手的活跃任务，其次最近完成/待验收任务；
                # 失败/取消任务仍完整列在下方「最近任务」表中，不顶替当前任务。
                cur = active[0] if active else (notable[0] if notable else (tasks[0] if tasks else None))
                nxt = {
                    "ready": "等待 worker 启动 → get_status 轮询",
                    "running": "等待本轮结束 → get_status 轮询",
                    "cancelling": "等待取消确认 → 只有 cancelled_confirmed=true 才算已停止",
                    "cancel_failed": "取消未确认，检查 unconfirmed_pids，绝不宣称成功",
                    "waiting_input": "等待主控补充输入",
                    "review": "get_result 取本轮成果 → review_task(accepted/changes_requested)",
                    "changes_requested": "rework_task 发起返工（可换执行者）",
                    "failed": "查看本轮 .a<N>.result.txt 诊断 → rework_task 修正或 cancel_task",
                    "cancelled": "终态，无需下一步",
                    "accepted": "已完成，无需下一步",
                }
                lines = [
                    "# 共享交接记录（派工器 agentflow 自动同步，单一写入）", "",
                    f"同步时间：{now()}",
                    f"共享项目目录：`{root}`",
                    f"稳定规则（唯一正文）：`{root / 'AGENTS.md'}`",
                    f"成果目录：`{root / 'outputs'}`",
                    f"机器记录：`{TASK_DIR}\\<task_id>.json`", "",
                    "## 当前任务", "",
                ]
                if not cur:
                    lines.append("（尚无任务）")
                else:
                    t = cur
                    rf = attempt_result_path(t["task_id"], t.get("attempt", 1))
                    out_files = sorted((root / "outputs").glob("*"),
                                       key=lambda x: x.stat().st_mtime, reverse=True)[:3]
                    out_desc = ", ".join(f"`{p.name}`" for p in out_files) or "（暂无）"
                    check = t.get("review_note") or t.get("rework_note") or "（未检查）"
                    lines += [
                        f"- 目标：{str(t.get('subject') or t.get('goal', ''))[:160]}",
                        f"- 任务 ID：`{t['task_id']}`",
                        f"- 当前主控实例：`{t.get('controller_instance') or '-'}`"
                        f"（角色 {t.get('controller')}，接管次数 {t.get('takeover_count', 0)}）",
                        f"- 执行实例：`{t.get('agent')} @ attempt {t.get('attempt')}`"
                        f"（executor_pid={t.get('executor_pid')}, worker_pid={t.get('worker_pid')}）",
                        f"- 允许修改范围：`{t.get('project_path')}`（必须在共享目录内）",
                        f"- 进度：status=`{t.get('status')}`, attempt={t.get('attempt')}, "
                        f"exit_code={t.get('exit_code')}, result_kind={t.get('result_kind')}, "
                        f"failure_reason={t.get('failure_reason')}",
                        f"- 成果路径：本轮 `{rf.name if rf.exists() else '(未生成)'}`；"
                        f"主成果 `{Path(t.get('result_file', '')).name}`；共享 outputs 最近：{out_desc}",
                        f"- 检查结果：{check}",
                        f"- 下一步：{nxt.get(t.get('status', ''), 'get_status 查看')}",
                    ]
                    if t.get("takeover_history"):
                        last = t["takeover_history"][-1]
                        lines.append(f"- 最近接管：{last.get('from_instance')} → "
                                     f"{last.get('to_instance')}；原因：{last.get('reason')}")
                lines += ["", "## 最近任务（最多 5 条）", "",
                          "| task_id | 状态 | 主控实例 | 执行者 | attempt | 下一步 |",
                          "| --- | --- | --- | --- | --- | --- |"]
                for t in tasks[:5]:
                    lines.append(f"| `{t.get('task_id')}` | {t.get('status')} | "
                                 f"{t.get('controller_instance') or t.get('controller')} | "
                                 f"{t.get('agent')} | {t.get('attempt')} | "
                                 f"{nxt.get(t.get('status', ''), 'get_status')} |")
                lines += ["", "## 接手顺序", "",
                          "`AGENTS.md` → `HANDOFF.md` → `outputs\\` 实际成果 → 再继续工作。",
                          "主控只传路径与验收条件，不复制整份文件内容；失败/取消/未完成不算成功。", ""]
                tmp = hp.with_suffix(f".md.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
                tmp.write_text("\n".join(lines), encoding="utf-8")
                os.replace(tmp, hp)
            finally:
                if msvcrt:
                    lf.seek(0)
                    try:
                        msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
    except Exception:
        pass  # 交接记录同步失败不影响任务状态转移


ACTIVE_STATES = {"ready", "running", "cancelling", "cancel_failed",
                 "review", "waiting_input", "changes_requested"}
TERMINAL_STATES = {"accepted", "cancelled", "failed"}
SUCCESS_STATES = {"review", "accepted", "changes_requested"}
UNFINISHED_STATES = {"ready", "running", "cancelling", "cancel_failed", "waiting_input"}

CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# 角色别名：主控身份与执行器名必须归一后比较，防止 antigravity/agy 名称漏洞
ROLE_ALIASES = {
    "codex": "codex", "gpt": "codex", "openai-codex": "codex", "codex-cli": "codex",
    "agy": "antigravity", "ag": "antigravity", "antigravity": "antigravity",
    "antigravity-cli": "antigravity", "antigravity_cli": "antigravity",
    "wb": "workbuddy", "workbuddy": "workbuddy", "workbuddy-desktop": "workbuddy",
    "workbuddy_connector": "workbuddy", "wb_agent": "workbuddy-agent",
    "cbc": "codebuddy-cli", "codebuddy": "codebuddy-cli", "codebuddy-cli": "codebuddy-cli",
}


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def clean_str(s: str) -> str:
    """修复 MCP 客户端可能传入的 lone/拆分 UTF-16 surrogate，保证能写 UTF-8 文件。"""
    if not isinstance(s, str):
        return s
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        try:
            return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        except Exception:
            return s.encode("utf-8", "replace").decode("utf-8", "replace")


def clean_obj(o):
    if isinstance(o, str):
        return clean_str(o)
    if isinstance(o, dict):
        return {clean_str(k) if isinstance(k, str) else k: clean_obj(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean_obj(x) for x in o]
    return o


def normalize_role(name: str | None) -> str:
    if not name:
        return "unspecified"
    key = str(name).strip().lower()
    return ROLE_ALIASES.get(key, key)


def identity_of(role: str, instance: str) -> str:
    """主控身份显示：instance 已含角色前缀时不重复拼接。"""
    if not instance:
        return role
    if instance.startswith(role + "@") or "@" in instance:
        return instance
    return f"{role}@{instance}"


def load_cfg() -> dict:
    with open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)


def task_path(task_id: str) -> Path:
    return TASK_DIR / f"{task_id}.json"


def result_path(task_id: str) -> Path:
    return TASK_DIR / f"{task_id}.result.txt"


def attempt_result_path(task_id: str, attempt: int) -> Path:
    return TASK_DIR / f"{task_id}.a{attempt}.result.txt"


def load_task(task_id: str) -> dict:
    p = task_path(task_id)
    if not p.exists():
        raise KeyError(f"任务不存在: {task_id}")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_task(task: dict) -> None:
    p = task_path(task["task_id"])
    tmp = p.with_suffix(f".json.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(task, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def locked_update(task_id: str, mutator) -> dict:
    """串行化读-改-写；所有状态转移都必须在同一把锁内完成。"""
    lock = TASK_DIR / f"{task_id}.lock"
    with open(lock, "a+b") as lf:
        if msvcrt:
            lf.seek(0)
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        try:
            t = load_task(task_id)
            mutator(t)
            save_task(t)
            return t
        finally:
            if msvcrt:
                lf.seek(0)
                try:
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# 进程身份：用 Win32 API 取创建时间，防止 PID 复用导致「假停止」
# ---------------------------------------------------------------------------
class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _open_process(pid: int):
    try:
        return ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    except Exception:
        return None


def _tasklist_alive(pid: int) -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, errors="replace", timeout=8)
        raw = out.stdout if isinstance(out.stdout, bytes) else out.stdout.encode("utf-8", "replace")
        return str(pid).encode() in raw
    except Exception:
        return False


def pid_identity(pid: int) -> int | None:
    """返回进程创建时间(FILETIME ticks)；None=确已不存在，0=存活但创建时间未知。"""
    if not pid:
        return None
    h = _open_process(pid)
    if not h:
        # OpenProcess 偶发失败不能当成「进程已停止」，用 tasklist 兜底
        return 0 if _tasklist_alive(pid) else None
    try:
        c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        ok = ctypes.windll.kernel32.GetProcessTimes(
            h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u))
        if not ok:
            return 0
        return (c.dwHighDateTime << 32) | c.dwLowDateTime
    except Exception:
        return 0
    finally:
        try:
            ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            pass


def pid_alive(pid: int) -> bool:
    h = _open_process(pid)
    if not h:
        return _tasklist_alive(pid)
    try:
        ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
    return True


def kill_tree(pid: int) -> bool:
    if not pid or not pid_alive(pid):
        return False
    r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, text=True, errors="replace")
    return r.returncode == 0


def build_env(cfg: dict, agent_name: str) -> dict:
    env = os.environ.copy()
    env.update(cfg.get("environment", {}))
    env.update(cfg["agents"][agent_name].get("extra_env", {}))
    env["GIT_PAGER"] = "cat"
    env["NO_COLOR"] = "1"
    # 本机网关 / 本机 MCP 一律不走代理
    prev = env.get("NO_PROXY", "")
    env["NO_PROXY"] = ",".join([x for x in [prev, "127.0.0.1", "localhost"] if x])
    env["no_proxy"] = env["NO_PROXY"]
    return env


def resolve_args(agent_cfg: dict, prompt_file: Path, result_file: Path, prompt: str,
                 project_root: str = "") -> list[str]:
    args = []
    sr = str(shared_root() or "")
    proot = project_root or sr
    for a in agent_cfg["command"]:
        a = a.replace("{SHARED_ROOT}", sr)
        a = a.replace("{PROJECT_ROOT}", proot)
        a = a.replace("{PROMPT_FILE}", str(prompt_file))
        a = a.replace("{RESULT_FILE}", str(result_file))
        a = a.replace("{PROMPT_INLINE}", prompt)
        args.append(a)
    return args


def _extract_json_response(stdout_text: str) -> str:
    """只解析本轮 stdout；绝不跨 attempt 拼接。"""
    lines = [ln.strip() for ln in stdout_text.splitlines() if ln.strip().startswith("{")]
    for ln in reversed(lines):
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if isinstance(obj, dict) and "response" in obj:
            return str(obj.get("response", ""))
        if isinstance(obj, dict) and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            return str(obj["result"].get("response", ""))
    return ""


def _json_object(text: str) -> dict | None:
    try:
        obj = json.loads(text.strip())
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _structured_from_text(agent: str, goal: str) -> dict | None:
    if agent == "wb_agent" or normalize_role(agent) != "workbuddy":
        return None
    obj = _json_object(goal)
    if obj and obj.get("tool"):
        return {"tool": str(obj["tool"]), "arguments": dict(obj.get("arguments", {})),
                **({"rework_note": str(obj["rework_note"])} if obj.get("rework_note") else {})}
    return {"tool": "domain_search", "arguments": {"query": goal}}


def _compose_prompt(task: dict) -> str:
    """结构化请求与自然语言返工分离：wb 任务永远输出结构化 JSON。
    文本任务在头部附上任务保存的项目绑定（只传路径，不复制规则内容），
    确保执行者读的是所属项目的规则与记录，成果落到该项目约定位置。"""
    header = ""
    if task.get("project_id"):
        header = (
            f"[项目绑定] project_id={task['project_id']} project_root={task.get('project_root')}\n"
            f"[规则入口] {task.get('project_rules') or '（未登记，按项目内已有规则文件）'}\n"
            f"[成果位置] {task.get('project_outputs') or '项目内约定交付目录'}\n"
            f"执行前先读上述规则入口与项目内既有任务记录（只读与当前任务相关部分）；"
            f"修改与成果仅限该项目的正式目录与约定交付位置，不混入其他项目。\n"
            f"（说明：以下 cwd/路径校验只是派工器参数校验，不是文件访问隔离。）\n"
            f"\n"
        )
    sr = task.get("structured_request")
    if sr:
        payload = {"tool": sr.get("tool"), "arguments": dict(sr.get("arguments", {}))}
        if task.get("attempt", 1) > 1 and task.get("rework_note"):
            # 保留原工具名/参数；返工意见单独字段，桥接会明确拒绝自然语言返工
            payload["rework_note"] = task["rework_note"]
        return json.dumps(payload, ensure_ascii=False)
    goal = task["goal"]
    if task.get("attempt", 1) > 1:
        return header + (
            f"这是一个返工任务（第 {task['attempt']} 次尝试，task_id={task['task_id']}）。\n"
            f"原始目标:\n{goal}\n\n"
            f"上一轮复核意见（请据此修正，不要重复已通过的部分）:\n{task.get('review_note','')}\n\n"
            f"请直接给出完整修正结果。"
        )
    return header + goal


# ---------------------------------------------------------------------------
# Worker：亲自 spawn 执行器 → 真实退出码 / 超时 / 本轮结果 / 终态
# ---------------------------------------------------------------------------
@contextmanager
def attempt_execution_guard(task_id: str, attempt: int):
    """OS releases this lock on process death; duplicate workers never open logs."""
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    with open(TASK_DIR / f"{task_id}.a{attempt}.execute.lock", "a+b") as lock:
        acquired = False
        try:
            if msvcrt:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - non-Windows development
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            pass
        try:
            yield acquired
        finally:
            if acquired:
                if msvcrt:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _execute_attempt(task_id: str, attempt: int):
    with attempt_execution_guard(task_id, attempt) as acquired:
        if not acquired:
            return False
        claimed = []

        def claim(x):
            if x.get("attempt") != attempt or x.get("status") != "ready" or x.get("cancel_requested"):
                return
            owner_start = pid_identity(os.getpid())
            x.update(status="running", execution_attempt=attempt,
                     execution_owner_pid=os.getpid(), execution_owner_start=owner_start,
                     execution_token=uuid.uuid4().hex, worker_pid=os.getpid(), worker_start=owner_start)
            claimed.append(True)

        locked_update(task_id, claim)
        if not claimed:
            return False
        _execute_attempt_owned(task_id, attempt)
        return True


def _execute_attempt_owned(task_id: str, attempt: int):
    cfg = load_cfg()
    t = load_task(task_id)
    if t.get("attempt") != attempt:
        return  # 已被新 attempt 取代
    # 立即取消：worker 醒来时取消标志已置位，绝不启动执行器
    if t.get("cancel_requested"):
        def _short_circuit(x: dict):
            if x.get("attempt") != attempt:
                return
            x["status"] = "cancelled" if x.get("cancelled_confirmed") is True else "cancelling"
            x.setdefault("history", []).append({
                "attempt": attempt, "agent": t["agent"], "action": "cancelled_before_executor_start",
                "at": now(),
            })
        locked_update(task_id, _short_circuit)
        completion_notify.emit(task_id, attempt, load_task, locked_update)
        return
    # 【仅 project_path 字段校验】确保任务记录里的 cwd 字段仍落在【该任务所属项目】
    # 根范围内（project_root 持久化在任务记录里，不随主控切换目录/会话改变），
    # 防止历史/被篡改记录把子进程 cwd 指到外部。这不是文件访问权限隔离：
    # 执行器进程本身在 OS 层面能否读写范围外路径，不受此处控制。
    # 兼容：无 project_root 的历史任务回退 shared_root 校验。
    root = Path(t["project_root"]) if t.get("project_root") else shared_root()
    if root and not _within_scope(Path(t["project_path"]), root):
        def _scope_fail(x: dict):
            if x.get("attempt") != attempt:
                return
            x["status"] = "failed"
            x["failure_reason"] = "scope_violation_project_path_outside_shared_root"
            x["finished_at"] = now()
            x.setdefault("history", []).append({
                "attempt": attempt, "agent": t["agent"], "action": "scope_rejected", "at": now()})
        locked_update(task_id, _scope_fail)
        _sync_handoff()
        completion_notify.emit(task_id, attempt, load_task, locked_update)
        return
    agent = t["agent"]
    ac = cfg["agents"][agent]

    prompt_file = TASK_DIR / f"{task_id}.prompt.txt"
    rf = attempt_result_path(task_id, attempt)      # 本轮独立结果
    out_log = LOG_DIR / f"{task_id}.a{attempt}.stdout.log"
    err_log = LOG_DIR / f"{task_id}.a{attempt}.stderr.log"
    main_rf = result_path(task_id)

    prompt_text = _compose_prompt(t)
    prompt_file.write_text(prompt_text, encoding="utf-8")
    if rf.exists():
        rf.unlink()

    stdout_f = open(out_log, "wb")   # 每轮独立、覆盖写，杜绝跨轮旧结果
    stderr_f = open(err_log, "wb")
    stdout_f.write(f"===== attempt {attempt} | {now()} | agent={agent} =====\n".encode())
    stdout_f.flush()

    argv = resolve_args(ac, prompt_file, rf, prompt_text,
                        project_root=t.get("project_root") or "")
    env = build_env(cfg, agent)
    if ac.get("remote_runtime") == "workbuddy":
        env["AF_TASK_FILE"] = str(task_path(task_id))
        env["AF_WB_STATE"] = str(wb_state_path(t))
        if t.get("model"):
            env["AF_WB_MODEL"] = t["model"]
    stdin_pipe = subprocess.PIPE if ac.get("prompt_mode") == "stdin" else subprocess.DEVNULL
    proc = subprocess.Popen(
        argv, cwd=t["project_path"], env=env, stdin=stdin_pipe,
        stdout=stdout_f, stderr=stderr_f,
        creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
    )
    locked_update(task_id, lambda x: x.update({
        "executor_pid": proc.pid,
        "executor_start": pid_identity(proc.pid),
        "status": "running" if not x.get("cancel_requested") else x.get("status", "cancelling"),
        "started_at": x.get("started_at") or now(),
        "attempt_files": {"stdout": str(out_log), "stderr": str(err_log), "result": str(rf)},
    }))

    if ac.get("prompt_mode") == "stdin":
        try:
            proc.stdin.write((prompt_text + "\n").encode("utf-8"))
            proc.stdin.flush()
            proc.stdin.close()
        except BrokenPipeError:
            pass

    timeout = int(t.get("timeout_seconds") or cfg.get("default_timeout_seconds") or DEFAULT_TIMEOUT)
    timed_out = False
    try:
        exit_code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        try:
            exit_code = proc.wait(timeout=15)
        except Exception:
            exit_code = -9
        if ac.get("remote_runtime") == "workbuddy":
            _stop_wb_runtime(t)
    finally:
        try:
            stdout_f.close()
        except Exception:
            pass
        try:
            stderr_f.close()
        except Exception:
            pass

    remote_stop = _stop_wb_runtime(load_task(task_id))
    if ac.get("remote_runtime") == "workbuddy":
        locked_update(task_id, lambda x: x.update({"remote_stop": remote_stop}))

    # 若执行器未用 -o 落盘，只从【本轮】stdout 提取 JSON response
    if not rf.exists() or rf.stat().st_size == 0:
        try:
            stdout_text = out_log.read_text(encoding="utf-8", errors="replace")
        except Exception:
            stdout_text = ""
        extracted = _extract_json_response(stdout_text)
        if extracted:
            rf.write_text(extracted, encoding="utf-8")

    has_result = rf.exists() and rf.stat().st_size > 0
    diagnostic = False
    result_text = ""
    if has_result:
        result_text = rf.read_text(encoding="utf-8", errors="replace")
        diagnostic = result_text.startswith((
            "WB_BRIDGE_ERROR", "WB_BRIDGE_RPC_ERROR", "WB_BRIDGE_REFUSED",
            "WB_BRIDGE_DENIED", "WB_BRIDGE_ISERROR"))

    def finalize(x: dict):
        if x.get("attempt") != attempt:
            return
        x["exit_code"] = exit_code
        x["timed_out"] = timed_out
        x["finished_at"] = now()
        x["revision"] = x.get("revision", 0) + 1

        # 取消中：worker 不自行宣称已取消，交由 api_cancel 核实进程树
        if x.get("cancel_requested") and x.get("status") not in ("failed", "review", "accepted"):
            x["status"] = "cancelled" if x.get("cancelled_confirmed") is True else "cancelling"
            x.setdefault("history", []).append({
                "attempt": attempt, "agent": agent, "action": "attempt_end_cancelling",
                "at": now(), "exit_code": exit_code, "timed_out": timed_out,
            })
            return

        ok = (exit_code == 0) and (not timed_out) and has_result and (not diagnostic) and remote_stop.get("confirmed") is True
        if ok:
            shutil.copy2(rf, main_rf)
            x["result_attempt"] = attempt
            x["result_kind"] = "success"
            x["status"] = "review"
            x.pop("failure_reason", None)
        else:
            # 关键：失败轮删除主成果，get_result 绝不会读到上一轮成功结果
            if main_rf.exists():
                main_rf.unlink()
            x["result_attempt"] = None
            x["result_kind"] = "diagnostic" if has_result else None
            x["status"] = "failed"
            if remote_stop.get("confirmed") is not True:
                x["failure_reason"] = "workbuddy_runtime_stop_unconfirmed"
            elif timed_out:
                x["failure_reason"] = f"timeout_after_{timeout}s"
            elif exit_code != 0 and diagnostic:
                x["failure_reason"] = f"nonzero_exit_{exit_code}_bridge_error"
            elif exit_code != 0:
                x["failure_reason"] = f"nonzero_exit_{exit_code}"
            elif diagnostic:
                x["failure_reason"] = "bridge_reported_error"
            else:
                x["failure_reason"] = "empty_result"
            x["failure_category"] = classify_failure(
                x,
                err_log.read_text(encoding="utf-8", errors="replace") if err_log.exists() else "",
                (out_log.read_text(encoding="utf-8", errors="replace") if out_log.exists() else "")
                + "\n" + result_text)
        x.setdefault("history", []).append({
            "attempt": attempt, "agent": agent, "action": "attempt_end",
            "at": now(), "exit_code": exit_code, "timed_out": timed_out,
            "status": x["status"], "result_bytes": rf.stat().st_size if rf.exists() else 0,
        })

    locked_update(task_id, finalize)
    _sync_handoff()
    completion_notify.emit(task_id, attempt, load_task, locked_update)


def _spawn_notification(task_id: str, attempt: int) -> None:
    """One-shot transport only; never starts an executor or another business run."""
    if not load_task(task_id).get("completion_notification"):
        return
    env = os.environ.copy()
    env.update(AF_TASK_DIR=str(TASK_DIR), AF_LOG_DIR=str(LOG_DIR),
               AF_CFG_PATH=str(CFG_PATH), AF_PROJECTS_PATH=str(PROJECTS_PATH))
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_notify", task_id, str(attempt)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW)


class WorkerSpawnNotStarted(OSError):
    """Popen failed before a process existed; registration errors are not this type."""


def _spawn_worker(task_id: str, attempt: int) -> int:
    wenv = os.environ.copy()
    wenv["AF_TASK_DIR"] = str(TASK_DIR)
    wenv["AF_LOG_DIR"] = str(LOG_DIR)
    wenv["AF_CFG_PATH"] = str(CFG_PATH)
    wenv["AF_PROJECTS_PATH"] = str(PROJECTS_PATH)
    try:
        worker = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "_execute", task_id, str(attempt)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=wenv, creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
        )
    except OSError as exc:
        raise WorkerSpawnNotStarted(str(exc)) from exc

    def register(x: dict):
        if x.get("attempt") != attempt:
            return
        # A foreground invocation may have won the execution lock. Preserve the
        # actual owner so cancel/recover cannot miss it or target a skipped worker.
        owned = x.get("execution_attempt") == attempt and x.get("execution_owner_pid")
        x["worker_pid"] = x["execution_owner_pid"] if owned else worker.pid
        x["worker_start"] = x.get("execution_owner_start") if owned else pid_identity(worker.pid)
        # 原子清除恢复占位：新 worker 已登记，此后才允许下一次 recover。
        # 登记与清占位在同一把任务锁内完成，杜绝「占位未清却已被二次恢复」。
        if x.get("recovery_pending"):
            x["recovery_pending"] = False
            x["recovery_claimed_by"] = worker.pid
            x["recovery_claimed_at"] = now()

    locked_update(task_id, register)
    return worker.pid


# ---------------------------------------------------------------------------
# API（CLI 与 MCP 共用）
# ---------------------------------------------------------------------------
def _assert_owner(t: dict, controller: str, instance: str, action: str) -> None:
    """修改类操作必须来自任务所有者；本地 CLI（controller 为空）视为管理员。"""
    if not controller:
        return
    t_role = normalize_role(t.get("controller"))
    if t_role == "unspecified":
        return
    if t_role != normalize_role(controller):
        raise ValueError(f"主控不匹配: 任务主控={t_role}，调用主控={normalize_role(controller)}，动作={action}")
    ti = t.get("controller_instance") or ""
    if ti and instance and ti != instance:
        raise ValueError(f"主控实例不匹配: 任务实例={ti}，调用实例={instance}，动作={action}")


def api_agents() -> list[dict]:
    cfg = load_cfg()
    return [{"name": n, "label": a["label"], "enabled": bool(a.get("enabled")),
             "capability": a.get("capability", "")} for n, a in cfg["agents"].items()]


def wb_state_path(t: dict) -> Path:
    return attempt_result_path(t["task_id"], t["attempt"]).with_suffix(".wb-state.json")


def _stop_wb_runtime(t: dict) -> dict:
    """Stop only this attempt's native runtime; never treat local bridge exit as remote stop."""
    if load_cfg()["agents"].get(t["agent"], {}).get("remote_runtime") != "workbuddy":
        return {"confirmed": True, "applicable": False}
    state_file = wb_state_path(t)
    if not state_file.exists():
        # Once an executor existed, lack of a receipt is an unknown outcome.
        return {"confirmed": not bool(t.get("executor_pid")), "reason": "no_runtime_receipt"}
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if (state.get("task_id"), state.get("attempt"), state.get("project_root", "").casefold()) != (
                t["task_id"], t["attempt"], t["project_root"].casefold()):
            raise ValueError("remote runtime task/project binding mismatch")
        previous = t.get("remote_stop") or {}
        if (state.get("stopped") and previous.get("confirmed") is True
                and previous.get("attempt") == t["attempt"]
                and previous.get("native_session_id") == state.get("native_session_id")):
            return previous  # A later reused PID cannot invalidate the recorded original exit.
        if not state.get("stopped"):
            ac = load_cfg()["agents"][t["agent"]]
            r = subprocess.run(ac["command"][:2] + ["--stop", str(state_file)],
                               env=build_env(load_cfg(), t["agent"]), capture_output=True,
                               timeout=25, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0:
                return {"confirmed": False, "reason": "native_runtime_stop_failed"}
            state = json.loads(state_file.read_text(encoding="utf-8"))
        # Sidecar confirms the session is gone; the exact original PID must also exit.
        deadline = time.time() + 5
        while state.get("pid") and pid_alive(state["pid"]) and time.time() < deadline:
            time.sleep(.1)
        return {"confirmed": bool(state.get("stopped")) and (
                    not state.get("pid") or not pid_alive(state["pid"])),
                "pid": state.get("pid"), "session_id": state.get("acp_session_id"),
                "attempt": t["attempt"], "native_session_id": state.get("native_session_id")}
    except Exception as e:
        return {"confirmed": False, "reason": type(e).__name__}


RESOURCE_ACTIVE_STATES = {"ready", "running", "cancelling", "cancel_failed"}
FAILURE_UPSTREAM_KEYS = ("bad gateway", "502", "503", "429", "empty conversation id",
                         "failed to start conversation", "upstream", "service unavailable")
FAILURE_AUTH_KEYS = ("authentication failed", "authorization code", "oauth",
                     "invalid_grant", "auth timed out")


@contextmanager
def resource_guard():
    """项目资源锁的全局串行化：与任务级锁分开，避免跨任务读写竞争。"""
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    with open(TASK_DIR / ".resource-lock.lock", "a+b") as lf:
        if msvcrt:
            lf.seek(0)
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if msvcrt:
                lf.seek(0)
                try:
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def resource_conflict(project_id: str, resource: str, exclude_task_id: str = "") -> str:
    """返回持有同项目同资源锁的活动任务 ID；无冲突返回空串。调用方须持有 resource_guard。"""
    if not resource:
        return ""
    for t in api_list(all_tasks=True):
        if t.get("project_id") != project_id or t.get("resource_lock") != resource:
            continue
        if t.get("task_id") == exclude_task_id:
            continue
        if t.get("status") in RESOURCE_ACTIVE_STATES:
            return str(t.get("task_id") or "?")
    return ""


def classify_failure(task: dict, stderr_tail: str = "", stdout_tail: str = "") -> str:
    """按失败原因 + 本轮日志尾部归类；只读，不修改任务。"""
    reason = str(task.get("failure_reason") or "")
    text = (reason + "\n" + stderr_tail[-4000:] + "\n" + stdout_tail[-4000:]).lower()
    if task.get("timed_out") or "timeout_after_" in text:
        return "timeout"
    if any(k in text for k in FAILURE_AUTH_KEYS):
        return "auth"
    if any(k in text for k in FAILURE_UPSTREAM_KEYS):
        return "upstream"
    if "workbuddy_runtime_stop_unconfirmed" in text or "stop_unconfirmed" in text:
        return "runtime_unconfirmed"
    if "bridge_error" in text or "bridge_reported" in text:
        return "bridge"
    return "local"


def api_submit(agent: str, prompt: str, subject: str = "", cwd: str = "",
               project: str = "", controller: str = "", controller_instance: str = "",
               task_id: str | None = None, timeout_seconds: int | None = None,
               executor_instance: str | None = None,
               notification_thread_id: str = "", notification_turn_id: str = "",
               require_visible_session: bool = False, resource_lock: str = "",
               model: str = "") -> dict:
    if notification_thread_id and not notification_turn_id:
        raise ValueError("notification_turn_id required with notification_thread_id; refusing silently unbound notification")
    if notification_turn_id and normalize_role(controller) != "codex":
        raise ValueError("Codex completion push requires a Codex origin controller")
    notification = (completion_notify.binding(notification_thread_id, notification_turn_id, controller_instance)
                    if notification_turn_id else None)
    cfg = load_cfg()
    if agent not in cfg["agents"]:
        raise ValueError(f"未知执行器: {agent}")
    ac = cfg["agents"][agent]
    if agent == "wb_agent" and require_visible_session:
        raise ValueError("WORKBUDDY_VISIBLE_SESSION_UNAVAILABLE: installed 5.9.2 has no external local desktop-session API; no task created or hidden execution started")
    if not ac.get("enabled"):
        raise ValueError(f"执行器 {agent} 未启用: {ac.get('capability')}")
    # ---- 项目绑定：先确定，再派工；不确定就停止，绝不静默回退 ----
    # project 参数可以是 project_id 或项目目录（别名归一后匹配）；
    # 仅给 cwd 时反查已登记项目；两者都没有 → 停止派工，不回退 shared/工作台目录。
    prj: dict | None = None
    if project:
        prj = resolve_project(project)
    elif cwd:
        prj = _match_project_by_cwd(cwd)
        if prj is None:
            known = ", ".join(p.get("project_id", "?") for p in
                              load_projects().get("projects", [])) or "（空）"
            raise ValueError(
                f"cwd={cwd} 不在任何已登记项目内，停止派工（不回退 shared/工作台目录/上一次项目）。"
                f"已登记项目: {known}；首次使用请先 register_project 接入该项目")
        prj = resolve_project(prj["project_id"])
    else:
        known = ", ".join(p.get("project_id", "?") for p in
                          load_projects().get("projects", [])) or "（空）"
        raise ValueError(
            "未指定 project 且无法从上下文确定项目，停止派工"
            "（多项目环境不静默回退到 shared/工作台目录/上一次项目）。"
            f"已登记项目: {known}；请按当前会话上下文指定所属项目")
    proj_root = Path(prj["project_root"])
    if not proj_root.is_dir():
        raise ValueError(f"任务所属项目目录缺失(不自动换目录重试): {proj_root} ({prj['project_id']})")
    if cwd:
        project_path = normalize_dir(cwd)
    else:
        project_path = proj_root
    assert_project_scope(project_path, proj_root, prj["project_id"])
    role = normalize_role(controller)
    ex_role = normalize_role(agent)
    ex_inst = (executor_instance or
               f"{ex_role}@{socket.gethostname()}@{os.getpid()}-{uuid.uuid4().hex[:6]}")
    # 实例级防循环（本轮要求：不仅按产品名称判断）
    if controller:
        if controller_instance and ex_inst == controller_instance:
            raise ValueError("防循环: 执行器实例与主控实例相同（同一实例自派）")
        if not controller_instance and role == ex_role:
            raise ValueError("防循环: 同角色且缺少主控实例 ID，无法按实例判定，保守拒绝")
    same_role_cross_instance = bool(controller and controller_instance and role == ex_role)

    prompt = clean_str(prompt)
    subject = clean_str(subject)
    resource_lock = clean_str(resource_lock)[:120]
    task_id = clean_str(task_id) if task_id else ("T" + uuid.uuid4().hex[:10])
    if task_path(task_id).exists():
        raise ValueError(f"task_id 已存在: {task_id}")

    # 【先校验项目绑定与 cwd 参数，后落盘】避免被拒时残留无主 prompt 文件。
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    timeout = int(timeout_seconds or cfg.get("default_timeout_seconds") or DEFAULT_TIMEOUT)
    task = {
        "task_id": task_id,
        "subject": subject or prompt[:60],
        "goal": prompt,
        "project_id": prj["project_id"],
        "project_root": str(proj_root),
        "project_rules": prj.get("rules_entry", ""),
        "project_handoff": prj.get("handoff", ""),
        "project_outputs": prj.get("outputs", ""),
        "project_path": str(project_path),
        "resource_lock": resource_lock,
        "agent": agent,
        "executor_instance": ex_inst,
        "same_role_cross_instance": same_role_cross_instance,
        "controller": role,
        "controller_raw": controller or "",
        "controller_instance": controller_instance or "",
        "controller_identity": identity_of(role, controller_instance or ""),
        "completion_notification": notification,
        "desktop_visible": False,
        "request_mode": "structured" if _structured_from_text(agent, prompt) else "text",
        "structured_request": _structured_from_text(agent, prompt),
        "rework_note": "",
        "status": "ready",
        "attempt": 1,
        "revision": 0,
        "timeout_seconds": timeout,
        "model": clean_str(model),
        "history": [],
        "created_at": now(),
        "started_at": None,
        "finished_at": None,
        "pid": None,
        "executor_pid": None,
        "executor_start": None,
        "worker_pid": None,
        "worker_start": None,
        "exit_code": None,
        "timed_out": None,
        "failure_reason": None,
        "failure_category": None,
        "upstream_retry_count": 0,
        "result_file": str(result_path(task_id)),
        "result_attempt": None,
        "result_kind": None,
        "archived_results": [],
        "takeover_count": 0,
        "takeover_history": [],
        "recover_count": 0,
        "recovery_pending": False,
        "recovery_token": None,
        "recovery_claimed_by": None,
        "attempt_files": None,
        "stdout_log": str(LOG_DIR / f"{task_id}.a1.stdout.log"),
        "stderr_log": str(LOG_DIR / f"{task_id}.a1.stderr.log"),
        "reviewer": None,
        "review_note": "",
        "cancel_requested": False,
        "cancelled_confirmed": None,
        "cancel_targets": [],
        "unconfirmed_pids": [],
    }
    # The conflict check and publication of ready are one serialized operation.
    # Recheck the ID here too, so concurrent same-ID callers cannot overwrite it.
    with resource_guard():
        if task_path(task_id).exists():
            raise ValueError(f"task_id 已存在: {task_id}")
        conflict = resource_conflict(prj["project_id"], resource_lock, task_id)
        if conflict:
            raise ValueError(f"资源锁冲突: 项目={prj['project_id']} 资源={resource_lock} 已被活动任务 {conflict} 持有")
        (TASK_DIR / f"{task_id}.prompt.txt").write_text(prompt, encoding="utf-8")
        save_task(task)
    _sync_handoff()
    _spawn_worker(task_id, 1)
    return load_task(task_id)


def api_status(task_id: str) -> dict:
    return load_task(task_id)


def api_result(task_id: str, path_only: bool = False) -> str:
    t = load_task(task_id)
    rf = result_path(task_id)
    if path_only:
        return str(rf)
    s = t["status"]
    if s in UNFINISHED_STATES:
        raise ValueError(f"任务尚未结束（status={s}），不能取成果")
    if s in ("failed", "cancelled"):
        raise ValueError(f"任务未成功（status={s}，原因={t.get('failure_reason') or s}），无成功成果；"
                         f"诊断产物见本轮 .a{t['attempt']}.result.txt")
    if t.get("result_kind") != "success" or t.get("result_attempt") != t["attempt"]:
        raise ValueError(f"当前 attempt={t['attempt']} 无成功成果（拒绝返回上一轮旧结果）")
    if not rf.exists() or rf.stat().st_size == 0:
        raise ValueError("成果文件缺失或为空")
    return rf.read_text(encoding="utf-8", errors="replace")


def api_list(all_tasks: bool = False) -> list[dict]:
    items = []
    for p in sorted(TASK_DIR.glob("*.json")):
        try:
            t = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        # Native per-attempt state JSON shares this directory but is not a task.
        if not isinstance(t, dict) or not t.get("task_id") or "status" not in t or p != task_path(t["task_id"]):
            continue
        if all_tasks or t["status"] not in TERMINAL_STATES:
            items.append(t)
    return items


def api_rework(task_id: str, note: str = "", agent: str | None = None,
               goal: str | None = None, controller: str = "",
               controller_instance: str = "", expected_attempt: int | None = None,
               _retry_max: int | None = None) -> dict:
    cfg = load_cfg()
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    note = clean_str(note)
    goal = clean_str(goal) if goal else None

    def mutate(x: dict):
        _assert_owner(x, controller, controller_instance, "rework")
        if x["status"] in ("running", "ready", "cancelling", "cancel_failed"):
            raise ValueError(f"任务仍在活动状态({x['status']})，请先 cancel 或等待完成再 rework")
        if expected_attempt is not None and x["attempt"] != expected_attempt:
            raise ValueError(f"并发返工冲突: 期望 attempt={expected_attempt}，实际={x['attempt']}")
        if x.get("resource_lock"):
            conflict = resource_conflict(x.get("project_id", ""), x["resource_lock"], task_id)
            if conflict:
                raise ValueError(f"资源锁冲突: 返工仍持有 {x['resource_lock']}，已有活动任务 {conflict}")
        if cfg["agents"].get(x["agent"], {}).get("remote_runtime") == "workbuddy":
            if not _stop_wb_runtime(x).get("confirmed"):
                raise ValueError("WorkBuddy 原生运行时未确认结束，拒绝重复派工")
        new_agent = agent or x["agent"]
        if new_agent not in cfg["agents"] or not cfg["agents"][new_agent].get("enabled"):
            raise ValueError(f"返工执行器不可用: {new_agent}")
        retry_used = int(x.get("upstream_retry_count") or 0)
        retry_category = None
        if _retry_max is not None:
            if x["status"] != "failed":
                raise ValueError(f"只有 failed 任务可用有界重试，当前={x['status']}")
            retry_category = _retry_category(x)
            if retry_category == "auth":
                raise ValueError("失败分类=auth：请先重新授权执行端，再由主控显式 rework；不做自动重试")
            if retry_category not in ("upstream", "timeout"):
                raise ValueError(f"失败分类={retry_category}：有界重试只适用于 upstream/timeout，请用 rework 走人工判断")
            if retry_used >= _retry_max:
                raise ValueError(f"上游失败有界重试已达上限({retry_used}/{_retry_max})，停止自动重试并交人工处理")
        if controller and normalize_role(new_agent) == normalize_role(controller):
            # 实例级防循环：同产品的不同实例（主控会话 vs 无界面执行端）允许委派，
            # 但必须记录双方实例 ID；缺少实例 ID 时保守拒绝。
            ci = x.get("controller_instance") or controller_instance or ""
            ex_inst = (f"{normalize_role(new_agent)}@{socket.gethostname()}"
                       f"@{os.getpid()}-{uuid.uuid4().hex[:6]}")
            if not ci:
                raise ValueError("防循环: 同角色且缺少主控实例 ID，保守拒绝")
            if ex_inst == ci:
                raise ValueError("防循环: 执行器实例与主控实例相同（同一实例自派）")
            x["executor_instance"] = ex_inst
            x["same_role_cross_instance"] = True
            x.setdefault("history", []).append({
                "attempt": x["attempt"], "agent": new_agent, "action": "cross_instance_dispatch",
                "at": now(), "controller_instance": ci, "executor_instance": ex_inst,
            })

        # 成果归档（与状态转移同一把锁）
        rf = result_path(task_id)
        if rf.exists() and rf.stat().st_size > 0 and x.get("result_kind") == "success":
            archive = TASK_DIR / f"{task_id}.result.attempt{x['attempt']}.txt"
            if not archive.exists():
                shutil.copy2(rf, archive)
            x.setdefault("archived_results", []).append({
                "attempt": x["attempt"], "path": str(archive), "at": now(),
                "kind": "success",
            })

        x.setdefault("history", []).append({
            "attempt": x["attempt"], "agent": x["agent"], "action": "rework_start",
            "at": now(), "note": note or x.get("review_note", ""),
        })
        if goal:
            x["goal"] = goal
            x["structured_request"] = _structured_from_text(new_agent, goal)
        else:
            # 换到 wb 时，把原目标转成结构化请求，保证工具名/参数不丢
            x["structured_request"] = (_structured_from_text(new_agent, x["goal"])
                                       if new_agent != "wb_agent" and normalize_role(new_agent) == "workbuddy"
                                       else None)
        x["request_mode"] = "structured" if x["structured_request"] else "text"
        x["attempt"] = x.get("attempt", 1) + 1
        x["revision"] = x.get("revision", 0) + 1
        x["agent"] = new_agent
        x["review_note"] = note or x.get("review_note", "")
        x["rework_note"] = note or ""
        x.pop("remote_stop", None)
        for field in ("execution_attempt", "execution_owner_pid", "execution_owner_start", "execution_token"):
            x.pop(field, None)
        if retry_category is not None:
            x["upstream_retry_count"] = retry_used + 1
            x["last_retry_category"] = retry_category
            x["history"][-1].update(retry_number=retry_used + 1, retry_category=retry_category)
        x["status"] = "ready"
        x["exit_code"] = None
        x["timed_out"] = None
        x["failure_reason"] = None
        x["failure_category"] = None
        x["executor_pid"] = None
        x["executor_start"] = None
        x["cancel_requested"] = False
        x["cancelled_confirmed"] = None
        x["unconfirmed_pids"] = []
        x["finished_at"] = None
        x["result_attempt"] = None
        x["result_kind"] = None
        if controller:
            x["controller"] = normalize_role(controller)
        if controller_instance:
            x["controller_instance"] = controller_instance
        x["controller_identity"] = identity_of(x["controller"], x["controller_instance"])

    # Always acquire resource_guard before a task lock; submit/rework/recover
    # share this order and retain the guard until the new active state is saved.
    with resource_guard():
        t = locked_update(task_id, mutate)
    _sync_handoff()
    try:
        _spawn_worker(task_id, t["attempt"])
    except WorkerSpawnNotStarted:
        def spawn_failed(x):
            if x.get("attempt") == t["attempt"] and x.get("status") == "ready" and not x.get("execution_owner_pid"):
                x.update(status="failed", finished_at=now(), failure_reason="worker_spawn_failed", failure_category="local")
                if _retry_max is not None:
                    x["upstream_retry_count"] = int(t.get("upstream_retry_count") or 0) - 1
                x.setdefault("history", []).append({"action":"worker_spawn_failed", "attempt":t["attempt"], "at":now()})
        with resource_guard():
            locked_update(task_id, spawn_failed)
        raise
    return load_task(task_id)


def _retry_category(task: dict) -> str:
    if task.get("failure_category"):
        return task["failure_category"]
    files = task.get("attempt_files") or {}
    tails = {}
    for key in ("stderr", "stdout", "result"):
        fp = files.get(key)
        if fp and Path(fp).exists():
            with open(fp, "rb") as f:
                f.seek(max(0, f.seek(0, 2) - 4000))
                tails[key] = f.read().decode("utf-8", errors="replace")
    return classify_failure(task, tails.get("stderr", ""), tails.get("stdout", "") + "\n" + tails.get("result", ""))


def api_retry_upstream(task_id: str, controller: str = "", controller_instance: str = "",
                       note: str = "", max_retries: int = 2) -> dict:
    """Validation, quota and ready transition commit together; this already starts one worker."""
    if max_retries < 0:
        raise ValueError("max_retries 不得小于0")
    t = load_task(task_id)
    _assert_owner(t, controller, controller_instance, "retry_upstream")
    return api_rework(task_id, note=note or "有界重试（次数与分类见本轮 history）",
                      controller=controller, controller_instance=controller_instance,
                      expected_attempt=t["attempt"], _retry_max=max_retries)


def api_dashboard(output: str = "") -> dict:
    """从任务 JSON 生成单文件只读状态看板 HTML；无服务、无守护、不调用模型。"""
    out = Path(output) if output else (ROOT / "status-dashboard.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    tasks = api_list(all_tasks=True)
    rows = []
    for t in tasks:
        rows.append([html.escape(str(t.get(k) or ""), quote=True) for k in (
            "task_id", "status", "agent", "project_id", "resource_lock",
            "failure_category", "attempt", "created_at", "finished_at")])
    payload = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    doc = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>agentflow 状态看板</title><style>
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:24px;background:#f7f8fa;color:#1f2329}
h1{font-size:20px;margin:0 0 4px}p.note{color:#646a73;font-size:13px;margin:0 0 16px}
input{padding:7px 10px;border:1px solid #d0d3d8;border-radius:6px;width:260px;margin-bottom:14px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:13px}
th,td{border-bottom:1px solid #eceef1;padding:8px 10px;text-align:left;white-space:nowrap}
th{background:#f2f3f5;color:#4e5969}tr.failed td{color:#d93026}tr.accepted td{color:#0a7f43}
</style></head><body><h1>agentflow 状态看板（只读快照）</h1>
<p class="note">数据来自任务 JSON 快照，不连接任何服务；刷新需重新运行 dashboard 命令。</p>
<input id="q" placeholder="筛选 task_id / 项目 / 状态 / agent"><div id="c"></div>
<script>const rows=__ROWS__;const c=document.getElementById('c');
function render(f){const q=f.toLowerCase();c.innerHTML='<table><thead><tr><th>任务</th><th>状态</th><th>执行端</th><th>项目</th><th>资源锁</th><th>失败分类</th><th>attempt</th><th>创建</th><th>结束</th></tr></thead><tbody>'+rows.filter(r=>r.some(x=>x.toLowerCase().includes(q))).map(r=>'<tr class="'+r[1]+'">'+r.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</tbody></table>'}
document.getElementById('q').addEventListener('input',e=>render(e.target.value));render('');</script></body></html>""".replace("__ROWS__", payload)
    out.write_text(doc, encoding="utf-8")
    return {"output": str(out), "tasks": len(rows), "generated_at": now()}


def api_cancel(task_id: str, controller: str = "", controller_instance: str = "",
               wait_seconds: float = 15.0) -> dict:
    t = load_task(task_id)
    _assert_owner(t, controller, controller_instance, "cancel")
    cleanup_remote = (t["status"] in {"failed", "review"} and
                      load_cfg()["agents"].get(t["agent"], {}).get("remote_runtime") == "workbuddy"
                      and t.get("remote_stop", {}).get("confirmed") is not True)
    if t["status"] in (TERMINAL_STATES | SUCCESS_STATES) and not cleanup_remote:
        return t

    def mark(x: dict):
        if x["status"] in (TERMINAL_STATES | SUCCESS_STATES) and not cleanup_remote:
            return
        x["cancel_requested"] = True
        x["status"] = "cancelling"
        x["cancel_requested_at"] = now()
        x["revision"] = x.get("revision", 0) + 1

    t = locked_update(task_id, mark)
    if t["status"] in (TERMINAL_STATES | SUCCESS_STATES):
        return t

    # 立即取消竞态：worker 可能刚 spawn、还没写 executor_pid；
    # 短暂等待其登记，避免漏杀执行器进程。
    deadline_pid = time.time() + 2.0
    while time.time() < deadline_pid:
        cur = load_task(task_id)
        if cur.get("executor_pid") or cur.get("status") in TERMINAL_STATES:
            t = cur
            break
        time.sleep(0.1)
    else:
        t = load_task(task_id)

    # 收集本任务进程身份（含创建时间），用于防 PID 复用
    pids = [p for p in dict.fromkeys(
        [t.get("executor_pid"), t.get("worker_pid"), t.get("pid")]) if p]
    targets = []
    for pid in pids:
        start = t.get("executor_start") if pid == t.get("executor_pid") else (
            t.get("worker_start") if pid == t.get("worker_pid") else None)
        targets.append({"pid": pid, "start": start or pid_identity(pid)})
    sent = {}
    for item in targets:
        sent[str(item["pid"])] = kill_tree(item["pid"])

    remote_stop = _stop_wb_runtime(t)

    deadline = time.time() + wait_seconds
    stopped: dict[int, bool] = {}
    reused: list[int] = []
    while time.time() < deadline:
        for item in targets:
            pid = item["pid"]
            if stopped.get(pid):
                continue
            cur = pid_identity(pid)
            if cur is None:
                stopped[pid] = True           # 进程确实消失
            elif cur == 0 or not item["start"]:
                # 创建时间未知：保守视为仍存活，绝不据此宣称已停止
                pass
            elif cur != item["start"]:
                stopped[pid] = True           # PID 被复用，原进程已停止
                reused.append(pid)
        if len(stopped) == len(targets):
            break
        time.sleep(0.4)
    confirmed = len(stopped) == len(targets) and remote_stop.get("confirmed") is True
    unconfirmed = [i["pid"] for i in targets if not stopped.get(i["pid"])]

    def fin(x: dict):
        # worker 可能抢先写了终态；已终态则不再覆盖
        if x["status"] in TERMINAL_STATES and not cleanup_remote:
            return
        x["cancelled_confirmed"] = confirmed
        x["cancel_targets"] = targets
        x["remote_stop"] = remote_stop
        x["unconfirmed_pids"] = unconfirmed
        x["pid_reused"] = reused
        x["revision"] = x.get("revision", 0) + 1
        if confirmed:
            x["status"] = "cancelled"
            x["cancelled_at"] = now()
            x["finished_at"] = now()
        else:
            # 未确认停止：绝不宣称 cancelled
            x["status"] = "cancel_failed"
            x["failure_reason"] = "cancel_unconfirmed"
        x.setdefault("history", []).append({
            "attempt": x["attempt"], "agent": x["agent"], "action": "cancel", "at": now(),
            "kill_sent": sent, "confirmed_stopped": confirmed,
            "unconfirmed_pids": unconfirmed, "pid_reused": reused,
        })
    t = locked_update(task_id, fin)
    _sync_handoff()
    _spawn_notification(task_id, t["attempt"])
    return t


def api_review(task_id: str, decision: str, note: str = "", reviewer: str = "",
               controller: str = "", controller_instance: str = "") -> dict:
    if decision not in {"accepted", "changes_requested"}:
        raise ValueError("decision 必须是 accepted 或 changes_requested")

    def mutate(x: dict):
        _assert_owner(x, controller, controller_instance, "review")
        if x["status"] not in SUCCESS_STATES:
            raise ValueError(f"只有成功状态可标记结论，当前={x['status']}")
        x["status"] = decision
        x["reviewer"] = reviewer or "user"
        if note:
            x["review_note"] = note
        x["finished_at"] = x["finished_at"] or now()
        x["revision"] = x.get("revision", 0) + 1
    t = locked_update(task_id, mutate)
    _sync_handoff()
    return t


def api_recover(task_id: str, controller: str = "", controller_instance: str = "") -> dict:
    """重启后恢复中断任务：仅当 worker/executor 确已不存在时，重新派发当前 attempt。
    不增加 attempt、不重复执行已完成成果；所有权校验保留。

    3.1.1 加固：
      * pid_identity()==0 表示「进程仍存在但创建时间未知」，无法证明原进程已停止，
        一律拒绝恢复（此前会被 `start and cur != start` 误判为 PID 复用而放行）。
      * 原子恢复占位：mutate 在任务锁内写入 recovery_pending/recovery_token；
        _spawn_worker 登记新 worker_pid 时在同一把锁内清除占位。占位未清的窗口内
        status=ready 且 pid 全空，若无占位检查会被二次放行 → 起两个 worker。
    """
    def mutate(x: dict):
        _assert_owner(x, controller, controller_instance, "recover")
        if load_cfg()["agents"].get(x["agent"], {}).get("remote_runtime") == "workbuddy":
            raise ValueError("WorkBuddy 任务中断后不能自动重放；先核实实际成果并确认取消，再显式返工")
        if x["status"] in TERMINAL_STATES or x["status"] in SUCCESS_STATES:
            raise ValueError(f"任务已结束({x['status']})，无需恢复；返工请用 rework")
        conflict = resource_conflict(x.get("project_id", ""), x.get("resource_lock", ""), task_id)
        if conflict:
            raise ValueError(f"资源锁冲突: 恢复资源已被活动任务 {conflict} 持有")
        # 原子恢复占位：上一次恢复已放行，但新 worker 尚未在同一把锁内登记并清占位。
        if x.get("recovery_pending"):
            raise ValueError(
                f"恢复占位未清除(token={x.get('recovery_token')}, "
                f"pending_at={x.get('recovery_pending_at')})：新 worker 尚未登记，拒绝重复恢复")
        for key in ("worker_pid", "executor_pid"):
            pid = x.get(key)
            if not pid:
                continue
            start = x.get("worker_start" if key == "worker_pid" else "executor_start")
            cur = pid_identity(pid)
            if cur is None:
                continue
            if cur == 0:
                # 进程仍存在但身份(创建时间)未知：无法证明原进程已停止，保守拒绝。
                raise ValueError(
                    f"进程身份未知(pid={pid}, {key}, pid_identity=0)："
                    f"无法证明原进程已停止，拒绝恢复")
            if start and cur != start:
                continue   # PID 已被复用，原进程确已停止
            raise ValueError(f"任务进程仍存活(pid={pid}, {key})，拒绝重复恢复")
        token = uuid.uuid4().hex[:12]
        x["status"] = "ready"
        x["recover_count"] = x.get("recover_count", 0) + 1
        x["recovered_at"] = now()
        x["recovered_attempt"] = x["attempt"]
        x["recovery_pending"] = True
        x["recovery_token"] = token
        x["recovery_pending_at"] = now()
        x["recovery_claimed_by"] = None
        x["exit_code"] = None
        x["timed_out"] = None
        x["finished_at"] = None
        x["executor_pid"] = None
        x["executor_start"] = None
        x["worker_pid"] = None
        x["worker_start"] = None
        for field in ("execution_attempt", "execution_owner_pid", "execution_owner_start", "execution_token"):
            x.pop(field, None)
        x["cancel_requested"] = False
        x["cancelled_confirmed"] = None
        x["result_attempt"] = None
        x["result_kind"] = None
        x["revision"] = x.get("revision", 0) + 1
        x.setdefault("history", []).append({
            "attempt": x["attempt"], "agent": x["agent"], "action": "recover",
            "at": now(), "recover_count": x["recover_count"], "recovery_token": token,
        })
    with resource_guard():
        t = locked_update(task_id, mutate)
    _sync_handoff()
    try:
        _spawn_worker(task_id, t["attempt"])
    except Exception:
        # spawn 失败时回滚占位，避免任务永久卡在「恢复中」而再也不能 recover。
        def rollback(x: dict):
            if x.get("recovery_token") == t.get("recovery_token"):
                x["recovery_pending"] = False
                x["recovery_claimed_by"] = None
                x.setdefault("history", []).append({
                    "attempt": x["attempt"], "action": "recover_spawn_failed_placeholder_cleared",
                    "at": now(), "recovery_token": x.get("recovery_token"),
                })
        locked_update(task_id, rollback)
        raise
    return load_task(task_id)


def api_takeover(task_id: str, old_instance: str, reason: str = "",
                 controller: str = "", controller_instance: str = "") -> dict:
    """显式接管：主控实例变更（重启/换会话）后移交所有权。
    需精确给出 old_instance 与 reason；接管后旧实例的修改操作一律被所有权校验拒绝。
    接管只转移主控所有权，不修改任务所属项目（project_id/project_root 保持不变）。"""
    old_instance = clean_str(old_instance or "")
    reason = clean_str(reason or "")
    if not old_instance:
        raise ValueError("必须提供 old_instance（任务当前 controller_instance）")
    if not reason:
        raise ValueError("必须提供 reason（显式接管原因）")

    def mutate(x: dict):
        cur = x.get("controller_instance") or ""
        if cur != old_instance:
            raise ValueError(f"old_instance 不匹配: 任务={cur}，提供={old_instance}")
        if controller_instance and controller_instance == old_instance:
            raise ValueError("新主控实例与旧实例相同，无需接管")
        if x["status"] in ("running", "ready", "cancelling") and (
                x.get("worker_pid") and pid_alive(x["worker_pid"])):
            raise ValueError("任务仍在活动执行中，先 cancel 或 recover，不抢占运行中的任务")
        prev_role, prev_inst = x.get("controller"), cur
        x["controller"] = normalize_role(controller) if controller else prev_role
        x["controller_raw"] = controller or x.get("controller_raw", "")
        x["controller_instance"] = controller_instance or ""
        x["controller_identity"] = identity_of(x["controller"], x["controller_instance"])
        x["takeover_count"] = x.get("takeover_count", 0) + 1
        x["taken_over_at"] = now()
        x.setdefault("takeover_history", []).append({
            "at": now(), "from_role": prev_role, "from_instance": prev_inst,
            "to_role": x["controller"], "to_instance": x["controller_instance"],
            "reason": reason, "status_at_takeover": x["status"],
        })
        x.setdefault("history", []).append({
            "attempt": x["attempt"], "agent": x["agent"], "action": "takeover",
            "at": now(), "reason": reason,
            "from": f"{prev_role}@{prev_inst}", "to": x["controller_identity"],
            "project_binding": {"project_id": x.get("project_id"),
                                "project_root": x.get("project_root"),
                                "note": "接管不改项目绑定"},
        })
        x["revision"] = x.get("revision", 0) + 1
    t = locked_update(task_id, mutate)
    _sync_handoff()
    return t


def _tcp_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _fingerprint() -> str:
    h = hashlib.sha256()
    for p in (Path(__file__).resolve(), CFG_PATH):
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _gateway_health() -> dict:
    """真实探测 WorkBuddy 连接器网关（只读 tools/list），不做任何写调用。"""
    try:
        sys.path.insert(0, str(ROOT))
        import wb_connector_bridge as wb
        url, headers = wb.discover_gateway(refresh=True)
        tools = wb.list_tools(url, headers)
        return {"ok": True, "url": url, "tool_count": len(tools)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def api_probe(nonce: str = "", check_gateway: bool = True) -> dict:
    cfg = load_cfg()
    proxy_url = cfg.get("environment", {}).get("HTTPS_PROXY", "")
    m = re.search(r":(\d+)\s*$", proxy_url)
    proxy_port = int(m.group(1)) if m else None
    proxy_up = _tcp_open("127.0.0.1", proxy_port) if proxy_port else False

    agents_status = {}
    for name, a in cfg["agents"].items():
        exe = Path(a["command"][0])
        entry = {"enabled": bool(a.get("enabled")), "binary_exists": exe.exists()}
        ch = a.get("extra_env", {}).get("CODEX_HOME")
        if ch:
            entry["auth"] = (Path(ch) / "auth.json").exists()
        elif name == "agy":
            entry["auth"] = Path(os.path.expandvars(r"%USERPROFILE%\.gemini\antigravity-cli")).exists()
        elif name == "wb":
            snap = ROOT / "workbuddy-gateway.json"
            entry["gateway_config"] = bool(os.environ.get("CODEBUDDY_MCP_CONFIG")) or snap.exists()
            entry["auth"] = entry["gateway_config"]
        else:
            entry["auth"] = None
        entry["ready"] = entry["enabled"] and entry["binary_exists"] and (entry["auth"] is not False)
        agents_status[name] = entry

    all_tasks = api_list(all_tasks=True)
    by_status: dict[str, int] = {}
    for t in all_tasks:
        s = t.get("status", "?")
        by_status[s] = by_status.get(s, 0) + 1

    gateway = _gateway_health() if check_gateway else {"ok": None, "skipped": True}
    return {
        "protocol": "agentflow.probe/1",
        "workbench": "multi-agent-dispatch / agentflow",
        "engine_version": ENGINE_VERSION,
        "workspace": str(ROOT),
        "fingerprint": _fingerprint(),
        "nonce_echo": nonce,
        "checked_at": now(),
        "healthy": bool(proxy_up and any(v["ready"] for v in agents_status.values())),
        "transport": {"proxy": proxy_url, "proxy_port": proxy_port, "proxy_listening": proxy_up},
        "agents": agents_status,
        "workbuddy_gateway": gateway,
        "queue": {"total": len(all_tasks), "by_status": by_status},
        "shared": {
            "root": str(shared_root()) if shared_root() else None,
            "rules": str(shared_root() / "AGENTS.md") if shared_root() else None,
            "handoff": str(shared_root() / "HANDOFF.md") if shared_root() else None,
            "outputs": str(shared_root() / "outputs") if shared_root() else None,
            # 只做「cwd 参数 / project_path 字段」校验，不是文件访问权限隔离。
            "cwd_param_checked": bool(shared_root()),
            "file_access_isolation": "not_provided",
            "scope_note": ("派工器仅校验 cwd 参数与 project_path 字段是否落在所属项目范围内；"
                           "不提供 OS/沙箱级文件访问隔离，执行器能否读写范围外路径不受派工器控制。"
                           "shared 试点已降级为普通项目，不再是默认派工落点。"),
        },
        "projects": {
            "mapping_file": str(PROJECTS_PATH),
            "cwd_param_checked_only": True,
            "file_access_isolation": "not_provided",
            "registered": [
                {"project_id": p.get("project_id"),
                 "project_root": p.get("project_root"),
                 "rules_entry": p.get("rules_entry", ""),
                 "outputs": p.get("outputs", "")}
                for p in load_projects().get("projects", [])
            ],
        },
        "fixed_issues": [
            "nonzero_exit_not_review", "per_attempt_isolated_results",
            "cancel_requires_confirmed_stop_with_pid_identity",
            "role_alias_normalization_and_instance_ownership",
            "structured_rework_preserves_tool_call",
            "readonly_whitelist_in_bridge",
            "atomic_rework_and_result_state_check",
            "cwd_param_and_project_path_validation_not_file_isolation",
            "handoff_synced_by_dispatcher",
            "recover_interrupted_task_after_restart",
            "explicit_takeover_with_old_instance_and_reason",
            "recover_rejects_pid_identity_zero",
            "atomic_recover_placeholder_prevents_duplicate_worker",
            "project_mapping_first_access_then_idempotent_reuse",
            "task_project_binding_no_silent_fallback",
            "project_alias_realpath_casefold_trailing_sep",
            "takeover_preserves_project_binding",
            "handoff_syncs_shared_project_tasks_only",
            "resource_lock_same_project_same_key_one_active_task",
            "failure_category_from_reason_and_attempt_logs",
            "bounded_retry_upstream_timeout_only_auth_requires_reauth",
            "readonly_single_file_status_dashboard",
        ],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _render(t: dict) -> str:
    lines = [
        f"任务: {t['task_id']}  [{t['status']}]",
        f"主题: {t['subject']}",
        f"执行器: {t['agent']}  主控: {t.get('controller')}  实例: {t.get('controller_instance') or '-'}  尝试: {t['attempt']}",
        f"PID: worker={t.get('worker_pid')} executor={t.get('executor_pid')}  退出码={t.get('exit_code')}  超时={t.get('timed_out')}",
        f"请求模式: {t.get('request_mode')}  成果轮次: {t.get('result_attempt')} / {t.get('result_kind')}",
        f"项目: project_id={t.get('project_id') or '-'}  root={t.get('project_root') or '-'}",
        f"工作目录: {t['project_path']}",
        f"创建: {t['created_at']}  开始: {t.get('started_at')}  结束: {t.get('finished_at')}",
    ]
    if t.get("failure_reason"):
        lines.append(f"失败原因: {t['failure_reason']}")
    if t.get("review_note"):
        lines.append(f"复核意见: {t['review_note']}")
    if t.get("archived_results"):
        lines.append(f"已归档成果: {len(t['archived_results'])} 份")
    if t.get("cancel_targets"):
        lines.append(f"取消确认: {t.get('cancelled_confirmed')}  未确认PID: {t.get('unconfirmed_pids')}")
    if t.get("takeover_count"):
        last = (t.get("takeover_history") or [{}])[-1]
        lines.append(f"显式接管: {t['takeover_count']} 次  最近原因: {last.get('reason', '')}")
    if t.get("recover_count"):
        lines.append(f"重启恢复: {t['recover_count']} 次  恢复轮次: {t.get('recovered_attempt')}")
    if t.get("takeover_history"):
        lines.append(f"当前所有者: {identity_of(t.get('controller'), t.get('controller_instance') or '')}")
    rf = result_path(t["task_id"])
    if rf.exists() and rf.stat().st_size:
        txt = rf.read_text(encoding="utf-8", errors="replace").strip()
        lines.append("成果预览: " + (txt[:300] + "…" if len(txt) > 300 else txt))
    return "\n".join(lines)


def cmd_agents(args):
    for a in api_agents():
        print(f"{a['name']:<8} {'启用' if a['enabled'] else '禁用':<4} {a['label']} — {a['capability']}")


def cmd_doctor(args):
    cfg = load_cfg()
    print("[agentflow] 环境自检 v" + ENGINE_VERSION)
    for k, v in cfg.get("environment", {}).items():
        print(f"  {k} = {v}")
    for a in api_agents():
        ac = cfg["agents"][a["name"]]
        print(f"  [{a['name']}] {a['label']}: {'OK' if Path(ac['command'][0]).exists() else '缺失'} -> {ac['command'][0]}")
    print(f"  任务目录: {TASK_DIR}")
    print(f"  日志目录: {LOG_DIR}")


def cmd_probe(args):
    print(json.dumps(api_probe(args.nonce, not args.no_gateway), ensure_ascii=False, indent=2))


def cmd_submit(args):
    t = api_submit(args.agent, args.prompt, args.subject, args.cwd,
                   args.project, args.controller, args.instance, args.id,
                   args.timeout, args.executor_instance,
                   notification_thread_id=args.notify_thread,
                   notification_turn_id=args.notify_turn,
                   require_visible_session=args.require_visible_session,
                   resource_lock=args.resource_lock, model=args.model)
    print(t["task_id"])


def cmd_list(args):
    items = api_list(args.all)
    if not items:
        print("(无任务)")
        return
    print(f"{'task_id':<14} {'状态':<14} {'执行器':<8} {'主控':<12} {'尝试':<4} {'退出码':<6} 主题")
    for t in items:
        print(f"{t['task_id']:<14} {t['status']:<14} {t['agent']:<8} {t.get('controller',''):<12} "
              f"{t['attempt']:<4} {str(t.get('exit_code')):<6} {t['subject'][:34]}")


def cmd_status(args):
    print(_render(api_status(args.task_id)))


def cmd_result(args):
    print(api_result(args.task_id, args.path))


def cmd_cancel(args):
    t = api_cancel(args.task_id, args.controller, args.instance)
    print(f"[agentflow] {t['task_id']} -> {t['status']}; confirmed={t.get('cancelled_confirmed')}")


def cmd_rework(args):
    t = api_rework(args.task_id, args.note, args.agent, args.goal,
                   args.controller, args.instance)
    print(f"[agentflow] 返工启动: {t['task_id']} attempt={t['attempt']} agent={t['agent']}")


def cmd_retry_upstream(args):
    t = api_retry_upstream(args.task_id, args.controller, args.instance,
                           args.note, args.max_retries)
    print(f"[agentflow] 有界重试启动: {t['task_id']} attempt={t['attempt']} "
          f"分类={t.get('last_retry_category')} 已用={t.get('upstream_retry_count')}（worker已启动，勿再次执行_execute）")


def cmd_dashboard(args):
    d = api_dashboard(args.output)
    print(f"[agentflow] 只读看板: {d['output']}（任务 {d['tasks']} 个，快照 {d['generated_at']}）")


def cmd_review(args):
    t = api_review(args.task_id, args.decision, args.note, args.reviewer,
                   args.controller, args.instance)
    print(f"[agentflow] {t['task_id']} -> {t['status']}")


def cmd_recover(args):
    t = api_recover(args.task_id, args.controller, args.instance)
    print(f"[agentflow] 恢复中断任务: {t['task_id']} attempt={t['attempt']} "
          f"recover_count={t.get('recover_count')}")


def cmd_takeover(args):
    t = api_takeover(args.task_id, args.old_instance, args.reason,
                     args.controller, args.instance)
    print(f"[agentflow] 显式接管: {t['task_id']} -> {t['controller_identity']} "
          f"(项目绑定不变: {t.get('project_id')} @ {t.get('project_root')})")


def cmd_register_project(args):
    e = api_register_project(args.id, args.root, args.rules, args.handoff,
                             args.outputs, args.by, args.notes)
    tag = "幂等复用" if e.get("reused") else "已登记"
    print(f"[agentflow] 项目映射{tag}: {e['project_id']} -> {e['project_root']}")


def cmd_projects(args):
    d = api_list_projects()
    print(f"映射文件: {d['mapping_file']}")
    if not d["projects"]:
        print("（无已登记项目；首次接入请用 register-project 核对正式目录后登记）")
    for p in d["projects"]:
        print(f"  {p['project_id']:<20} {p['project_root']}"
              + (f"  规则: {p['rules_entry']}" if p.get("rules_entry") else ""))


def main():
    ap = argparse.ArgumentParser(prog="agentflow", description="Windows 多 Agent 派工器 v3")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("submit", help="提交后台任务（必须确定所属项目）")
    p.add_argument("--agent", default="codex")
    p.add_argument("--prompt", required=True)
    p.add_argument("--subject")
    p.add_argument("--cwd", help="子进程工作目录（须在所属项目根内；仅参数校验，非文件访问隔离）")
    p.add_argument("--project", default="",
                   help="所属项目 project_id 或项目目录（未指定且无法从 cwd 确定时停止派工，不回退 shared）")
    p.add_argument("--id")
    p.add_argument("--controller", default="", help="主控标识（codex/antigravity）")
    p.add_argument("--instance", default="", help="主控会话实例 ID")
    p.add_argument("--timeout", type=int, default=None)
    p.add_argument("--executor-instance", default=None, help="可选：执行实例 ID（实例级防循环）")
    p.add_argument("--notify-thread", default="", help="用户已授权的完成通知接收聊天ID")
    p.add_argument("--notify-turn", default="", help="原派工聊天真实turn ID，启用结束事件推送")
    p.add_argument("--require-visible-session", action="store_true", help="要求WorkBuddy原生窗口会话；不支持时拒绝，不降级隐藏执行")
    p.add_argument("--resource-lock", default="", help="可选资源 key：同项目同 key 只允许一个活动任务（协作锁，非 OS 隔离）")
    p.add_argument("--model", default="", help="可选：wb_agent 的 WorkBuddy 模型 ID（如 GLM-5.3）")
    p.set_defaults(fn=cmd_submit)

    p = sub.add_parser("list", help="列出任务")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("status", help="查看进度")
    p.add_argument("task_id")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("result", help="取得成果")
    p.add_argument("task_id")
    p.add_argument("--path", action="store_true")
    p.set_defaults(fn=cmd_result)

    p = sub.add_parser("cancel", help="取消任务")
    p.add_argument("task_id")
    p.add_argument("--controller", default="")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_cancel)

    p = sub.add_parser("rework", help="返工")
    p.add_argument("task_id")
    p.add_argument("--note")
    p.add_argument("--agent")
    p.add_argument("--goal")
    p.add_argument("--controller", default="")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_rework)

    p = sub.add_parser("retry-upstream", help="仅对 upstream/timeout 失败有界重试")
    p.add_argument("task_id")
    p.add_argument("--controller", default="")
    p.add_argument("--instance", default="")
    p.add_argument("--note", default="")
    p.add_argument("--max-retries", type=int, default=2)
    p.set_defaults(fn=cmd_retry_upstream)

    p = sub.add_parser("dashboard", help="从任务 JSON 生成单文件只读状态看板")
    p.add_argument("--output", default="", help="输出 HTML 路径（默认 agentflow/status-dashboard.html）")
    p.set_defaults(fn=cmd_dashboard)

    p = sub.add_parser("review", help="标记验收结论")
    p.add_argument("task_id")
    p.add_argument("--decision", required=True, choices=["accepted", "changes_requested"])
    p.add_argument("--note")
    p.add_argument("--reviewer")
    p.add_argument("--controller", default="")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("recover", help="重启后恢复中断任务")
    p.add_argument("task_id")
    p.add_argument("--controller", default="")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_recover)

    p = sub.add_parser("takeover", help="显式接管旧任务（需 old_instance 与 reason）")
    p.add_argument("task_id")
    p.add_argument("--old-instance", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--controller", default="")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_takeover)

    sub.add_parser("agents", help="列出执行器").set_defaults(fn=cmd_agents)
    sub.add_parser("doctor", help="环境自检").set_defaults(fn=cmd_doctor)

    p = sub.add_parser("register-project", help="首次接入项目：核对正式目录并登记映射")
    p.add_argument("--id", required=True, help="稳定 project_id（字母/数字/._-）")
    p.add_argument("--root", required=True, help="正式 project_root（绝对路径）")
    p.add_argument("--rules", default="", help="该项目规则入口文件路径（可选）")
    p.add_argument("--handoff", default="", help="该项目任务/交接记录位置（可选）")
    p.add_argument("--outputs", default="", help="该项目成果/交付位置（可选）")
    p.add_argument("--by", default="", help="登记者（可选）")
    p.add_argument("--notes", default="", help="备注（可选）")
    p.set_defaults(fn=cmd_register_project)

    sub.add_parser("projects", help="列出已登记项目映射").set_defaults(fn=cmd_projects)
    p = sub.add_parser("probe", help="机器可读健康探针")
    p.add_argument("--nonce", default="")
    p.add_argument("--no-gateway", action="store_true")
    p.set_defaults(fn=cmd_probe)

    pw = sub.add_parser("_execute", help=argparse.SUPPRESS)
    pw.add_argument("task_id")
    pw.add_argument("attempt", type=int)

    pn = sub.add_parser("_notify", help=argparse.SUPPRESS)
    pn.add_argument("task_id")
    pn.add_argument("attempt", type=int)

    args = ap.parse_args()
    if args.cmd == "_notify":
        completion_notify.emit(args.task_id, args.attempt, load_task, locked_update)
        return
    if args.cmd == "_execute":
        try:
            executed = _execute_attempt(args.task_id, args.attempt)
            if not executed:
                print(json.dumps({"skipped": True, "task_id": args.task_id, "attempt": args.attempt,
                                  "reason": "attempt_already_owned_or_not_ready"}))
        except Exception as exc:
            def fail_if_unfinished(task):
                if (task.get("attempt") == args.attempt and task.get("execution_owner_pid") == os.getpid()
                        and task.get("status") not in (TERMINAL_STATES | SUCCESS_STATES)):
                    task.update(status="failed", finished_at=now(),
                                failure_reason="worker_exception_" + type(exc).__name__)
            locked_update(args.task_id, fail_if_unfinished)
            completion_notify.emit(args.task_id, args.attempt, load_task, locked_update)
            raise
        return
    args.fn(args)


if __name__ == "__main__":
    main()
