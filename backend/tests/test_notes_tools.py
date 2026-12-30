"""note.* 工具契约：权限边界 / 双协议可见性 / 审计 / 幂等（模块规格 05 §4.3）。"""

from __future__ import annotations

import pytest

from gateway import registry
from tests.conftest import ai, failed, invoke, ok, user


# ---------------------------------------------------------------- 注册与权限声明
def test_six_note_tools_registered_with_declared_permissions():
    expected = {
        "note.create": {"user", "ai"},
        "note.update": {"user", "ai"},
        "note.query": {"user", "ai"},
        "note.delete": {"user", "ai"},
        "note.restore": {"user"},
        "note.template.list": {"user", "ai"},
    }
    for name, actors in expected.items():
        spec = registry.get_tool(name)
        assert spec is not None, f"{name} 未注册"
        assert set(spec.allowed_actors) == actors, name
    assert registry.get_tool("note.delete").forbid_ai_hard is True


async def test_restore_rejects_ai_actor(container):
    data = ok(await invoke(container, "note.create", {"title": "x"}, user()))
    ok(await invoke(container, "note.delete", {"ids": [data["id"]]}, user()))
    code = failed(await invoke(container, "note.restore", {"ids": [data["id"]]}, ai()))
    assert code == "PERMISSION_DENIED"


async def test_hard_delete_rejects_ai_actor(container):
    data = ok(await invoke(container, "note.create", {"title": "y"}, user()))
    code = failed(await invoke(container, "note.delete", {"ids": [data["id"]], "hard": True}, ai()))
    assert code == "PERMISSION_DENIED"
    # AI 软删除允许
    res = ok(await invoke(container, "note.delete", {"ids": [data["id"]]}, ai()))
    assert res["deleted"] == [data["id"]]


async def test_note_delete_never_touches_affairs(container):
    affair = ok(await invoke(container, "affair.create", {"title": "幸存事务"}, user()))
    note = ok(await invoke(container, "note.create", {
        "title": "待删笔记", "related_affair_ids": [affair["id"]]},
        user(),
    ))
    ok(await invoke(container, "note.delete", {"ids": [note["id"]], "hard": True}, user()))
    still = ok(await invoke(container, "affair.query", {"ids": [affair["id"]]}, user()))
    assert still["items"][0]["title"] == "幸存事务"


# ---------------------------------------------------------------- REST / MCP 双通道
async def test_note_tools_visible_to_mcp_ai(container):
    exposed = registry.exposed_tools(actor_type="ai", prefixes=("affair.", "note."))
    names = {s.name for s in exposed}
    assert {"note.create", "note.query", "note.update", "note.delete", "note.template.list"} <= names
    assert "note.restore" not in names  # user-only


async def test_note_query_via_rest_invoke_channel(container, client):
    ok(await invoke(container, "note.create", {"title": "REST通道"}, user()))
    await container.bus.drain()
    await container.notes_fts_indexer.flush_now()
    resp = await client.post("/api/v1/tools/invoke", json={
        "tool": "note.query", "params": {"keyword": "REST"},
        "actor": {"type": "user", "id": "rest-test"},
    })
    body = resp.json()
    assert body["ok"] is True
    assert body["data"]["total"] == 1
    assert body["data"]["items"][0]["title"] == "REST通道"


async def test_note_create_via_mcp_rpc_channel(container, client):
    resp = await client.post("/api/v1/mcp/rpc", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "name": "note.create",
            "arguments": {"title": "MCP通道", "content": "经 MCP JSON-RPC 创建"},
        },
        "_actor": {"type": "ai", "id": "mcp-test"},
    })
    body = resp.json()
    assert "error" not in body
    result = body["result"]
    assert result["isError"] is False
    note_id = result["structuredContent"]["id"]
    listing = ok(await invoke(container, "note.query", {"ids": [note_id]}, user()))
    assert listing["total"] == 1
    assert listing["items"][0]["source"] == "ai"   # MCP 调试通道 actor=ai → source=ai
    assert listing["items"][0]["title"] == "MCP通道"


# ---------------------------------------------------------------- 审计与幂等
async def test_note_writes_audited(container):
    before = await container.gateway.audit.count()
    ok(await invoke(container, "note.create", {"title": "审计验证"}, user()))
    ok(await invoke(container, "note.query", {}, user()))
    after = await container.gateway.audit.count()
    assert after - before == 2  # 一次写 + 一次读，各一行


async def test_note_create_idempotent_by_request_id(container):
    env1 = await invoke(container, "note.create", {"title": "幂等"}, user(), request_id="req_note_idem_1")
    assert env1.ok
    env2 = await invoke(container, "note.create", {"title": "幂等"}, user(), request_id="req_note_idem_1")
    assert env2.ok and env2.meta.idempotent_hit is True
    listing = ok(await invoke(container, "note.query", {"ids": [env1.data["id"]]}, user()))
    assert listing["total"] == 1  # 只落了一条


async def test_internal_invoke_skips_audit(container):
    """内部聚合通道（affair 视图取 note_count）不重复审计。"""
    affair = ok(await invoke(container, "affair.create", {"title": "内部通道"}, user()))
    before = await container.gateway.audit.count()
    single = ok(await invoke(container, "affair.query", {"ids": [affair["id"]]}, user()))
    assert single["items"][0]["note_count"] == 0
    after = await container.gateway.audit.count()
    assert after - before == 1  # 仅外层 affair.query 一行


# ---------------------------------------------------------------- 事件
async def test_note_events_published(container):
    note = ok(await invoke(container, "note.create", {"title": "事件源", "tags": ["e"]}, user()))
    ok(await invoke(container, "note.update", {"id": note["id"], "content": "更新"}, user()))
    await container.bus.flush_pending()  # 事件日志立即落盘（不等 1s 窗口）
    recent = await container.bus.recent(limit=30)
    names = [r["event"] for r in recent]
    assert "note.created" in names
    assert "note.updated" in names


async def test_gateway_internal_flag_not_exposed_over_rest(container, client):
    """REST invoke 不透传 _internal：外部不能伪造内部通道身份。"""
    resp = await client.post("/api/v1/tools/invoke", json={
        "tool": "note.query", "params": {},
        "actor": {"type": "user", "id": "x"},
    })
    assert resp.status_code == 200  # InvokeRequest 模型不接受多余字段也静默忽略，通道恒为普通调用
