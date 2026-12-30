"""FR-AI-07 会议纪要归档联调（meeting → notes 承接）。

- 纪要草稿生成（不落库铁律）；
- 落库后 source='meeting'、source_room_id 回填、自动关联会议室绑定事务；
- 会议室删除后纪要保留；
- note.query 按 source_room_id 支持「已纪要」角标。
"""

from __future__ import annotations

import json

from meeting.schemas import MessageSendParams, RoomCreateParams
from meeting.service import MeetingService
from tests.conftest import invoke, ok, user


async def _mk_room(container, *, with_messages: bool = True, bind: list[str] | None = None):
    affairs = bind or []
    if not affairs:
        data = ok(await invoke(container, "affair.create", {"title": "审计事项"}, user()))
        affairs = [data["id"]]
    session = container.database.session()
    async with session:
        svc = MeetingService(session, bus=container.bus, clock=container.clock,
                             settings=container.settings)
        room = await svc.create_room(RoomCreateParams(title="排期讨论", bind_affair_ids=affairs))
        if with_messages:
            await svc.send_user_message(
                MessageSendParams(room_id=room["id"], content="怎么安排这两周？")
            )
        await session.commit()
        return room


async def test_minutes_draft_generated_not_persisted(container, client):
    room = await _mk_room(container)
    resp = await client.get(f"/api/v1/meeting/rooms/{room['id']}/minutes/draft")
    body = resp.json()
    assert body["ok"] is True
    draft = body["draft"]
    assert draft["title"] == f"排期讨论 · 纪要 · " + draft["title"][-10:]
    assert "## 结论" in draft["content"] and "## 待办" in draft["content"]
    assert draft["related_affair_ids"]  # 绑定事务自动携带
    assert draft["message_count"] >= 1

    # 草稿未落库：笔记库中无 meeting 来源笔记（AI 生成不自动落库铁律）
    listing = ok(await invoke(container, "note.query", {"source": ["meeting"]}, user()))
    assert listing["total"] == 0


async def test_minutes_archive_flow_source_and_autolink(container, client):
    room = await _mk_room(container)
    draft = (await client.get(f"/api/v1/meeting/rooms/{room['id']}/minutes/draft")).json()["draft"]

    # 用户显式保存（编辑器保存动作等价）
    note = ok(await invoke(container, "note.create", {
        "title": draft["title"], "content": draft["content"],
        "source_room_id": room["id"],
        "related_affair_ids": draft["related_affair_ids"],
    }, user()))
    assert note["source"] == "meeting"
    assert note["source_room_id"] == room["id"]
    assert note["related_count"] == 1

    # 「已纪要」角标：按来源会议室过滤
    by_room = ok(await invoke(container, "note.query", {
        "source_room_id": room["id"], "source": ["meeting"],
    }, user()))
    assert by_room["total"] == 1
    assert by_room["items"][0]["id"] == note["id"]


async def test_minutes_survive_room_deletion(container, client):
    room = await _mk_room(container)
    draft = (await client.get(f"/api/v1/meeting/rooms/{room['id']}/minutes/draft")).json()["draft"]
    note = ok(await invoke(container, "note.create", {
        "title": draft["title"], "source_room_id": room["id"],
    }, user()))

    # 删除会议室
    session = container.database.session()
    async with session:
        svc = MeetingService(session, bus=container.bus, clock=container.clock,
                             settings=container.settings)
        await svc.delete_room(room["id"])
        await session.commit()

    # 纪要保留，source_room_id 保留（UI 显示「来源会议室已删除」）
    detail = ok(await invoke(container, "note.query", {"ids": [note["id"]]}, user()))
    assert detail["total"] == 1
    assert detail["items"][0]["source_room_id"] == room["id"]
    assert detail["items"][0]["status"] == "active"


async def test_suggestion_note_inherits_room_affairs(container):
    """会议室建议的 create_note 落地：自动关联绑定事务（meeting_landing 已覆盖主流程）。"""
    from meeting.mock_brain import AffairBrief
    from meeting.suggestions import apply_suggestion, mock_suggestion
    from core import ids, timeutil
    from meeting.models import Message, Suggestion
    from meeting.repository import MeetingRepository

    affair = ok(await invoke(container, "affair.create", {"title": "建议关联源"}, user()))
    room = await _mk_room(container, bind=[affair["id"]])

    payload = mock_suggestion("排期", [
        AffairBrief(id=affair["id"], title="建议关联源", level="B", status="active",
                    progress=10, hours_left=24.0, category="工作",
                    subtasks={"total": 1, "done": 0}),
    ], [])
    assert payload is not None
    session = container.database.session()
    async with session:
        repo = MeetingRepository(session)
        host = next(p for p in await repo.participants_of(room["id"]) if p.kind == "user")
        msg = Message(
            id=ids.new_id(), room_id=room["id"], sender_id=host.id, kind="suggestion",
            content=json.dumps(payload, ensure_ascii=False),
            created_at=timeutil.to_iso(container.clock.now_utc()),
        )
        session.add(msg)
        await session.flush()
        sug = Suggestion(
            id=ids.new_id(), message_id=msg.id, room_id=room["id"],
            conclusion=payload["conclusion"],
            reasons=json.dumps(payload["reasons"], ensure_ascii=False),
            risks=json.dumps(payload["risks"], ensure_ascii=False),
            actions=json.dumps(payload["actions"], ensure_ascii=False),
            created_at=timeutil.to_iso(container.clock.now_utc()),
        )
        session.add(sug)
        await session.commit()
        sug_id = sug.id

    # 只落地 create_note 动作（index=2）
    session2 = container.database.session()
    async with session2:
        result = await apply_suggestion(
            sug_id, [2], gateway=container.gateway, session=session2,
            clock=container.clock,
        )
        await session2.commit()
    assert result["results"][0]["ok"] is True
    note_id = result["results"][0]["target_id"]

    detail = ok(await invoke(container, "note.query", {"ids": [note_id]}, user()))
    note = detail["items"][0]
    assert note["source"] == "ai"
    assert note["source_room_id"] == room["id"]
    linked = [r["affair_id"] for r in note["related_affairs"]]
    assert affair["id"] in linked  # 会议室绑定事务自动带过来
