"""REST 与 MCP 契约一致性测试（FR-IF-01 验收第 3 条）。

做法：同一容器、同一网关、同一份数据，两条协议各调一次，然后对拍。

对比什么：
- **结构**：字段集合、嵌套字段集合、类型必须完全一致（少一个字段就是契约破裂）；
- **取值**：非易变字段逐字相等；易变字段（hours_left / updated_at / generated_at）
  按设计剥掉——它们依赖"当前时刻"，两次调用差几微秒是正常的，不是契约差异；
- **失败**：错误码与问题字段列表必须完全一致（AI 靠它决定要不要改参数重试）。

为什么必须同时有这两层：只看结构会放过"分级字段算错"，只看取值会被时间戳噪音误伤。
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app import Container, create_app
from gateway.schemas import Actor
from core import ids
from mcp_bridge import protocol
from mcp_bridge.backend_client import HttpBackendClient
from mcp_bridge.server import McpServer

# 易变字段：与"此刻"绑定的值，跨协议比对时必须忽略
VOLATILE_KEYS = {"hours_left", "updated_at", "generated_at"}


# ---------------------------------------------------------------- 夹具
@pytest_asyncio.fixture
async def channels(container: Container):
    """返回 (REST 客户端, MCP 分发器, 容器)，三者共用同一个 Container。"""
    application = create_app(container.settings)
    application.state.container = container
    transport = ASGITransport(app=application)

    rest = AsyncClient(transport=transport, base_url="http://testserver")
    backend = HttpBackendClient("http://testserver", transport=transport)
    server = McpServer(backend, actor_type="ai", actor_id="ai:contract")
    try:
        yield rest, server, container
    finally:
        await rest.aclose()
        await backend.aclose()


# ---------------------------------------------------------------- 工具
async def rest_invoke(
    rest: AsyncClient,
    tool: str,
    params: dict[str, Any],
    actor: Actor | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "tool": tool,
        "params": params,
        "actor": (actor or Actor(type="ai", id="ai:contract")).model_dump(),
    }
    if request_id:
        body["request_id"] = request_id
    response = await rest.post("/api/v1/tools/invoke", json=body)
    assert response.status_code == 200
    return response.json()


async def mcp_invoke(
    server: McpServer,
    tool: str,
    params: dict[str, Any],
    request_id: str | None = None,
) -> dict[str, Any]:
    arguments = dict(params)
    if request_id:
        arguments["request_id"] = request_id
    request = protocol.parse_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    )
    response = await server.handle(request)
    assert "result" in response, f"MCP 返回了协议错误：{response.get('error')}"
    return response["result"]


def strip_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: strip_volatile(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [strip_volatile(v) for v in value]
    return value


def shape_of(value: Any) -> Any:
    """递归字段骨架：只关心有哪些键，不关心值。"""
    if isinstance(value, dict):
        return {k: shape_of(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape_of(value[0])] if value else []
    return type(value).__name__


def assert_same_contract(rest_env: dict[str, Any], mcp_result: dict[str, Any]) -> None:
    if rest_env["ok"]:
        assert mcp_result["isError"] is False, mcp_result["content"][0]["text"]
        rest_data = rest_env["data"]
        mcp_data = mcp_result["structuredContent"]
        assert shape_of(rest_data) == shape_of(mcp_data), "两条协议的字段骨架不一致"
        assert strip_volatile(rest_data) == strip_volatile(mcp_data), "两条协议的取值不一致"
    else:
        assert mcp_result["isError"] is True, "REST 失败，MCP 却报成功——存在特权通道"
        rest_error = rest_env["error"]
        mcp_error = mcp_result["structuredContent"]["error"]
        assert rest_error["code"] == mcp_error["code"]
        assert (rest_error.get("fields") or []) == (mcp_error.get("fields") or [])


async def create_affair(container: Container, title: str, **kwargs: Any) -> dict[str, Any]:
    params = {"title": title, "level": "B", "category": "工作", **kwargs}
    envelope = await container.gateway.invoke("affair.create", params, Actor(type="user", id="user"))
    assert envelope.ok, envelope.error
    return envelope.data


# ---------------------------------------------------------------- 成功路径
async def test_query_contract(channels):
    rest, server, container = channels
    await create_affair(container, "契约-查询-甲", level="A")
    await create_affair(container, "契约-查询-乙", level="C")

    params = {"levels": ["A", "B", "C"], "limit": 50}
    rest_env = await rest_invoke(rest, "affair.query", params)
    mcp_result = await mcp_invoke(server, "affair.query", params)

    assert_same_contract(rest_env, mcp_result)
    assert rest_env["data"]["total"] >= 2


async def test_query_keyword_contract(channels):
    rest, server, container = channels
    await create_affair(container, "契约检索-审计报告-771")
    params = {"keyword": "审计报告", "limit": 20}

    rest_env = await rest_invoke(rest, "affair.query", params)
    mcp_result = await mcp_invoke(server, "affair.query", params)
    assert_same_contract(rest_env, mcp_result)


async def test_stats_contract(channels):
    rest, server, container = channels
    await create_affair(container, "契约-统计-甲", level="A")
    params = {"days": 30}

    rest_env = await rest_invoke(rest, "affair.stats", params)
    mcp_result = await mcp_invoke(server, "affair.stats", params)
    assert_same_contract(rest_env, mcp_result)


async def test_create_contract_across_protocols(channels):
    """同一 request_id 先走 REST 再走 MCP：必须命中同一幂等记录，返回同一条数据。

    这条同时证明两件事：① 两协议共享幂等表；② 写操作结果在两条通道上逐字一致。
    """
    rest, server, container = channels
    request_id = ids.new_prefixed("req")
    params = {"title": "契约-跨协议幂等", "level": "A", "category": "工作"}

    rest_env = await rest_invoke(rest, "affair.create", params, request_id=request_id)
    assert rest_env["ok"] and rest_env["meta"]["idempotent_hit"] is False

    mcp_result = await mcp_invoke(server, "affair.create", params, request_id=request_id)
    assert mcp_result["isError"] is False
    assert mcp_result["_meta"]["idempotent_hit"] is True, "MCP 没有复用 REST 的幂等记录"
    assert_same_contract(rest_env, mcp_result)

    # 库里只有一条（不用 keyword：FTS 是 1s 异步窗口，此处直接列全量）
    listed = await container.gateway.invoke("affair.query", {"limit": 50}, Actor(type="user", id="user"))
    same_title = [i for i in listed.data["items"] if i["title"] == "契约-跨协议幂等"]
    assert len(same_title) == 1, "幂等失效：跨协议重复创建了两条"


async def test_update_contract(channels):
    rest, server, container = channels
    created = await create_affair(container, "契约-更新-甲", level="C")
    params = {"id": created["id"], "level": "A", "remark": "改过"}

    rest_env = await rest_invoke(rest, "affair.update", params)
    mcp_result = await mcp_invoke(server, "affair.update", params)
    assert_same_contract(rest_env, mcp_result)
    # AI 改非 AI 数据 → 两条协议都必须给出同一条警告
    assert rest_env["meta"]["warnings"] == mcp_result["_meta"]["warnings"]
    assert any("非 AI 创建" in w for w in rest_env["meta"]["warnings"])


async def test_set_done_contract(channels):
    rest, server, container = channels
    created = await create_affair(container, "契约-完成-甲")
    params = {"id": created["id"], "done": True}

    rest_env = await rest_invoke(rest, "affair.set_done", params)
    mcp_result = await mcp_invoke(server, "affair.set_done", params)
    assert_same_contract(rest_env, mcp_result)
    assert rest_env["data"]["status"] == "archived"


async def test_delete_contract(channels):
    """两个独立事务各删一次，比对返回结构与状态（id 不同，故只比骨架）。"""
    rest, server, container = channels
    a = await create_affair(container, "契约-删除-甲")
    b = await create_affair(container, "契约-删除-乙")
    reason = "契约测试清理"

    rest_env = await rest_invoke(rest, "affair.delete", {"ids": [a["id"]], "reason": reason})
    mcp_result = await mcp_invoke(server, "affair.delete", {"ids": [b["id"]], "reason": reason})

    assert rest_env["ok"] and mcp_result["isError"] is False
    assert shape_of(rest_env["data"]) == shape_of(mcp_result["structuredContent"])
    assert rest_env["meta"]["affected"] == mcp_result["_meta"]["affected"] == 1


async def test_restore_contract_for_user_actor(channels):
    """恢复是**有状态**的操作：同一条不能恢复两次，因此两条协议各恢复一条。"""
    rest, server, container = channels
    first = await create_affair(container, "契约-恢复-甲")
    second = await create_affair(container, "契约-恢复-乙")
    for affair in (first, second):
        await container.gateway.invoke(
            "affair.delete", {"ids": [affair["id"]], "reason": "准备恢复"}, Actor(type="user", id="user")
        )
    user_server = McpServer(server.backend, actor_type="user", actor_id="user")

    rest_env = await rest_invoke(
        rest, "affair.restore", {"ids": [first["id"]]}, actor=Actor(type="user", id="user")
    )
    mcp_result = await mcp_invoke(user_server, "affair.restore", {"ids": [second["id"]]})

    assert rest_env["ok"] and mcp_result["isError"] is False
    assert shape_of(rest_env["data"]) == shape_of(mcp_result["structuredContent"])
    assert rest_env["data"]["restored"] == [first["id"]]
    assert mcp_result["structuredContent"]["restored"] == [second["id"]]


# ---------------------------------------------------------------- 失败路径
async def test_validation_error_contract(channels):
    rest, server, container = channels
    params = {"title": "契约-非法等级", "level": "X"}

    rest_env = await rest_invoke(rest, "affair.create", params)
    mcp_result = await mcp_invoke(server, "affair.create", params)
    assert rest_env["error"]["code"] == "VALIDATION_FAILED"
    assert_same_contract(rest_env, mcp_result)


async def test_not_found_contract(channels):
    rest, server, container = channels
    params = {"id": ids.new_id(), "title": "不存在的事务"}

    rest_env = await rest_invoke(rest, "affair.update", params)
    mcp_result = await mcp_invoke(server, "affair.update", params)
    assert rest_env["error"]["code"] == "NOT_FOUND"
    assert_same_contract(rest_env, mcp_result)


async def test_ai_hard_delete_denied_on_both_protocols(channels):
    rest, server, container = channels
    created = await create_affair(container, "契约-硬删-甲")
    params = {"ids": [created["id"]], "hard": True, "reason": "想物理删除"}

    rest_env = await rest_invoke(rest, "affair.delete", params)
    mcp_result = await mcp_invoke(server, "affair.delete", params)

    assert rest_env["error"]["code"] == "PERMISSION_DENIED"
    assert_same_contract(rest_env, mcp_result)
    # 数据必须还在（拦截发生在鉴权段，不依赖 handler 自觉）
    still = await container.gateway.invoke("affair.query", {"limit": 50}, Actor(type="user", id="user"))
    assert any(item["id"] == created["id"] for item in still.data["items"])


async def test_ai_restore_denied_on_both_protocols(channels):
    rest, server, container = channels
    created = await create_affair(container, "契约-恢复拒绝-甲")
    await container.gateway.invoke(
        "affair.delete", {"ids": [created["id"]], "reason": "准备"}, Actor(type="user", id="user")
    )
    params = {"ids": [created["id"]]}

    rest_env = await rest_invoke(rest, "affair.restore", params)
    mcp_result = await mcp_invoke(server, "affair.restore", params)
    assert rest_env["error"]["code"] == "PERMISSION_DENIED"
    assert_same_contract(rest_env, mcp_result)


async def test_ai_delete_without_reason_denied_on_both(channels):
    rest, server, container = channels
    created = await create_affair(container, "契约-缺理由-甲")
    params = {"ids": [created["id"]]}

    rest_env = await rest_invoke(rest, "affair.delete", params)
    mcp_result = await mcp_invoke(server, "affair.delete", params)
    assert rest_env["error"]["code"] == "VALIDATION_FAILED"
    assert_same_contract(rest_env, mcp_result)


# ---------------------------------------------------------------- 挂载的 HTTP 通道
async def test_mounted_rpc_endpoint_matches_dispatcher(channels):
    """/api/v1/mcp/rpc 必须返回与 dispatcher 完全相同的 JSON-RPC 结构。"""
    rest, server, container = channels
    await create_affair(container, "契约-挂载通道-甲")

    payload = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "affair.query", "arguments": {"limit": 5}},
    }
    direct = await server.handle(protocol.parse_message(payload))
    response = await rest.post("/api/v1/mcp/rpc", json=payload)
    mounted = response.json()

    assert mounted["id"] == 7
    assert mounted["result"]["isError"] is False
    assert strip_volatile(mounted["result"]["structuredContent"]) == strip_volatile(
        direct["result"]["structuredContent"]
    )


async def test_mounted_rpc_handles_protocol_error(channels):
    rest, _, _ = channels
    response = await rest.post("/api/v1/mcp/rpc", json={"jsonrpc": "2.0", "id": 9, "method": "nope"})
    body = response.json()
    assert body["error"]["code"] == protocol.METHOD_NOT_FOUND
    assert body["id"] == 9


async def test_mounted_rpc_notification_returns_204(channels):
    rest, _, _ = channels
    response = await rest.post(
        "/api/v1/mcp/rpc", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert response.status_code == 204


async def test_mounted_rpc_uses_same_rate_limit_bucket(channels):
    """MCP 通道不能自带限流桶：两条协议共用同一 actor 的额度。"""
    rest, server, container = channels
    limiter = container.gateway.limiter
    key = "ai:ai:contract|w"

    before = limiter.snapshot().get(key, 0)
    await rest_invoke(rest, "affair.create", {"title": "契约-限流桶-甲"})
    after_rest = limiter.snapshot().get(key, 0)
    await mcp_invoke(server, "affair.create", {"title": "契约-限流桶-乙"})
    after_mcp = limiter.snapshot().get(key, 0)

    assert after_rest == before + 1
    assert after_mcp == after_rest + 1, "MCP 调用没有计入同一个限流桶"
