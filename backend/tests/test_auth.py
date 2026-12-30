"""身份与隔离测试（v1.0 多租户）。

核心命题从旧版的"token 之后请求体不作数"，升级为两条：

1. **没有有效访问码就进不来**（回环地址除外，且生产关闭该后门）；
2. **拿到访问码也只能看到自己的数据** —— 这一条比第一条更重要，
   因为"能登录但能看别人的"是最常见、也最难被发现的多租户缺陷。
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app import create_app
from core import auth, ids, tenant


async def _make_user(
    container, username: str, *, kind: str = "human", role: str = "member", disabled: int = 0
):
    """造一个真实用户，返回 (user, 明文访问码)。明文只在这里出现一次。"""
    token = tenant.new_access_token()
    now = "2026-11-20T02:00:00.000+08:00"
    row = tenant.User(
        id=ids.new_id(),
        username=username,
        kind=kind,
        role=role,
        token_hash=tenant.hash_token(token),
        token_hint=tenant.token_hint(token),
        disabled=disabled,
        created_at=now,
        updated_at=now,
    )
    async with container.database.session() as session:
        session.add(row)
        await session.commit()
    return row, token


async def _client(container, token: str | None = None) -> AsyncClient:
    app = create_app(container.settings)
    app.state.container = container
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    # 模拟公网来源：client 主机不在回环名单里，本地免登录不生效
    transport = ASGITransport(app=app, client=("203.0.113.9", 12345))
    return AsyncClient(transport=transport, base_url="http://testserver", headers=headers)


# ---------------------------------------------------------------- 解析层
@pytest.mark.asyncio
async def test_loopback_allowed_as_local_owner(container):
    async with container.database.session() as session:
        p = await auth.resolve(
            authorization=None, client_host="127.0.0.1",
            session=session, settings=container.settings,
        )
    assert p.role == auth.ROLE_LOCAL
    assert p.user_id == auth.LOCAL_OWNER_ID


@pytest.mark.asyncio
async def test_public_without_token_rejected(container):
    async with container.database.session() as session:
        with pytest.raises(auth.AuthError, match="缺少"):
            await auth.resolve(
                authorization=None, client_host="203.0.113.9",
                session=session, settings=container.settings,
            )


@pytest.mark.asyncio
async def test_local_owner_can_be_disabled(container):
    container.settings.allow_local_owner = False
    try:
        async with container.database.session() as session:
            with pytest.raises(auth.AuthError, match="本机免登录已关闭"):
                await auth.resolve(
                    authorization=None, client_host="127.0.0.1",
                    session=session, settings=container.settings,
                )
    finally:
        container.settings.allow_local_owner = True


@pytest.mark.asyncio
async def test_valid_token_maps_to_user(container):
    row, token = await _make_user(container, "alice")
    async with container.database.session() as session:
        p = await auth.resolve(
            authorization=f"Bearer {token}", client_host="203.0.113.9",
            session=session, settings=container.settings,
        )
    assert p.role == auth.ROLE_HUMAN
    assert p.user_id == row.id
    assert p.username == "alice"


@pytest.mark.asyncio
async def test_agent_token_maps_to_agent_role(container):
    row, token = await _make_user(container, "agent-x", kind="ai")
    async with container.database.session() as session:
        p = await auth.resolve(
            authorization=f"Bearer {token}", client_host="203.0.113.9",
            session=session, settings=container.settings,
        )
    assert p.role == auth.ROLE_AGENT
    assert p.actor_type == "ai"
    assert p.user_id == row.id


@pytest.mark.asyncio
async def test_bad_token_rejected(container):
    await _make_user(container, "alice")
    async with container.database.session() as session:
        with pytest.raises(auth.AuthError, match="无效"):
            await auth.resolve(
                authorization="Bearer deadbeefdeadbeef", client_host="203.0.113.9",
                session=session, settings=container.settings,
            )


@pytest.mark.asyncio
async def test_disabled_user_forbidden(container):
    _, token = await _make_user(container, "stopped", disabled=1)
    async with container.database.session() as session:
        with pytest.raises(auth.AuthError) as ei:
            await auth.resolve(
                authorization=f"Bearer {token}", client_host="203.0.113.9",
                session=session, settings=container.settings,
            )
    assert ei.value.status == 403


# ---------------------------------------------------------------- HTTP 层
@pytest.mark.asyncio
async def test_http_requires_token_from_public(container):
    async with await _client(container) as ac:
        resp = await ac.post("/api/v1/tools/invoke", json={"tool": "affair.stats", "params": {}})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_http_accepts_real_token(container):
    _, token = await _make_user(container, "alice")
    async with await _client(container, token) as ac:
        resp = await ac.post(
            "/api/v1/tools/invoke",
            json={"tool": "affair.create", "params": {"title": "从 HTTP 建的事务"}},
        )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


@pytest.mark.asyncio
async def test_http_ignores_body_actor(container):
    """拿着人类访问码，在 body 里写 actor=ai 提不了权。"""
    user_row, token = await _make_user(container, "alice")
    async with await _client(container, token) as ac:
        resp = await ac.post(
            "/api/v1/tools/invoke",
            json={
                "tool": "affair.create",
                "params": {"title": "提权尝试"},
                "actor": {"type": "ai", "id": "fake-agent"},
            },
        )
    assert resp.json()["ok"] is True

    from sqlalchemy import select

    from core.models import ToolAuditLog

    async with container.database.session() as session:
        rows = (
            await session.execute(
                select(ToolAuditLog).where(ToolAuditLog.tool == "affair.create")
            )
        ).scalars().all()
    assert rows, "审计没有落库"
    assert all(r.actor_id == user_row.id for r in rows), "actor 仍被请求体操纵"
    assert all(r.user_id == user_row.id for r in rows), "审计缺少 user_id"


# ---------------------------------------------------------------- 隔离（最关键）
@pytest.mark.asyncio
async def test_two_users_cannot_see_each_other(container):
    alice, alice_token = await _make_user(container, "alice")
    bob, bob_token = await _make_user(container, "bob")

    async with await _client(container, alice_token) as ac:
        r = await ac.post(
            "/api/v1/tools/invoke",
            json={"tool": "affair.create", "params": {"title": "爱丽丝的私事"}},
        )
        assert r.json()["ok"] is True
        created_id = r.json()["data"]["id"]

    async with await _client(container, bob_token) as ac:
        r = await ac.post("/api/v1/tools/invoke", json={"tool": "affair.query", "params": {"limit": 50}})
        items = r.json()["data"]["items"]
        assert all(i["id"] != created_id for i in items), "鲍勃看到了爱丽丝的事务"

        # 直接按 id 改也改不动（表现为 NOT_FOUND，不泄露存在性）
        r2 = await ac.post(
            "/api/v1/tools/invoke",
            json={"tool": "affair.update", "params": {"id": created_id, "title": "篡改"}},
        )
        assert r2.json()["ok"] is False

    async with await _client(container, alice_token) as ac:
        r = await ac.post("/api/v1/tools/invoke", json={"tool": "affair.query", "params": {"limit": 50}})
        assert any(i["id"] == created_id for i in r.json()["data"]["items"])


@pytest.mark.asyncio
async def test_same_tag_name_allowed_across_users(container):
    """tags.name 从全局唯一降为 (owner, name) 唯一：两人都能用「客户」这个标签。"""
    _, alice_token = await _make_user(container, "alice")
    _, bob_token = await _make_user(container, "bob")

    for token, title in ((alice_token, "A 的客户事"), (bob_token, "B 的客户事")):
        async with await _client(container, token) as ac:
            r = await ac.post(
                "/api/v1/tools/invoke",
                json={"tool": "affair.create", "params": {"title": title, "tags": ["客户"]}},
            )
            assert r.json()["ok"] is True, r.text


@pytest.mark.asyncio
async def test_agent_identity_is_its_own_tenant(container):
    """AI 注册码注册出来的是独立租户：它建的事务，人类看不到。"""
    _, human_token = await _make_user(container, "alice")
    _, agent_token = await _make_user(container, "agent-x", kind="ai")

    async with await _client(container, agent_token) as ac:
        r = await ac.post(
            "/api/v1/tools/invoke",
            json={"tool": "affair.create", "params": {"title": "agent 自己记的事"}},
        )
        assert r.json()["ok"] is True
        agent_affair = r.json()["data"]["id"]

    async with await _client(container, human_token) as ac:
        r = await ac.post("/api/v1/tools/invoke", json={"tool": "affair.query", "params": {"limit": 50}})
        assert all(i["id"] != agent_affair for i in r.json()["data"]["items"])
