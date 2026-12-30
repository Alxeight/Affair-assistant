"""运维台数据源：把 JSONL 日志整理成「谁 · 什么时候 · 做了什么 · 结果如何」。

为什么需要这一层：
`tool.invoked` 只记工具名与耗时，不记来源，手机和电脑的调用在日志里长得
一模一样，无法回答「手机上点了什么」。M6 在 HTTP 中间件补了 `http.request`
访问日志（带 client_ip 与 X-Client-App 头），两者用 trace_id 对齐后，才能
把一条请求还原成完整的一次操作。

读日志不写库、不改状态，纯只读；出任何异常都降级为空列表，绝不影响业务请求。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

LOG_KEEP_FILES = 3
TAIL_BYTES = 512 * 1024
MAX_RECORDS = 4000

# 手机端在请求头里带这个前缀（见 10_前端/mobile/src/lib/client.ts）
MOBILE_APP_PREFIX = "affair-mobile"
MOBILE_UA_HINTS = ("android", "iphone", "ipad", "ipod", "mobile", "capacitor")

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _tail_lines(path: Path, max_bytes: int = TAIL_BYTES) -> list[str]:
    """只读文件尾部，避免日志长大后一次读进内存。"""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if start and lines:
        lines = lines[1:]  # 首行大概率被截断，丢掉
    return lines


def _load_records(log_dir: Path, max_records: int = MAX_RECORDS) -> list[dict[str, Any]]:
    if not log_dir.exists():
        return []
    files = sorted(log_dir.glob("app-*.jsonl"), reverse=True)[:LOG_KEEP_FILES]
    out: list[dict[str, Any]] = []
    for path in files:  # 新 → 旧
        for line in reversed(_tail_lines(path)):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") in ("http.request", "http.denied", "tool.invoked"):
                out.append(rec)
                if len(out) >= max_records:
                    return out
    return out


def _classify(
    client_app: str,
    client_ip: str,
    user_agent: str,
    *,
    has_http: bool = True,
    internal_only: bool = False,
) -> str:
    """把一条记录归到「谁发起的」。

    为什么需要 has_http 这一维：
    `tool.invoked` 有两类「没有 IP」的合法来源，长得一模一样但性质完全不同 ——
    一是事件总线/建议引擎在后台自己调工具（internal=true），二是 MCP stdio
    或本地脚本在进程内直接调 gateway。以前两者都落到 "unknown"（未知），
    运维台看上去像有陌生人在敲门，实际是自己机器上的内部动作。
    """
    if not has_http:
        return "internal" if internal_only else "process"
    if client_app.lower().startswith(MOBILE_APP_PREFIX):
        return "mobile"
    if client_ip in LOCAL_HOSTS:
        return "local"
    ua = (user_agent or "").lower()
    if any(hint in ua for hint in MOBILE_UA_HINTS):
        return "mobile"
    if client_ip:
        return "lan"
    # 走到这里说明有 HTTP 记录却拿不到对端地址：多半是反代没传 X-Forwarded-For，
    # 或者是 ASGI 的 client 为 None。这类才是真正需要人工看的「未知」。
    return "unknown"


def _clock(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).strftime("%H:%M:%S")
    except (ValueError, TypeError):
        return (ts or "")[11:19]


def _blank(ts: str, trace_id: str) -> dict[str, Any]:
    return {
        "ts": ts,
        "clock": _clock(ts),
        "trace_id": trace_id,
        "method": "",
        "path": "",
        "status": 0,
        "duration_ms": 0,
        "client_ip": "",
        "client_app": "",
        "user_agent": "",
        "role": "",
        "actor": "",
        "http": False,
        "internal_only": False,
        "denied": "",
        "op_tool": "",
        "op_ok": None,
        "op_code": "",
        "tools": [],
    }


def _assemble(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    seq: list[str] = []

    for rec in records:  # 新 → 旧
        trace_id = str(rec.get("trace_id") or "")
        request_id = str(rec.get("request_id") or "")
        key = trace_id or f"~{request_id}"
        event = rec.get("event")

        if key not in buckets:
            buckets[key] = _blank(str(rec.get("ts") or ""), trace_id)
            seq.append(key)
        item = buckets[key]

        if event == "tool.invoked":
            item["tools"].append(
                {
                    "tool": rec.get("tool") or "",
                    "result": rec.get("result_code") or "",
                    "ms": int(rec.get("duration_ms") or 0),
                    "affected": int(rec.get("affected") or 0),
                    "internal": bool(rec.get("internal")),
                    "request_id": request_id,
                }
            )
            # actor 形如 "user:owner" / "ai:01M6..."，是没有 IP 时唯一能说明
            # 「谁干的」的字段，以前丢掉后只剩一个「未知」。
            # 同一 trace 里内部调用与真实调用混在一起时，优先留非 internal 的那个。
            actor = str(rec.get("actor") or "")
            if actor and (not item["actor"] or (item.get("actor_internal") and not rec.get("internal"))):
                item["actor"] = actor
                item["actor_internal"] = bool(rec.get("internal"))
            # 只有工具日志（无访问日志）时，时间取工具那条
            if not item["path"] and rec.get("ts"):
                item["ts"] = str(rec["ts"])
                item["clock"] = _clock(item["ts"])
        else:
            item["http"] = True
            item["method"] = rec.get("method") or ""
            item["path"] = rec.get("path") or ""
            item["status"] = int(rec.get("status") or 0)
            item["duration_ms"] = int(rec.get("duration_ms") or 0)
            item["client_ip"] = rec.get("client_ip") or ""
            item["client_app"] = rec.get("client_app") or ""
            item["user_agent"] = rec.get("user_agent") or ""
            item["role"] = rec.get("role") or ""
            item["op_tool"] = rec.get("tool") or ""
            item["op_ok"] = rec.get("op_ok")
            item["op_code"] = rec.get("op_code") or ""
            item["denied"] = str(rec.get("reason") or "") if event == "http.denied" else ""
            item["ts"] = str(rec.get("ts") or item["ts"])
            item["clock"] = _clock(item["ts"])

    items: list[dict[str, Any]] = []
    for key in seq:
        item = buckets[key]

        # 参数校验失败的调用，网关在写 tool.invoked 之前就返回了，
        # 日志里只剩访问日志。用访问日志里带下来的工具名补一条，
        # 否则手机上「新建事务失败」会显示成「未知操作 · 成功」。
        if not item["tools"] and item["op_tool"]:
            item["tools"] = [
                {
                    "tool": item["op_tool"],
                    "result": "ok" if item["op_ok"] is not False else (item["op_code"] or "error"),
                    "ms": item["duration_ms"],
                    "affected": 0,
                    "internal": False,
                    "request_id": "",
                }
            ]

        tools = [t for t in item["tools"] if not t["internal"]] or item["tools"]
        tool_names = [t["tool"] for t in tools if t["tool"]]
        failed_tool = [t for t in tools if t["result"] and t["result"] != "ok"]

        # 纯内部调用（没有任何 HTTP 访问日志，且全部工具都标了 internal）：
        # 是事件总线/建议引擎自己的动作，不是「谁从外面点了什么」，
        # 混在请求流里会把手机上的真实操作挤出去，单独归一类。
        item["internal_only"] = bool(tools) and not item["http"] and all(
            t["internal"] for t in tools
        )
        item.pop("actor_internal", None)

        item["tools"] = tools
        item["tool"] = tool_names[0] if tool_names else ""
        item["tool_list"] = tool_names
        item["kind"] = _classify(
            item["client_app"],
            item["client_ip"],
            item["user_agent"],
            has_http=item["http"],
            internal_only=item["internal_only"],
        )
        item["ok"] = (
            not item["denied"]
            and (item["status"] == 0 or item["status"] < 400)
            and not failed_tool
        )
        if item["denied"]:
            item["error"] = item["denied"]
        elif item["status"] >= 400:
            item["error"] = f"HTTP {item['status']}"
        elif failed_tool:
            item["error"] = f"{failed_tool[0]['tool']} → {failed_tool[0]['result']}"
        else:
            item["error"] = ""
        items.append(item)

    return sorted(items, key=lambda x: x["ts"], reverse=True)


def build_feed(
    *,
    log_dir: Path,
    kind: str = "all",
    query: str = "",
    limit: int = 200,
    only_error: bool = False,
    include_internal: bool = False,
) -> list[dict[str, Any]]:
    items = _assemble(_load_records(log_dir))
    q = (query or "").strip().lower()
    # 明确点了「内部调用」这一栏，就不再按默认规则把它们藏起来
    if kind == "internal":
        include_internal = True

    result: list[dict[str, Any]] = []
    for item in items:
        if item["internal_only"] and not include_internal:
            continue
        if kind != "all" and item["kind"] != kind:
            continue
        if only_error and item["ok"]:
            continue
        if q:
            haystack = " ".join(
                [
                    item["tool"],
                    item["path"],
                    item["client_ip"],
                    item["actor"],
                    item["user_agent"],
                    item["client_app"],
                    item["error"],
                ]
            ).lower()
            if q not in haystack:
                continue
        result.append(item)
        if len(result) >= max(1, min(limit, 1000)):
            break
    return result


def build_summary(*, log_dir: Path, db_bytes: int = 0) -> dict[str, Any]:
    items = _assemble(_load_records(log_dir))
    today = datetime.now().strftime("%Y-%m-%d")

    counts = {"all": 0, "mobile": 0, "local": 0, "lan": 0, "unknown": 0, "internal": 0, "process": 0}
    errors = 0
    durations: list[int] = []
    tools: dict[str, int] = {}
    last_by_kind: dict[str, str] = {}
    internal_calls = 0

    for item in items:
        # 内部调用单独计数：它们不是「有人访问了服务器」，混进今日请求数会虚高
        if item["internal_only"]:
            if item["ts"].startswith(today):
                internal_calls += 1
            last_by_kind[item["kind"]] = max(
                last_by_kind.get(item["kind"], ""), item["ts"]
            )
            continue
        if not item["ts"].startswith(today):
            # 跨天时仍统计最后活跃时间，但不进今日计数
            last_by_kind.setdefault(item["kind"], item["ts"])
            continue
        counts["all"] += 1
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
        if not item["ok"]:
            errors += 1
        for t in item["tools"]:
            if t["tool"]:
                tools[t["tool"]] = tools.get(t["tool"], 0) + 1
        if item["duration_ms"]:
            durations.append(item["duration_ms"])
        last_by_kind[item["kind"]] = item["ts"]

    avg_ms = int(sum(durations) / len(durations)) if durations else 0
    top = sorted(tools.items(), key=lambda kv: kv[1], reverse=True)[:8]

    return {
        "today": today,
        "counts": counts,
        "errors": errors,
        "avg_ms": avg_ms,
        "top_tools": [{"tool": name, "count": n} for name, n in top],
        "last_by_kind": last_by_kind,
        "internal_calls": internal_calls,
        "db_bytes": db_bytes,
        "log_dir": str(log_dir),
    }


def page_path() -> Path:
    return Path(__file__).resolve().parent / "static" / "console.html"
