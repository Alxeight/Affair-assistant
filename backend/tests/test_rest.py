"""REST 层（FR-CORE-01）。

只验证三件事：信封结构、trace 贯通、CORS 可用（便携测试台从 file:// 打开，
Origin 为 null，必须放行）。
"""

from __future__ import annotations

from httpx import AsyncClient


async def test_healthz(client: AsyncClient) -> None:
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["database_ok"] is True
    assert body["tools"] >= 8
    assert body["now_utc"].endswith("+00:00")


async def test_manifest_lists_tools(client: AsyncClient) -> None:
    # M3 补丁（B3）：默认只返回业务工具，调试工具需显式 include_debug
    resp = await client.get("/api/v1/tools")
    body = resp.json()
    names = {item["name"] for item in body["items"]}
    assert names == {
        "affair.create", "affair.update", "affair.query",
        "affair.set_done", "affair.delete", "affair.restore", "affair.stats",
        # v1.0：子任务清单明细
        "affair.subtasks",
        # M5 新增（FR-T-10 拖拽置顶）
        "affair.pin", "affair.reorder",
        "note.create", "note.update", "note.query",
        "note.delete", "note.restore", "note.template.list",
        # M5 新增（FR-OPS-01~03）
        "ops.backup.create", "ops.backup.list", "ops.export.create",
        "ops.import.execute", "ops.metrics.get", "ops.parse.quick_input",
        "ops.shortcuts.list",
    }
    assert body["include_debug"] is False
    assert body["count"] == len(names)

    create = next(i for i in body["items"] if i["name"] == "affair.create")
    assert create["write"] is True
    assert create["category"] == "business"
    assert "properties" in create["params_schema"]

    # 调试工具：必须显式索取才出现，且分类为 debug
    full = (await client.get("/api/v1/tools?include_debug=true")).json()
    full_names = {item["name"] for item in full["items"]}
    assert {"demo.create", "demo.query", "demo.delete", "demo.restore",
            "system.echo", "system.echo_write", "system.ids.sample",
            "system.audit.query", "system.events.query"} <= full_names
    assert all(
        item["category"] == "debug"
        for item in full["items"] if item["name"].startswith(("demo.", "system."))
    )
    assert full["count"] > body["count"]

    # 按分类单取
    debug_only = (await client.get("/api/v1/tools?category=debug")).json()
    assert debug_only["count"] == full["count"] - body["count"]
    assert all(item["category"] == "debug" for item in debug_only["items"])


async def test_invoke_and_trace_header(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/tools/invoke",
        json={"tool": "system.echo", "params": {"message": "hi"}, "actor": {"type": "user", "id": "u1"}},
        headers={"X-Trace-Id": "trace_fixed_001"},
    )
    body = resp.json()
    assert resp.status_code == 200
    assert body["ok"] is True
    assert body["data"]["message"] == "hi"
    assert body["trace_id"] == "trace_fixed_001"
    assert resp.headers["X-Trace-Id"] == "trace_fixed_001"
    assert "elapsed_ms" in body["meta"]


async def test_error_envelope_is_200_with_code(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/tools/invoke", json={"tool": "ghost.tool", "params": {}})
    body = resp.json()
    assert resp.status_code == 200
    assert body["ok"] is False
    assert body["error"]["code"] == "NOT_FOUND"


async def test_request_id_echoed(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/tools/invoke",
        json={"tool": "system.echo", "params": {}, "request_id": "req_abc"},
    )
    assert resp.json()["request_id"] == "req_abc"


async def test_cors_preflight_allows_file_origin(client: AsyncClient) -> None:
    resp = await client.options(
        "/api/v1/tools/invoke",
        headers={
            "Origin": "null",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code in (200, 204)
    assert resp.headers.get("access-control-allow-origin") in ("*", "null")


async def test_index_route(client: AsyncClient) -> None:
    resp = await client.get("/")
    assert resp.status_code == 200
    assert "invoke" in resp.json()
