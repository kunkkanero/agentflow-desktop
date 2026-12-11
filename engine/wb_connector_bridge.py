#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 执行端桥接 v3（连接器工具代理，不是 CodeBuddy CLI，也不是完整 WorkBuddy Agent）
==========================================================================================
定位声明（对应核查「WorkBuddy 通道是连接器代理」）：
  本执行端 **只** 把结构化请求转发为「WorkBuddy 桌面端已登录连接器」的一次只读工具调用。
  它不启动 WorkBuddy Agent 会话、不做自然语言多步规划、不能当主控。
  若需要完整 WorkBuddy Agent，需要另行提供实际会话派工接口与成果返回链路（当前未提供）。

只读保证（对应核查 P1「只读声明没有由桥接层强制保证」）：
  * 工具名必须在 READONLY_TOOLS 白名单内，未知工具一律拒绝；
  * 参数键必须在允许集合内，且禁止任何写操作语义的键/值；
  * 网关返回的 result.isError 视为业务失败，写诊断产物并以非零退出码结束；
  * 写能力不在此桥接内提供，需要另设明确授权接口。

结构化返工（对应核查 P1「WorkBuddy 返工丢失指定工具调用」）：
  * 请求必须是 JSON {"tool":..., "arguments":{...}}；原工具名与参数独立保存；
  * 返工意见走独立的 rework_note 字段，绝不混入 query；
  * 连接器工具不支持自然语言返工，遇到 rework_note 时**明确拒绝**并要求提交新的
    结构化请求（通过 rework_task 的 goal 参数），不会退化成搜索查询、也不会假装执行。

网关发现（对应核查「网关端口和票据没有自动发现与刷新」）：
  环境 CODEBUDDY_MCP_CONFIG → 本地快照 workbuddy-gateway.json → 本机 127.0.0.1 监听端口
  逐个做只读 tools/list 探测；成功的地址会刷新快照。WorkBuddy 重启换端口后可自动恢复。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SNAPSHOT = ROOT / "workbuddy-gateway.json"

# 经过核对的只读工具白名单（依据桌面端网关 tools/list 的 25 个工具逐个判定）
# value = 允许的参数键集合；空集合表示不接受任何参数
READONLY_TOOLS: dict[str, set[str]] = {
    "domain_search": {"query", "freshness", "allowed_domains", "blocked_domains"},
    "knowledge_search": {"query", "sources", "source_id", "limit", "top_k"},
    "conversation_search": {"query", "limit"},
    "search_plugins": {"query", "type"},
    "list_installed_plugins": {"connectorName", "type"},
    "im_list_conversations": set(),
    "im_get_messages": {"conversationId", "limit"},
    "widget_guidelines": {"modules"},
}

# 任何工具都不得出现的写操作语义
FORBIDDEN_ARG_KEYS = {
    "action", "mode", "operation", "op", "delete", "unpublish", "publish", "deploy",
    "install", "uninstall", "enable", "disable", "confirm", "set", "update", "create",
    "remove", "write", "upload", "rename", "status", "decision", "force", "overwrite",
}
FORBIDDEN_VALUE_RE = re.compile(
    r"\b(delete|unpublish|publish|deploy|install|uninstall|disable|remove|"
    r"overwrite|write|create|update|set_|force)\b", re.IGNORECASE)

DIAGNOSTIC_PREFIXES = (
    "WB_BRIDGE_ERROR", "WB_BRIDGE_RPC_ERROR", "WB_BRIDGE_REFUSED",
    "WB_BRIDGE_DENIED", "WB_BRIDGE_ISERROR",
)


def _fail(result_file: Path, prefix: str, message: str) -> None:
    result_file.write_text(f"{prefix}: {message}", encoding="utf-8")
    print(f"[wb_bridge] {prefix}: {message}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# 请求解析：严格结构化 + 只读校验
# ---------------------------------------------------------------------------
def parse_prompt(text: str) -> tuple[str, dict, str | None]:
    """返回 (tool, arguments, refusal_reason)。refusal_reason 非空表示必须拒绝。"""
    s = (text or "").strip()
    obj = None
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        obj = None

    if obj is not None:
        if obj.get("rework_note"):
            return "", {}, ("连接器工具不支持自然语言返工；本桥接拒绝把复核意见当作查询。"
                            "请通过 rework_task 的 goal 参数提交新的结构化请求 "
                            '{"tool":"...","arguments":{...}}，原工具名/参数已保留在任务里。')
        tool = str(obj.get("tool", "")).strip()
        arguments = obj.get("arguments", {})
        if not isinstance(arguments, dict):
            return "", {}, "arguments 必须是 JSON 对象"
        if not tool:
            return "", {}, "结构化请求缺少 tool 字段"
    else:
        # 纯文本只映射为只读检索（首轮）；返工的自然语言包装会带 rework_note 而被拒绝
        if not s:
            return "", {}, "空请求"
        tool, arguments = "domain_search", {"query": s}

    if tool not in READONLY_TOOLS:
        return tool, arguments, (f"工具 '{tool}' 不在只读白名单内，已拒绝。"
                                 f"允许的只读工具: {', '.join(sorted(READONLY_TOOLS))}。"
                                 "写入/发布类操作需另设明确授权接口，本桥接不放行。")
    allowed = READONLY_TOOLS[tool]
    bad_keys = [k for k in arguments if k in FORBIDDEN_ARG_KEYS or k not in allowed]
    if bad_keys:
        return tool, arguments, (f"工具 '{tool}' 不接受参数 {bad_keys}；"
                                 f"允许: {sorted(allowed) or '(无参数)'}")
    for k, v in arguments.items():
        if isinstance(v, str) and FORBIDDEN_VALUE_RE.search(v):
            return tool, arguments, (f"参数 {k} 的值含写操作语义，已拒绝: {v[:80]}")
        if isinstance(v, list):
            for item in v:
                if isinstance(item, str) and FORBIDDEN_VALUE_RE.search(item):
                    return tool, arguments, f"参数 {k} 的列表值含写操作语义，已拒绝"
    return tool, arguments, None


# ---------------------------------------------------------------------------
# 网关发现与刷新
# ---------------------------------------------------------------------------
def _parse_config(raw: str, source: str) -> tuple[str, dict] | None:
    try:
        cfg = json.loads(raw)
        servers = cfg.get("mcpServers", {})
        entry = servers.get("connector-proxy") or servers.get("workbuddy")
        if not entry:
            return None
        url, headers = entry.get("url", ""), dict(entry.get("headers", {}))
        if url and headers:
            return url, headers
    except Exception:
        pass
    return None


def _candidates() -> list[tuple[str, dict, str]]:
    out: list[tuple[str, dict, str]] = []
    env_raw = os.environ.get("CODEBUDDY_MCP_CONFIG", "")
    if env_raw:
        c = _parse_config(env_raw, "env")
        if c:
            out.append((c[0], c[1], "env"))
    if SNAPSHOT.exists():
        try:
            c = _parse_config(SNAPSHOT.read_text(encoding="utf-8"), "snapshot")
            if c:
                out.append((c[0], c[1], "snapshot"))
        except Exception:
            pass
    return out


def _rpc(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    h = {**headers, "Content-Type": "application/json",
         "Accept": "application/json, text/event-stream"}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=h, method="POST")
    rsp = opener.open(req, timeout=timeout)
    body = rsp.read().decode("utf-8", "replace")
    lines = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
    obj = json.loads(lines[0]) if lines else json.loads(body)
    if "error" in obj:
        raise RuntimeError("RPC error: " + json.dumps(obj["error"], ensure_ascii=False)[:200])
    return obj


def list_tools(url: str, headers: dict, timeout: float = 4.0) -> list[dict]:
    obj = _rpc(url, headers, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
               timeout)
    tools = obj.get("result", {}).get("tools", [])
    if not isinstance(tools, list) or not tools:
        raise RuntimeError("tools/list 返回空或格式异常")
    return tools


# 网关身份特征：本机可能有多个 MCP 服务，必须确认这是「桌面端连接器代理」
GATEWAY_MARKERS = {"domain_search", "knowledge_search", "automation_update"}


def is_workbuddy_gateway(tools: list[dict]) -> bool:
    names = {t.get("name", "") for t in tools if isinstance(t, dict)}
    return GATEWAY_MARKERS.issubset(names)


def _listening_local_ports() -> list[int]:
    """列出本机 127.0.0.1 上处于 LISTENING 的端口，用于网关端口漂移后自动发现。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, errors="replace", timeout=8).stdout
    except Exception:
        return []
    ports: list[int] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "TCP" and "LISTENING" in line:
            addr = parts[1]
            if addr.startswith("127.0.0.1:"):
                try:
                    ports.append(int(addr.rsplit(":", 1)[1]))
                except ValueError:
                    pass
    return sorted(set(ports))


def _write_snapshot(url: str, headers: dict, source: str) -> None:
    try:
        data = {"mcpServers": {"connector-proxy": {"url": url, "headers": headers}},
                "_source": source, "_refreshed_by": "wb_connector_bridge.discover_gateway"}
        tmp = SNAPSHOT.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SNAPSHOT)
    except Exception:
        pass  # 快照写入失败不影响本次调用


def discover_gateway(refresh: bool = True) -> tuple[str, dict]:
    cands = _candidates()
    if not cands:
        raise RuntimeError("NO_GATEWAY_CONFIG: 未继承 CODEBUDDY_MCP_CONFIG 且无可用快照")

    # 1) 已知地址优先，逐個真实 tools/list 探测
    for url, headers, source in cands:
        try:
            tools = list_tools(url, headers, timeout=4.0)
            if not is_workbuddy_gateway(tools):
                continue
            if refresh:
                _write_snapshot(url, headers, source)
            print(f"[wb_bridge] gateway={url} source={source} tools={len(tools)}", file=sys.stderr)
            return url, headers
        except Exception:
            continue

    # 2) WorkBuddy 重启后端口漂移：用同一套票据扫本机监听端口
    base_headers = cands[0][1]
    tried = 0
    skip_ports = {57123, 7890}
    for item in os.environ.get("AF_SKIP_PORTS", "").split(","):
        if item.strip().isdigit():
            skip_ports.add(int(item.strip()))
    for port in _listening_local_ports():
        if port in skip_ports:
            continue
        if tried >= 60:
            break
        tried += 1
        url = f"http://127.0.0.1:{port}/mcp"
        try:
            tools = list_tools(url, base_headers, timeout=1.2)
        except Exception:
            continue
        if not is_workbuddy_gateway(tools):
            continue  # 本机其他 MCP 服务，不是桌面端连接器代理
        if refresh:
            _write_snapshot(url, base_headers, "port-scan")
        print(f"[wb_bridge] gateway rediscovered={url} tools={len(tools)}", file=sys.stderr)
        return url, base_headers

    raise RuntimeError("NO_GATEWAY_REACHABLE: 环境/快照地址均不可用，本机端口扫描也未找到网关")


# ---------------------------------------------------------------------------
def main():
    if len(sys.argv) < 3:
        print("usage: wb_connector_bridge.py <prompt_file> <result_file>", file=sys.stderr)
        sys.exit(2)
    prompt_file, result_file = Path(sys.argv[1]), Path(sys.argv[2])
    prompt = prompt_file.read_text(encoding="utf-8")

    tool, arguments, refusal = parse_prompt(prompt)
    if refusal:
        _fail(result_file, "WB_BRIDGE_REFUSED" if "rework_note" in prompt or "返工" in refusal
              else "WB_BRIDGE_DENIED", refusal)

    try:
        url, headers = discover_gateway(refresh=True)
    except Exception as e:
        _fail(result_file, "WB_BRIDGE_ERROR", f"{type(e).__name__}: {e}")

    payload = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": tool, "arguments": arguments}}
    try:
        obj = _rpc(url, headers, payload, timeout=180)
    except Exception as e:
        _fail(result_file, "WB_BRIDGE_ERROR", f"{type(e).__name__}: {e}")

    result = obj.get("result", {})
    if result.get("isError"):
        _fail(result_file, "WB_BRIDGE_ISERROR",
              json.dumps(result, ensure_ascii=False)[:600])
    content = result.get("content", [])
    texts = [c.get("text", "") for c in content
             if isinstance(c, dict) and c.get("type") == "text"]
    out = "\n".join(texts) if texts else json.dumps(result, ensure_ascii=False)
    if not out.strip():
        _fail(result_file, "WB_BRIDGE_ERROR", "连接器返回空结果")
    result_file.write_text(out, encoding="utf-8")
    print(f"[wb_bridge] tool={tool} args={list(arguments)} bytes={len(out.encode('utf-8'))}")


if __name__ == "__main__":
    main()
