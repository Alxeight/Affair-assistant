"""meeting 数据层测试：人格卡种子 / 会议室 CRUD / 参与者 / 用户消息（FR-AI-02/03）。"""

from __future__ import annotations

import json

import pytest

from meeting.models import AiModel, Message, Participant, Room
from meeting.repository import MeetingRepository
from meeting.schemas import MessageSendParams, RoomCreateParams, RoomUpdateParams
from meeting.service import MeetingService


async def _svc(container) -> tuple[MeetingService, MeetingRepository]:
    session = container.database.session()
    svc = MeetingService(
        session, bus=container.bus, clock=container.clock, settings=container.settings
    )
    return svc, MeetingRepository(session)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_builtin_personas_seeded_idempotent(container) -> None:
    svc, repo = await _svc(container)
    async with svc.session:
        first = await svc.ensure_builtin_models()
        again = await svc.ensure_builtin_models()
        models = await repo.all_models()
    assert first == 5 and again == 0
    assert {m.role for m in models} == {
        "planner", "executor", "risk_officer", "recorder", "skeptic"
    }
    assert all(m.is_builtin == 1 for m in models)
    assert all(m.provider_type == "mock" for m in models)   # 默认 Provider
    # 密钥纪律：注册表无明文密钥列内容（api_key_ref 为空或变量名）
    assert all(not m.api_key_ref or "sk-" not in m.api_key_ref for m in models)


async def test_create_room_with_defaults(container) -> None:
    svc, repo = await _svc(container)
    async with svc.session:
        room = await svc.create_room(RoomCreateParams(title="导出接口怎么排期"))
        participants = await repo.participants_of(room["id"])
    assert room["mode"] == "free"
    assert room["status"] == "active"
    assert room["budget"] == container.settings.ai_room_token_budget
    kinds = {p.kind for p in participants}
    assert kinds == {"user", "ai"}
    host = [p for p in participants if p.kind == "user"]
    assert len(host) == 1 and host[0].role == "host"     # 有且仅有一个 host
    assert len(participants) == 6                         # host + 五张卡


async def test_create_room_rejects_unknown_role(container) -> None:
    svc, _ = await _svc(container)
    async with svc.session:
        with pytest.raises(Exception) as ei:
            await svc.create_room(RoomCreateParams(title="x", roles=["wizard"]))
    assert "不可用" in str(ei.value)


async def test_create_room_enforces_participant_cap(container) -> None:
    svc, _ = await _svc(container)
    container.settings.meeting_max_participants = 3
    async with svc.session:
        with pytest.raises(Exception) as ei:
            await svc.create_room(RoomCreateParams(title="x"))
    assert "上限" in str(ei.value)


async def test_send_user_message_and_list(container) -> None:
    svc, _ = await _svc(container)
    async with svc.session:
        room = await svc.create_room(RoomCreateParams(title="排期讨论"))
        sent = await svc.send_user_message(
            MessageSendParams(room_id=room["id"], content="这个导出接口的问题怎么排期？")
        )
        msgs = await svc.list_messages(room["id"])
    assert sent["kind"] == "text" and sent["sender_role"] == "host"
    assert sent["content"] == "这个导出接口的问题怎么排期？"
    assert [m["kind"] for m in msgs] == ["text"]
    assert msgs[0]["sender_role"] == "host"


async def test_update_room_mode_resets_round(container) -> None:
    svc, repo = await _svc(container)
    async with svc.session:
        room = await svc.create_room(RoomCreateParams(title="x"))
        db_room = await repo.get_room(room["id"])
        db_room.current_round = 3
        await svc.session.flush()
        updated = await svc.update_room(
            room["id"], RoomUpdateParams(mode="round_robin", round_limit=4)
        )
    assert updated["mode"] == "round_robin"
    assert updated["round_limit"] == 4
    assert updated["current_round"] == 0                 # 换模式重置轮次


async def test_delete_room_cascades_messages(container) -> None:
    svc, repo = await _svc(container)
    async with svc.session:
        room = await svc.create_room(RoomCreateParams(title="x"))
        await svc.send_user_message(MessageSendParams(room_id=room["id"], content="hi"))
        await svc.delete_room(room["id"])
        db_room = await repo.get_room(room["id"])
        msgs = await repo.list_messages(room["id"], include_deleted=True)
        parts = await repo.participants_of(room["id"])
    assert db_room.status == "deleted"
    assert all(m.deleted_at for m in msgs)               # 消息级联软删
    assert parts == []                                    # 参与者清除


async def test_set_participants_replace_roles(container) -> None:
    svc, _ = await _svc(container)
    async with svc.session:
        room = await svc.create_room(RoomCreateParams(title="x"))
        slim = await svc.set_participants(room["id"], roles=["planner", "skeptic"])
        ai_roles = [p["role"] for p in slim["participants"] if p["kind"] == "ai"]
    assert sorted(ai_roles) == ["planner", "skeptic"]
