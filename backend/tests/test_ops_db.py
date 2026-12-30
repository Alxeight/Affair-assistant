"""运维台独立密码 + 数据库浏览器 + 智能体视图（v1.0 P6）。

守住的规则：
1. 运维台是第二把钥匙 —— 用户访问码打不开它；
2. 没配密码时给出可执行的报错，而不是让人对着 401 猜；
3. 数据库浏览只读、表名白名单、敏感列出口脱敏；
4. agent 使用情况按 kind='ai' 的账号聚合，不是会议室里的五张人格卡。
"""

from __future__ import annotations

import pytest

from core import tenant

PASSWORD = "OPS-TEST-PASSWORD-0123456"


def _set_password(container) -> None:
    container.settings.ops_password_hash = tenant.hash_password(PASSWORD)


async def _ops_token(client) -> str:
    r = await client.post("/api/v1/ops/login", json={"password": PASSWORD})
    body = r.json()
    assert body["ok"] is True, body
    return body["token"]


# ---------------------------------------------------------------- 登录
@pytest.mark.asyncio
async def test_ops_login_requires_configured_password(container, client):
    container.settings.ops_password_hash = ""
    r = await client.post("/api/v1/ops/login", json={"password": "whatever"})
    assert r.status_code == 503
    assert r.json()["code"] == "OPS_NOT_CONFIGURED"
    assert "gen_secrets" in r.json()["error"]


@pytest.mark.asyncio
async def test_ops_login_rejects_wrong_password(container, client):
    _set_password(container)
    r = await client.post("/api/v1/ops/login", json={"password": "nope-nope-nope"})
    assert r.status_code == 401
    assert r.json()["code"] == "BAD_PASSWORD"


@pytest.mark.asyncio
async def test_ops_login_issues_session_token(container, client):
    _set_password(container)
    token = await _ops_token(client)
    assert "." in token
    r = await client.get("/api/v1/ops/db/overview", headers={"X-Ops-Token": token})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_user_token_cannot_open_ops(container, client):
    """用户访问码是数据钥匙，不是运维台钥匙 —— 两套凭证不能互相顶替。"""
    _set_password(container)
    from core.timeutil import SystemClock
    from identity.service import IdentityService

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        rows = await svc.create_invites(kind="user", count=1)
        user, token = await svc.register(username="alice", invite_code=rows[0].code)

    # 即使这个用户是管理员，也不能凭访问码读运维数据
    r = await client.get(
        "/api/v1/ops/db/tables", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 401
    assert r.json()["code"] == "OPS_AUTH_REQUIRED"


# ---------------------------------------------------------------- 数据库浏览
@pytest.mark.asyncio
async def test_db_tables_and_read(container, client):
    from tests.conftest import invoke, ok

    created = ok(await invoke(container, "affair.create", {"title": "给运维台看的事务"}))
    _set_password(container)
    hdr = {"X-Ops-Token": await _ops_token(client)}

    tables = (await client.get("/api/v1/ops/db/tables", headers=hdr)).json()
    names = {t["name"] for t in tables["items"]}
    assert {"users", "affairs", "invite_codes", "tool_audit_logs"} <= names

    one = (await client.get("/api/v1/ops/db/table", params={"name": "affairs"}, headers=hdr)).json()
    assert one["ok"] is True
    assert one["total"] >= 1
    assert "title" in [c["name"] for c in one["columns"]]
    assert any(row.get("id") == created["id"] for row in one["items"])


@pytest.mark.asyncio
async def test_db_sensitive_columns_are_masked(container, client):
    from core.timeutil import SystemClock
    from identity.service import IdentityService

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        rows = await svc.create_invites(kind="user", count=1)
        await svc.register(username="bob", invite_code=rows[0].code)

    _set_password(container)
    hdr = {"X-Ops-Token": await _ops_token(client)}
    data = (await client.get("/api/v1/ops/db/table", params={"name": "users"}, headers=hdr)).json()
    assert data["items"], "至少要有一个用户"
    for row in data["items"]:
        assert row["token_hash"].startswith("•••"), "访问码摘要不能出现在运维台"
        assert row["username"] in ("bob",)


@pytest.mark.asyncio
async def test_db_rejects_unknown_table(container, client):
    _set_password(container)
    hdr = {"X-Ops-Token": await _ops_token(client)}
    r = await client.get(
        "/api/v1/ops/db/table", params={"name": "affairs; DROP TABLE users"}, headers=hdr
    )
    assert r.status_code in (404, 422)
    # 表还在
    r2 = await client.get("/api/v1/ops/db/table", params={"name": "users"}, headers=hdr)
    assert r2.status_code == 200


@pytest.mark.asyncio
async def test_db_limit_is_capped(container, client):
    _set_password(container)
    hdr = {"X-Ops-Token": await _ops_token(client)}
    data = (
        await client.get(
            "/api/v1/ops/db/table", params={"name": "users", "limit": 9999}, headers=hdr
        )
    ).json()
    assert data["limit"] <= 200, "运维台不允许一次拉全表"


# ---------------------------------------------------------------- 智能体视图
@pytest.mark.asyncio
async def test_agents_view_tracks_agent_accounts(container, client):
    from core.timeutil import SystemClock
    from identity.service import IdentityService
    from tests.conftest import invoke, ok, user

    # 一个 agent 账号 + 一次真实调用
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        codes = await svc.create_invites(kind="ai", count=1)
        agent, _ = await svc.register(username="助手一号", invite_code=codes[0].code)
    assert agent.kind == "ai"

    await invoke(
        container, "affair.create", {"title": "agent 建的事务"},
        user(agent.id),
        owner_id=agent.id,
    )

    _set_password(container)
    hdr = {"X-Ops-Token": await _ops_token(client)}
    data = (await client.get("/api/v1/ops/db/agents", headers=hdr)).json()
    assert data["ok"] is True
    row = next((i for i in data["items"] if i["username"] == "助手一号"), None)
    assert row is not None, "注册出来的 agent 必须出现在运维台"
    assert row["calls"] >= 1
    assert any(t["tool"] == "affair.create" for t in row["top_tools"])
    assert data["totals"]["agents"] >= 1

    calls = (
        await client.get(
            "/api/v1/ops/db/agent-calls", params={"username": "助手一号"}, headers=hdr
        )
    ).json()
    assert calls["count"] >= 1
    assert calls["items"][0]["tool"] == "affair.create"


# ---------------------------------------------------------------- 页面结构
@pytest.mark.asyncio
async def test_ops_page_has_three_views(client):
    """页面本身免鉴权，但必须只含骨架、不含数据。"""
    r = await client.get("/ops")
    assert r.status_code == 200
    html = r.text
    for token in (
        'id="navs"',
        'id="viewFeed"',
        'id="viewDb"',
        'id="viewAgents"',
        "/api/v1/ops/login",
        "运维台登录",
        "X-Ops-Token",
    ):
        assert token in html, f"运维台页面缺少 {token}"
    assert "API_TOKEN" not in html, "旧文案还在，会误导人去找全局访问码"
