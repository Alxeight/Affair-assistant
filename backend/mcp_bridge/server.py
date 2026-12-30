"""MCP Server 协议分发器（FR-IF-01）。

一条消息的生命周期：

    JSON-RPC 请求 → 方法分发 → tools/call → ToolBackend → ToolGateway
                                      ↓业务失败
                           isError=true 的 tool result（不是 JSON-RPC error）

为什么业务失败不用 JSON-RPC error：MCP 的约定是「工具执行失败」属于结果，
要交给模型看（它可能改参数重试）；只有「请求本身不合法」才用协议错误。
这条区分直接决定 AI 能不能自我纠正。
"""

from __future__ import annotations

import json
from typing import Any

from gateway import registry
from gateway.registry import ToolSpec

from . import mapping, protocol
from .backend_client import BackendProtocolError, BackendUnavailable, ToolBackend

# 工具结果文本上限：超过就截断并提示模型「用 query 缩小范围」，
# 避免一次查询把上下文吃穿（M3 讨论场景尤其敏感）。
MAX_TEXT_CHARS = 12_000
MAX_RENDER_ITEMS = 20


class McpServer:
    """无状态分发器：不持连接、不持 Session，只持一个 backend 句柄。"""

    def __init__(
        self,
        backend: ToolBackend,
        *,
        actor_type: str = "ai",
        actor_id: str = "ai:mcp-client",
        exposed_prefixes: tuple[str, ...] = mapping.DEFAULT_EXPOSED_PREFIXES,
        server_version: str = "0.3.0-m2",
        initialised_hook: Any = None,
    ) -> None:
        self.backend = backend
        self.actor_type = actor_type
        self.actor_id = actor_id
        self.exposed_prefixes = exposed_prefixes
        self.server_version = server_version
        self.protocol_version = protocol.LATEST_PROTOCOL_VERSION
        self.client_info: dict[str, Any] = {}
        self._initialised_hook = initialised_hook

    # ------------------------------------------------------------------
    async def handle(self, request: protocol.Request) -> dict[str, Any] | None:
        """处理一条请求。返回 None 表示这是通知、不需要回包。"""
        try:
            result = await self._dispatch(request)
        except protocol.JsonRpcError as exc:
            if request.notification:
                return None
            return exc.to_response(request.id)
        except Exception as exc:  # noqa: BLE001 - 协议层兜底，绝不裸抛
            if request.notification:
                return None
            return protocol.JsonRpcError(
                protocol.INTERNAL_ERROR, f"服务端内部错误：{exc}"
            ).to_response(request.id)

        if request.notification:
            return None
        return protocol.make_result(request.id, result)

    async def _dispatch(self, request: protocol.Request) -> dict[str, Any]:
        method = request.method

        if method == "initialize":
            return self._initialize(request.params)
        if method in ("notifications/initialized", "initialized"):
            if self._initialised_hook:
                self._initialised_hook()
            return {}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tools()}
        if method == "tools/call":
            return await self._tools_call(request.params)
        if method in ("notifications/cancelled", "notifications/roots/list_changed"):
            return {}

        raise protocol.JsonRpcError(protocol.METHOD_NOT_FOUND, f"不支持的方法：{method}")

    # ------------------------------------------------------------------
    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        self.protocol_version = protocol.negotiate_version(params.get("protocolVersion"))
        info = params.get("clientInfo")
        if isinstance(info, dict):
            self.client_info = info
            name = str(info.get("name") or "").strip()
            version = str(info.get("version") or "").strip()
            if name:
                slug = "".join(ch for ch in name if ch.isalnum() or ch in "-_.")[:24] or "client"
                self.actor_id = f"ai:{slug}" + (f"/{version[:10]}" if version else "")
                self.actor_id = self.actor_id[:40]
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {
                "name": protocol.SERVER_NAME,
                "title": protocol.SERVER_TITLE,
                "version": self.server_version,
            },
            "instructions": (
                "这是「事务管家」的事务接口。所有操作都经同一条工具网关：权限、幂等、限流、审计一致。\n"
                "使用建议：\n"
                "1. 不确定事项 id 时先用 affair.query 查，不要编造 id；\n"
                "2. 完成事项用 affair.set_done，不要用 affair.update 改状态；\n"
                "3. 删除默认进回收站，必须给出 reason；物理删除对 AI 不可用；\n"
                "4. 时间一律 ISO 8601，如 2026-11-07T18:00:00+08:00；\n"
                "5. 写操作可用 request_id 做幂等：重试时沿用同一个值，不会重复创建。"
            ),
        }

    def _tools(self) -> list[dict[str, Any]]:
        self._ensure_tools()
        return mapping.list_tools(registry.all_tools(), self.actor_type, self.exposed_prefixes)

    def _ensure_tools(self) -> None:
        """独立进程里工具未必已注册（注册发生在 import 时），调用前兜一次。"""
        if not registry.all_tools():
            from .bootstrap import ensure_tools_registered

            ensure_tools_registered()

    # ------------------------------------------------------------------
    async def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise protocol.JsonRpcError(protocol.INVALID_PARAMS, "tools/call 缺少 name")

        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise protocol.JsonRpcError(protocol.INVALID_PARAMS, "arguments 必须是对象")

        spec = registry.get_tool(name)
        if spec is None:
            raise protocol.JsonRpcError(
                protocol.INVALID_PARAMS, f"未知工具：{name}", {"known": self._tool_names()}
            )
        if not mapping.is_exposed(spec, self.exposed_prefixes):
            raise protocol.JsonRpcError(
                protocol.INVALID_PARAMS,
                f"工具 {name} 未对本协议开放（调试类工具不对外暴露）",
                {"exposed": self._tool_names()},
            )

        # request_id 是网关的幂等键，不属于业务参数，必须剥离后再下发
        args = dict(arguments)
        request_id = args.pop("request_id", None)
        trace_id = args.pop("trace_id", None)
        if request_id is not None and not isinstance(request_id, str):
            raise protocol.JsonRpcError(protocol.INVALID_PARAMS, "request_id 必须是字符串")

        try:
            envelope = await self.backend.invoke(
                name,
                args,
                actor_type=self.actor_type,
                actor_id=self.actor_id,
                request_id=request_id,
                trace_id=trace_id,
            )
        except BackendUnavailable as exc:
            return self._error_result("BACKEND_UNAVAILABLE", str(exc))
        except BackendProtocolError as exc:
            return self._error_result("BACKEND_PROTOCOL_ERROR", str(exc))

        return self._envelope_result(name, envelope)

    def _tool_names(self) -> list[str]:
        self._ensure_tools()
        return [spec.name for spec in registry.all_tools() if mapping.is_exposed(spec, self.exposed_prefixes)]

    # ------------------------------------------------------------------
    def _envelope_result(self, tool: str, envelope: dict[str, Any]) -> dict[str, Any]:
        meta = envelope.get("meta") or {}
        if envelope.get("ok"):
            data = envelope.get("data")
            text = _render_payload(tool, data, meta)
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": data if isinstance(data, dict) else {"data": data},
                "isError": False,
                "_meta": _meta(envelope, meta),
            }

        error = envelope.get("error") or {}
        code = error.get("code") or "INTERNAL_ERROR"
        message = error.get("message") or "调用失败"
        fields = error.get("fields") or []
        lines = [f"调用 {tool} 失败：[{code}] {message}"]
        if fields:
            lines.append("问题字段：" + "、".join(str(f) for f in fields))
        lines.extend(_warning_lines(meta))
        return {
            "content": [{"type": "text", "text": "\n".join(lines)}],
            "structuredContent": {"ok": False, "error": error},
            "isError": True,
            "_meta": _meta(envelope, meta),
        }

    def _error_result(self, code: str, message: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": f"调用失败：[{code}] {message}"}],
            "structuredContent": {"ok": False, "error": {"code": code, "message": message}},
            "isError": True,
            "_meta": {"protocol": "mcp", "server_version": self.server_version},
        }


# ----------------------------------------------------------------------
# 结果渲染：文本给模型读，structuredContent 给程序用（与 REST 逐字一致）
# ----------------------------------------------------------------------
def _meta(envelope: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol": "mcp",
        "request_id": envelope.get("request_id"),
        "trace_id": envelope.get("trace_id"),
        "elapsed_ms": meta.get("elapsed_ms", 0),
        "idempotent_hit": bool(meta.get("idempotent_hit")),
        "affected": meta.get("affected", 0),
        "warnings": meta.get("warnings") or [],
    }


def _warning_lines(meta: dict[str, Any]) -> list[str]:
    warnings = meta.get("warnings") or []
    return [f"⚠ 提示：{w}" for w in warnings]


def _render_payload(tool: str, data: Any, meta: dict[str, Any]) -> str:
    """把工具结果压成模型好读的文本。

    列表类结果只渲染关键字段（M1 的 affair_view 有 25 个字段，全渲染纯浪费上下文），
    但结构化数据原样放在 structuredContent 里，程序消费方拿到的仍是完整对象。
    """
    head = _warning_lines(meta)

    if isinstance(data, dict) and isinstance(data.get("items"), list):
        items = data["items"]
        total = data.get("total", len(items))
        body = [f"共 {total} 条，本次返回 {len(items)} 条："]
        for item in items[:MAX_RENDER_ITEMS]:
            body.append(_render_item(item))
        if len(items) > MAX_RENDER_ITEMS:
            body.append(f"…其余 {len(items) - MAX_RENDER_ITEMS} 条未展开")
        if total > len(items):
            body.append("提示：还有更多数据，用 limit / offset 翻页")
        text = "\n".join(head + body)
        return _truncate(text)

    text = _truncate(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    return "\n".join(head + [text]) if head else text


def _render_item(item: Any) -> str:
    if not isinstance(item, dict):
        return f"- {item}"
    if "title" not in item:
        return "- " + json.dumps(item, ensure_ascii=False, default=str)[:200]
    bits = [
        item.get("id", ""),
        f"[{item.get('level', '-')}]",
        str(item.get("status", "-")),
        str(item.get("title", "")),
    ]
    deadline = item.get("end_at_display") or item.get("end_at")
    if deadline:
        bits.append(f"截止 {deadline}")
    if item.get("progress") is not None:
        bits.append(f"进度 {item['progress']}%")
    if item.get("rank_score") is not None:
        bits.append(f"评分 {item['rank_score']}")
    if item.get("pinned"):
        bits.append("置顶")
    tags = item.get("tags") or []
    if tags:
        bits.append("标签 " + ",".join(str(t) for t in tags))
    return "- " + " | ".join(str(b) for b in bits if b not in ("", None))


def _truncate(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + f"\n…（内容过长已截断，原文 {len(text)} 字符；请用更精确的筛选条件缩小范围）"


__all__ = ["McpServer", "MAX_TEXT_CHARS", "MAX_RENDER_ITEMS"]
