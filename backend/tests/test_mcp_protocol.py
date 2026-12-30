"""MCP 分发器与 JSON-RPC 协议测试（FR-IF-01）。

用假后端（FakeBackend）隔离网关，专门验证「协议行为」：
方法分发、版本协商、错误码选择、通知不回包、request_id 剥离、结果形状。
业务正确性交给契约测试与 M1 的既有测试。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from mcp_bridge import protocol
from mcp_bridge.backend_client import BackendProtocolError, BackendUnavailable
from mcp_bridge.server import McpServer

import app  # noqa: F401  导入即注册全部工具


def envelope_ok(data: Any = None, *, warnings: list[str] | None = None, **meta: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "data": data if data is not None else {"id": "01JABCDEFGHJKMNPQRSTVWXYZ0"},
        "error": None,
        "request_id": "req_test",
        "trace_id": "trace_test",
        "meta": {
            "elapsed_ms": 5,
            "idempotent_hit": False,
            "affected": 1,
            "warnings": warnings or [],
            **meta,
        },
    }


def envelope_fail(code: str = "PERMISSION_DENIED", message: str = "无权操作", fields=None) -> dict[str, Any]:
    return {
        "ok": False,
        "data": None,
        "error": {"code": code, "message": message, "fields": fields},
        "request_id": "req_test",
        "trace_id": "trace_test",
        "meta": {"elapsed_ms": 2, "idempotent_hit": False, "affected": 0, "warnings": []},
    }


class FakeBackend:
    def __init__(self, response: dict[str, Any] | None = None, *, error: Exception | None = None) -> None:
        self.response = response if response is not None else envelope_ok()
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, tool, params, *, actor_type, actor_id, request_id=None, trace_id=None):  # noqa: ANN001
        self.calls.append(
            {
                "tool": tool,
                "params": params,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "request_id": request_id,
                "trace_id": trace_id,
            }
        )
        if self.error:
            raise self.error
        return self.response

    async def healthz(self):  # noqa: ANN201
        return {"ok": True}


def make_server(backend: FakeBackend | None = None, **kwargs: Any) -> McpServer:
    return McpServer(backend or FakeBackend(), **kwargs)


async def call(server: McpServer, method: str, params: dict[str, Any] | None = None, *, id_: Any = 1):
    request = protocol.parse_message(
        {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    )
    return await server.handle(request)


# ---------------------------------------------------------------- 解析
def test_parse_valid_request():
    req = protocol.parse_message('{"jsonrpc":"2.0","id":"a1","method":"ping"}')
    assert req.method == "ping"
    assert req.id == "a1"
    assert req.notification is False
    assert req.params == {}


def test_parse_notification_has_no_id():
    req = protocol.parse_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert req.notification is True
    assert req.id is None


def test_parse_bad_json():
    with pytest.raises(protocol.JsonRpcError) as exc:
        protocol.parse_message("{not json")
    assert exc.value.code == protocol.PARSE_ERROR


def test_parse_rejects_wrong_jsonrpc_version():
    with pytest.raises(protocol.JsonRpcError) as exc:
        protocol.parse_message({"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert exc.value.code == protocol.INVALID_REQUEST


def test_parse_rejects_non_object_params():
    with pytest.raises(protocol.JsonRpcError) as exc:
        protocol.parse_message({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1, 2]})
    assert exc.value.code == protocol.INVALID_PARAMS


def test_parse_rejects_non_object_payload():
    with pytest.raises(protocol.JsonRpcError) as exc:
        protocol.parse_message("[1,2,3]")
    assert exc.value.code == protocol.INVALID_REQUEST


# ---------------------------------------------------------------- 版本协商
@pytest.mark.parametrize("version", protocol.SUPPORTED_PROTOCOL_VERSIONS)
def test_negotiate_echoes_supported_version(version):
    assert protocol.negotiate_version(version) == version


def test_negotiate_falls_back_to_latest():
    assert protocol.negotiate_version("1999-01-01") == protocol.LATEST_PROTOCOL_VERSION
    assert protocol.negotiate_version(None) == protocol.LATEST_PROTOCOL_VERSION


# ---------------------------------------------------------------- initialize
async def test_initialize_returns_capabilities_and_instructions():
    server = make_server()
    response = await call(server, "initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "cursor"}})

    result = response["result"]
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    assert result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"]["tools"]["listChanged"] is False
    assert result["serverInfo"]["name"] == protocol.SERVER_NAME
    assert "affair.query" in result["instructions"]
    # 客户端名会变成 actor_id，审计里能看出是哪个客户端干的
    assert server.actor_id.startswith("ai:cursor")


async def test_initialize_sanitises_client_name():
    server = make_server()
    await call(server, "initialize", {"clientInfo": {"name": "Bad Name!!/中文", "version": "1.2.3"}})
    assert server.actor_id.startswith("ai:BadName")
    assert len(server.actor_id) <= 40


async def test_initialize_tolerates_missing_client_info():
    server = make_server(actor_id="ai:fallback")
    response = await call(server, "initialize", {})
    assert response["result"]["protocolVersion"] == protocol.LATEST_PROTOCOL_VERSION
    assert server.actor_id == "ai:fallback"


# ---------------------------------------------------------------- 通知与心跳
async def test_initialized_notification_returns_none():
    server = make_server()
    request = protocol.parse_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert await server.handle(request) is None


async def test_ping():
    response = await call(make_server(), "ping")
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {}}


async def test_unknown_method():
    response = await call(make_server(), "resources/list")
    assert response["error"]["code"] == protocol.METHOD_NOT_FOUND


async def test_unknown_notification_is_silent():
    server = make_server()
    request = protocol.parse_message({"jsonrpc": "2.0", "method": "notifications/whatever"})
    assert await server.handle(request) is None


# ---------------------------------------------------------------- tools/list
async def test_tools_list_only_business_tools():
    server = make_server()
    response = await call(server, "tools/list")
    tools = response["result"]["tools"]
    assert len(tools) == 14  # affair 9（AI 视角：含 M5 pin/reorder、v1.0 subtasks）+ note 5（M4）
    assert all(t["name"].startswith(("affair.", "note.")) for t in tools)
    assert "affair.restore" not in [t["name"] for t in tools]
    assert "note.restore" not in [t["name"] for t in tools]


async def test_tools_list_respects_actor():
    user_server = make_server(actor_type="user")
    response = await call(user_server, "tools/list")
    assert len(response["result"]["tools"]) == 16  # + 两类 restore


# ---------------------------------------------------------------- tools/call 参数
async def test_tools_call_requires_name():
    response = await call(make_server(), "tools/call", {"arguments": {}})
    assert response["error"]["code"] == protocol.INVALID_PARAMS


async def test_tools_call_arguments_must_be_object():
    response = await call(make_server(), "tools/call", {"name": "affair.query", "arguments": []})
    assert response["error"]["code"] == protocol.INVALID_PARAMS


async def test_tools_call_unknown_tool_lists_known():
    # M4 起 note.create 已注册（原用例以它作未注册示例）；换用真正未注册的名字
    response = await call(make_server(), "tools/call", {"name": "note.purge", "arguments": {}})
    assert response["error"]["code"] == protocol.INVALID_PARAMS
    assert "affair.create" in response["error"]["data"]["known"]
    assert "note.create" in response["error"]["data"]["known"]


async def test_tools_call_rejects_debug_tool():
    """system.echo 已注册，但不在对外命名空间 —— 协议层直接拒，不进网关。"""
    backend = FakeBackend()
    response = await call(make_server(backend), "tools/call", {"name": "system.echo", "arguments": {}})
    assert response["error"]["code"] == protocol.INVALID_PARAMS
    assert backend.calls == []


async def test_request_id_is_stripped_from_arguments():
    backend = FakeBackend()
    server = make_server(backend)
    await call(
        server,
        "tools/call",
        {"name": "affair.create", "arguments": {"title": "x", "request_id": "req_abc"}},
    )
    assert backend.calls[0]["params"] == {"title": "x"}, "request_id 不能混进业务参数"
    assert backend.calls[0]["request_id"] == "req_abc"


async def test_actor_passed_through():
    backend = FakeBackend()
    server = make_server(backend, actor_type="ai", actor_id="ai:cursor")
    await call(server, "tools/call", {"name": "affair.query", "arguments": {}})
    assert backend.calls[0]["actor_type"] == "ai"
    assert backend.calls[0]["actor_id"] == "ai:cursor"


async def test_non_string_request_id_rejected():
    response = await call(make_server(), "tools/call", {"name": "affair.query", "arguments": {"request_id": 5}})
    assert response["error"]["code"] == protocol.INVALID_PARAMS


# ---------------------------------------------------------------- tools/call 结果
async def test_success_result_shape():
    backend = FakeBackend(envelope_ok({"id": "01JABC", "title": "交报告"}, warnings=["同名事务已存在"]))
    response = await call(make_server(backend), "tools/call", {"name": "affair.create", "arguments": {"title": "交报告"}})

    result = response["result"]
    assert result["isError"] is False
    assert result["structuredContent"] == {"id": "01JABC", "title": "交报告"}
    text = result["content"][0]["text"]
    assert "⚠ 提示：同名事务已存在" in text, "警告必须让模型看见，否则它会漏掉同名冲突"
    assert result["_meta"]["protocol"] == "mcp"
    assert result["_meta"]["warnings"] == ["同名事务已存在"]


async def test_idempotent_hit_surfaces_in_meta():
    backend = FakeBackend(envelope_ok(idempotent_hit=True))
    response = await call(make_server(backend), "tools/call", {"name": "affair.create", "arguments": {}})
    assert response["result"]["_meta"]["idempotent_hit"] is True


async def test_business_failure_is_tool_result_not_protocol_error():
    backend = FakeBackend(envelope_fail("PERMISSION_DENIED", "AI 不允许物理删除"))
    response = await call(make_server(backend), "tools/call", {"name": "affair.delete", "arguments": {}})

    assert "error" not in response, "业务失败不能占协议层的 error 位"
    result = response["result"]
    assert result["isError"] is True
    assert "[PERMISSION_DENIED]" in result["content"][0]["text"]
    assert result["structuredContent"]["ok"] is False


async def test_validation_failure_lists_fields():
    backend = FakeBackend(envelope_fail("VALIDATION_FAILED", "参数校验失败", fields=["level"]))
    response = await call(make_server(backend), "tools/call", {"name": "affair.create", "arguments": {}})
    assert "问题字段：level" in response["result"]["content"][0]["text"]


async def test_backend_unavailable_returns_actionable_hint():
    backend = FakeBackend(error=BackendUnavailable("连接被拒绝"))
    response = await call(make_server(backend), "tools/call", {"name": "affair.query", "arguments": {}})
    result = response["result"]
    assert result["isError"] is True
    assert "BACKEND_UNAVAILABLE" in result["content"][0]["text"]


async def test_backend_protocol_error_is_wrapped():
    backend = FakeBackend(error=BackendProtocolError("返回非信封"))
    response = await call(make_server(backend), "tools/call", {"name": "affair.query", "arguments": {}})
    assert "BACKEND_PROTOCOL_ERROR" in response["result"]["content"][0]["text"]


async def test_unexpected_exception_becomes_internal_error():
    backend = FakeBackend(error=RuntimeError("boom"))
    response = await call(make_server(backend), "tools/call", {"name": "affair.query", "arguments": {}})
    assert response["error"]["code"] == protocol.INTERNAL_ERROR


# ---------------------------------------------------------------- 文本渲染
async def test_query_list_is_rendered_compactly():
    items = [
        {
            "id": f"01JABCDEFGHJKMNPQRSTVWXY{i:02d}",
            "title": f"事项{i}",
            "level": "A",
            "status": "active",
            "end_at_display": "2026-11-07 18:00:00+08:00",
            "progress": 40,
            "rank_score": 420,
            "tags": ["安全"],
            "pinned": i == 0,
        }
        for i in range(3)
    ]
    backend = FakeBackend(envelope_ok({"total": 3, "count": 3, "items": items}))
    response = await call(make_server(backend), "tools/call", {"name": "affair.query", "arguments": {}})

    text = response["result"]["content"][0]["text"]
    assert "共 3 条" in text
    assert "[A]" in text and "截止 2026-11-07 18:00:00+08:00" in text
    assert "进度 40%" in text
    assert "置顶" in text
    # 结构化数据仍然是全量，程序消费方不受文本压缩影响
    assert response["result"]["structuredContent"]["items"] == items


async def test_long_list_is_truncated_with_page_hint():
    items = [{"id": f"id{i}", "title": f"t{i}", "level": "C", "status": "active"} for i in range(30)]
    backend = FakeBackend(envelope_ok({"total": 30, "count": 30, "items": items}))
    response = await call(make_server(backend), "tools/call", {"name": "affair.query", "arguments": {}})
    text = response["result"]["content"][0]["text"]
    assert "其余 10 条未展开" in text


async def test_huge_payload_is_truncated():
    from mcp_bridge.server import MAX_TEXT_CHARS

    backend = FakeBackend(envelope_ok({"blob": "x" * (MAX_TEXT_CHARS + 100)}))
    response = await call(make_server(backend), "tools/call", {"name": "affair.stats", "arguments": {}})
    text = response["result"]["content"][0]["text"]
    assert "已截断" in text
    assert len(text) < MAX_TEXT_CHARS + 300


def test_dumps_is_single_line():
    payload = {"jsonrpc": "2.0", "result": {"text": "多行\n内容"}}
    dumped = protocol.dumps(payload)
    assert "\n" not in dumped
    assert json.loads(dumped) == payload
