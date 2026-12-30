"""注册 / 登录 / 邀请码 / 无主数据认领（v1.0 P2）。

这一组测试守住三条产品规则：
1. 没有邀请码，注册接口什么也做不了；
2. 邀请码一次性，用完即废；
3. 第一个注册的人接管历史数据并成为管理员 —— 否则升级上来的旧数据会变成
   "谁都看不见"的孤儿数据。
"""

from __future__ import annotations

import pytest

from core import tenant
from core.db import Database
from core.timeutil import SystemClock
from identity.service import IdentityError, IdentityService


async def _svc(container) -> IdentityService:
    session = container.database.session()
    return IdentityService(session, clock=SystemClock(), settings=container.settings)


async def _make_invite(container, kind: str = "user") -> str:
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        rows = await svc.create_invites(kind=kind, count=1)
        return rows[0].code


@pytest.mark.asyncio
async def test_register_requires_valid_invite(container):
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        with pytest.raises(IdentityError) as ei:
            await svc.register(username="alice", invite_code="AAAAAAAAAAAAAAAA")
        assert ei.value.code == "INVITE_NOT_FOUND"


@pytest.mark.asyncio
async def test_register_success_and_first_is_admin(container):
    code = await _make_invite(container)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user, token = await svc.register(username="alice", invite_code=tenant.format_invite_code(code))
    assert user.role == "admin"
    assert user.kind == "human"
    assert len(token) == 64
    # 服务端只存哈希
    assert user.token_hash == tenant.hash_token(token)
    assert token not in user.token_hash


@pytest.mark.asyncio
async def test_invite_is_single_use(container):
    code = await _make_invite(container)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        await svc.register(username="alice", invite_code=code)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        with pytest.raises(IdentityError) as ei:
            await svc.register(username="bob", invite_code=code)
        assert ei.value.code == "INVITE_USED"


@pytest.mark.asyncio
async def test_duplicate_username_rejected(container):
    c1 = await _make_invite(container)
    c2 = await _make_invite(container)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        await svc.register(username="alice", invite_code=c1)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        with pytest.raises(IdentityError) as ei:
            await svc.register(username="ALICE", invite_code=c2)
        assert ei.value.code == "USERNAME_TAKEN"


@pytest.mark.asyncio
async def test_ai_invite_creates_independent_agent(container):
    code = await _make_invite(container, kind="ai")
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user, _ = await svc.register(username="agent-x", invite_code=code)
    assert user.kind == "ai"
    # AI 不抢管理员位
    assert user.role == "member"


@pytest.mark.asyncio
async def test_login_and_rotate(container):
    code = await _make_invite(container)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user, token = await svc.register(username="alice", invite_code=code)

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        ok_user = await svc.login(username="alice", access_token=token)
        assert ok_user.id == user.id
        with pytest.raises(IdentityError) as ei:
            await svc.login(username="alice", access_token="0" * 64)
        assert ei.value.code == "BAD_CREDENTIALS"

        fresh = await svc.rotate_token(ok_user)

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        with pytest.raises(IdentityError):
            await svc.login(username="alice", access_token=token)  # 旧码已失效
        await svc.login(username="alice", access_token=fresh)


@pytest.mark.asyncio
async def test_first_user_claims_orphan_data(container):
    """升级上来的老数据（owner_id='')在第一个用户注册时被认领。"""
    from tests.conftest import invoke, ok

    created = ok(await invoke(container, "affair.create", {"title": "升级前的老事务"}))
    orphan_id = created["id"]

    # 人为把归属清空，模拟迁移后的状态
    from sqlalchemy import text as _text

    async with container.database.session() as session:
        await session.execute(
            _text("UPDATE affairs SET owner_id = '' WHERE id = :i"), {"i": orphan_id}
        )
        await session.commit()

    code = await _make_invite(container)
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user, _ = await svc.register(username="alice", invite_code=code)

    async with container.database.session() as session:
        row = (
            await session.execute(
                _text("SELECT owner_id FROM affairs WHERE id = :i"), {"i": orphan_id}
            )
        ).first()
    assert row[0] == user.id, "无主数据没有被认领"


@pytest.mark.asyncio
async def test_http_register_and_login_flow(container, client):
    code = await _make_invite(container)

    r = await client.post(
        "/api/v1/auth/register",
        json={"username": "alice", "invite_code": tenant.format_invite_code(code)},
    )
    body = r.json()
    assert body["ok"] is True
    token = body["access_token"]

    r2 = await client.post("/api/v1/auth/login", json={"username": "alice", "access_token": token})
    assert r2.json()["ok"] is True
    assert r2.json()["user"]["role"] == "admin"

    # 用拿到的访问码真的能调工具
    r3 = await client.post(
        "/api/v1/tools/invoke",
        json={"tool": "affair.create", "params": {"title": "注册后的第一条"}},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r3.json()["ok"] is True
