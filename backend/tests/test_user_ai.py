"""用户级 AI Key 与会议室开关（v1.0 P3）。

守住的规则：
1. 没配 Key 的用户开不了会议室 —— 不能偷偷用服务器的全局 Key 替他花钱；
2. Key 落库是密文，接口回显永远打码；
3. 「仅本机」模式的 Key 在远程设备上不生效；
4. 服务器没配主密钥时，保存 Key 给出可执行的报错，而不是 500。
"""

from __future__ import annotations

import pytest

from core import tenant, user_ai
from core.timeutil import SystemClock
from identity.service import IdentityError, IdentityService

MASTER = "pytest-ai-key-master-secret-0123456789"


# ---------------------------------------------------------------- 纯函数
def test_profile_off_is_not_usable():
    class _U:
        ai_key_mode = "off"
        ai_key_cipher = None
        ai_base_url = ""
        ai_model_name = ""
        ai_key_status = "unset"

    p = user_ai.profile_of(_U(), master=MASTER)
    assert p.mode == "off"
    assert not p.has_key
    assert not p.usable(from_local=True)
    assert p.view()["has_key"] is False


def test_profile_decrypt_failure_marks_broken():
    class _U:
        ai_key_mode = "server"
        ai_key_cipher = "v1:bm90LXJlYWxseS1hLWNpcGhlcg=="   # 解不开
        ai_base_url = "https://api.deepseek.com/v1"
        ai_model_name = "deepseek-chat"
        ai_key_status = "ok"

    p = user_ai.profile_of(_U(), master=MASTER)
    assert p.broken
    assert not p.usable(from_local=True)
    assert p.view()["status"] == "broken"


def test_profile_missing_master_does_not_raise():
    class _U:
        ai_key_mode = "server"
        ai_key_cipher = "v1:AAAA"
        ai_base_url = ""
        ai_model_name = ""
        ai_key_status = "ok"

    # 主密钥没配（部署漏了一步）不能 500，只能当作解不开
    p = user_ai.profile_of(_U(), master="")
    assert p.broken


def test_bearing_only_overrides_ai_fields():
    from core.config import Settings

    base = Settings(
        ai_base_url="https://server.example/v1",
        ai_api_key="server-key",
        ai_model_name="server-model",
        ai_room_token_budget=1234,
    )
    profile = user_ai.AiProfile(
        mode="server", base_url="https://mine.example/v1",
        api_key="sk-user", model_name="deepseek-chat",
    )
    eff = user_ai.bearing(base, profile, from_local=False)
    assert eff.ai_api_key == "sk-user"
    assert eff.ai_base_url == "https://mine.example/v1"
    assert eff.ai_model_name == "deepseek-chat"
    # 全局预算等参数不被用户覆盖
    assert eff.ai_room_token_budget == 1234
    # 原对象没被改
    assert base.ai_api_key == "server-key"


def test_bearing_returns_global_when_unusable():
    from core.config import Settings

    base = Settings(ai_api_key="server-key")
    eff = user_ai.bearing(base, user_ai.EMPTY, from_local=True)
    assert eff is base


@pytest.mark.parametrize(
    "mode,api_key,from_local,is_local_owner,expect",
    [
        ("server", "sk-x", False, False, "ok"),
        ("local", "sk-x", True, False, "ok"),
        ("local", "sk-x", False, False, "local_only"),
        ("off", "", False, False, "no_user_key"),
        ("server", "sk-x", False, True, "ok"),
        ("off", "", False, True, "ok"),
    ],
)
def test_meeting_state_matrix(mode, api_key, from_local, is_local_owner, expect):
    from core.config import Settings

    settings = Settings(ai_api_key="", ai_base_url="")
    profile = user_ai.AiProfile(mode=mode, api_key=api_key)
    _, reason = user_ai.meeting_state(
        settings, profile,
        from_local=from_local, is_local_owner=is_local_owner, require_key=True,
    )
    assert reason == expect
    if expect != "ok":
        assert user_ai.message_for(expect), "每个拒绝原因都要有给人看的话术"


def test_meeting_state_relaxed_falls_back_to_global_key():
    from core.config import Settings

    settings = Settings(ai_api_key="server-key", ai_base_url="https://x/v1")
    enabled, reason = user_ai.meeting_state(
        settings, user_ai.EMPTY,
        from_local=False, is_local_owner=False, require_key=False,
    )
    assert enabled and reason == "ok"


# ---------------------------------------------------------------- Service
async def _register(container, username: str = "alice"):
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        rows = await svc.create_invites(kind="user", count=1)
        code = rows[0].code
    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user, token = await svc.register(username=username, invite_code=code)
        return user.id, token


@pytest.mark.asyncio
async def test_set_key_encrypts_and_masks(container, monkeypatch):
    uid, _ = await _register(container)

    async def _fake_probe(**kw):
        return True, "ok", "连接正常"

    monkeypatch.setattr(user_ai, "probe", _fake_probe)

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user = await session.get(tenant.User, uid)
        view = await svc.set_ai_key(
            user, api_key="sk-abcdefghijklmnop", mode="server",
            base_url="https://api.deepseek.com/v1", model_name="deepseek-chat",
        )
    assert view["has_key"] is True
    assert view["mode"] == "server"
    assert view["status"] == "ok"
    assert "sk-abcdefghijklmnop" not in str(view)   # 明文绝不回显

    async with container.database.session() as session:
        row = await session.get(tenant.User, uid)
        assert row.ai_key_cipher.startswith("v1:")
        assert "sk-abcdefghijklmnop" not in row.ai_key_cipher
        assert row.ai_key_mode == "server"
        # 能解回来
        assert tenant.decrypt_secret(row.ai_key_cipher, master=MASTER) == "sk-abcdefghijklmnop"


@pytest.mark.asyncio
async def test_set_key_rejects_bad_input(container, monkeypatch):
    uid, _ = await _register(container)
    monkeypatch.setattr(user_ai, "probe", lambda **kw: _async((True, "ok", "")))

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user = await session.get(tenant.User, uid)
        with pytest.raises(IdentityError) as ei:
            await svc.set_ai_key(user, api_key="short", mode="server")
        assert ei.value.code == "BAD_API_KEY"
        with pytest.raises(IdentityError) as ei2:
            await svc.set_ai_key(user, api_key="sk-1234567890", mode="weird")
        assert ei2.value.code == "BAD_MODE"


@pytest.mark.asyncio
async def test_clear_key_turns_ai_off(container, monkeypatch):
    uid, _ = await _register(container)
    monkeypatch.setattr(user_ai, "probe", lambda **kw: _async((True, "ok", "")))

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user = await session.get(tenant.User, uid)
        await svc.set_ai_key(user, api_key="sk-1234567890", mode="server")

    async with container.database.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
        user = await session.get(tenant.User, uid)
        await svc.clear_ai_key(user)
        profile = await svc.ai_profile(user)
    assert profile.mode == "off"
    assert not profile.has_key


@pytest.mark.asyncio
async def test_missing_master_key_gives_actionable_error(container):
    uid, _ = await _register(container)
    original = container.settings.ai_key_secret
    container.settings.ai_key_secret = ""
    try:
        async with container.database.session() as session:
            svc = IdentityService(session, clock=SystemClock(), settings=container.settings)
            user = await session.get(tenant.User, uid)
            with pytest.raises(IdentityError) as ei:
                await svc.set_ai_key(user, api_key="sk-1234567890", mode="server")
            assert ei.value.code == "NO_MASTER_KEY"
            assert "gen_secrets" in ei.value.message
    finally:
        container.settings.ai_key_secret = original


# ---------------------------------------------------------------- HTTP
@pytest.mark.asyncio
async def test_http_meeting_locked_until_key_saved(container, client, monkeypatch):
    _, token = await _register(container)
    hdr = {"Authorization": f"Bearer {token}"}

    # 没配 Key：会议室开不了
    r = await client.post("/api/v1/meeting/rooms", json={"title": "周会"}, headers=hdr)
    body = r.json()
    assert body["ok"] is False
    assert body["code"] == "MEETING_NOT_ENABLED"
    assert body["reason"] == "no_user_key"

    # 配好 Key（探活打桩，别真连外网）
    monkeypatch.setattr(user_ai, "probe", lambda **kw: _async((True, "ok", "连接正常")))
    r2 = await client.put(
        "/api/v1/auth/ai-key",
        json={
            "api_key": "sk-abcdefghijklmnop",
            "mode": "server",
            "base_url": "https://api.deepseek.com/v1",
            "model_name": "deepseek-chat",
        },
        headers=hdr,
    )
    assert r2.json()["ok"] is True
    assert "sk-abcdefghijklmnop" not in r2.text

    # 现在能开会议室了
    r3 = await client.post("/api/v1/meeting/rooms", json={"title": "周会"}, headers=hdr)
    assert r3.json()["ok"] is True, r3.text

    # /auth/me 也带 AI 状态，前端启动时一次拿到
    me = (await client.get("/api/v1/auth/me", headers=hdr)).json()
    assert me["ai"]["meeting_enabled"] is True
    assert me["ai"]["has_key"] is True


@pytest.mark.asyncio
async def test_http_ai_key_get_and_delete(container, client, monkeypatch):
    _, token = await _register(container, "bob")
    hdr = {"Authorization": f"Bearer {token}"}

    g0 = (await client.get("/api/v1/auth/ai-key", headers=hdr)).json()
    assert g0["ok"] is True
    assert g0["profile"]["mode"] == "off"
    assert g0["meeting_enabled"] is False

    monkeypatch.setattr(user_ai, "probe", lambda **kw: _async((True, "ok", "")))
    await client.put(
        "/api/v1/auth/ai-key",
        json={"api_key": "sk-abcdefghijklmnop", "mode": "local"},
        headers=hdr,
    )
    g1 = (await client.get("/api/v1/auth/ai-key", headers=hdr)).json()
    assert g1["profile"]["mode"] == "local"
    assert g1["profile"]["has_key"] is True

    d = (await client.delete("/api/v1/auth/ai-key", headers=hdr)).json()
    assert d["ok"] is True
    g2 = (await client.get("/api/v1/auth/ai-key", headers=hdr)).json()
    assert g2["profile"]["mode"] == "off"


# ---------------------------------------------------------------- 探活
@pytest.mark.asyncio
async def test_probe_handles_missing_params():
    ok, status, _ = await user_ai.probe(base_url="", api_key="sk-1")
    assert not ok and status == "no_endpoint"
    ok2, status2, _ = await user_ai.probe(base_url="https://x/v1", api_key="")
    assert not ok2 and status2 == "no_key"


def _async(value):
    async def _coro():
        return value

    return _coro()
