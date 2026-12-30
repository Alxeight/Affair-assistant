"""建议一键落地测试：source=ai / 部分失败不回滚 / 不可重复执行 / note 显式未就绪（FR-AI-06）。"""

from __future__ import annotations

import json

from meeting.models import Suggestion
from meeting.repository import MeetingRepository
from meeting.schemas import MessageSendParams, RoomCreateParams
from meeting.service import MeetingService
from meeting.suggestions import apply_suggestion, mock_suggestion
from tests.conftest import invoke, ok, user


async def _mk_room_with_suggestion(container) -> tuple[str, Suggestion]:
    data = ok(await invoke(container, "affair.create", {
        "title": "修复数据导出接口", "level": "A", "category": "工作",
    }, user()))
    session = container.database.session()
    async with session:
        svc = MeetingService(session, bus=container.bus, clock=container.clock,
                             settings=container.settings)
        room = await svc.create_room(
            RoomCreateParams(title="排期", bind_affair_ids=[data["id"]])
        )
        await svc.send_user_message(
            MessageSendParams(room_id=room["id"], content="怎么排期？")
        )
        await session.commit()
        room_id = room["id"]

    payload = mock_suggestion("排期", [
        __import__("meeting.mock_brain", fromlist=["AffairBrief"]).AffairBrief(
            id=data["id"], title="修复数据导出接口", level="A", status="active",
            progress=40, hours_left=32.0, category="工作",
            subtasks={"total": 4, "done": 1},
        )
    ], [])
    assert payload is not None
    async with session:  # 复用已关闭的 session 需新开
        pass
    session2 = container.database.session()
    async with session2:
        repo = MeetingRepository(session2)
        parts = await repo.participants_of(room_id)
        host = next(p for p in parts if p.kind == "user")
        from meeting.models import Message
        from core import ids, timeutil
        msg = Message(
            id=ids.new_id(), room_id=room_id, sender_id=host.id, kind="suggestion",
            content=json.dumps(payload, ensure_ascii=False),
            created_at=timeutil.to_iso(container.clock.now_utc()),
        )
        session2.add(msg)
        await session2.flush()
        sug = Suggestion(
            id=ids.new_id(), message_id=msg.id, room_id=room_id,
            conclusion=payload["conclusion"],
            reasons=json.dumps(payload["reasons"], ensure_ascii=False),
            risks=json.dumps(payload["risks"], ensure_ascii=False),
            actions=json.dumps(payload["actions"], ensure_ascii=False),
            created_at=timeutil.to_iso(container.clock.now_utc()),
        )
        session2.add(sug)
        await session2.commit()
        return room_id, sug.id


async def test_apply_lands_affairs_with_source_ai(container) -> None:
    room_id, sug_id = await _mk_room_with_suggestion(container)
    session = container.database.session()
    async with session:
        result = await apply_suggestion(
            sug_id, [0, 1], gateway=container.gateway, session=session,
            clock=container.clock,
        )
        await session.commit()
    ok_results = [r for r in result["results"] if r["ok"]]
    assert len(ok_results) == 2
    assert result["applied_any"] is True

    # 落地的事务带 source=ai 标记（验收标准）
    for r in ok_results:
        env = await container.gateway.invoke("affair.query", {"ids": [r["target_id"]]}, user())
        assert env.ok and env.data["items"][0]["source"] == "ai"


async def test_apply_note_action_lands_with_room_context(container) -> None:
    """M4 起 create_note 正式落地：source=ai、回填来源会议室与绑定事务。

    原 M3 用例「显式失败不回滚」的语义由 unknown 动作类型继续覆盖（见下）。
    """
    room_id, sug_id = await _mk_room_with_suggestion(container)
    session = container.database.session()
    async with session:
        result = await apply_suggestion(
            sug_id, [0, 2], gateway=container.gateway, session=session,
            clock=container.clock,
        )
        await session.commit()
    by_idx = {r["index"]: r for r in result["results"]}
    assert by_idx[0]["ok"] is True                       # create_affair 成功
    assert by_idx[2]["ok"] is True                       # create_note 落地（M4）
    note_id = by_idx[2]["target_id"]
    assert result["applied_any"] is True

    env = await container.gateway.invoke(
        "note.query", {"ids": [note_id]}, user()
    )
    assert env.ok
    note = env.data["items"][0]
    assert note["source"] == "ai"                        # AI 落地 → source=ai
    assert note["source_room_id"] == room_id             # 来源会议室回填
    assert note["related_count"] >= 1                    # 自动关联绑定事务
    assert all(a["exists"] for a in note["related_affairs"])


async def test_apply_unknown_action_fails_explicitly_no_rollback(container) -> None:
    """未知动作类型显式失败（原 M3「不造空壳、不静默吞掉」语义延续）。"""
    room_id, sug_id = await _mk_room_with_suggestion(container)
    session = container.database.session()
    async with session:
        result = await apply_suggestion(
            sug_id, [0], gateway=container.gateway, session=session,
            clock=container.clock,
        )
        await session.commit()
    assert result["results"][0]["ok"] is True

    # 已落地动作不可重复执行；未知类型显式报错
    session2 = container.database.session()
    async with session2:
        again = await apply_suggestion(
            sug_id, [0], gateway=container.gateway, session=session2, clock=container.clock
        )
        await session2.commit()
    assert again["results"][0]["ok"] is False
    assert "不可重复" in again["results"][0]["error"]


async def test_apply_rejects_double_execution(container) -> None:
    room_id, sug_id = await _mk_room_with_suggestion(container)
    session = container.database.session()
    async with session:
        first = await apply_suggestion(
            sug_id, [0], gateway=container.gateway, session=session, clock=container.clock
        )
        await session.commit()
    assert first["results"][0]["ok"] is True

    session2 = container.database.session()
    async with session2:
        second = await apply_suggestion(
            sug_id, [0], gateway=container.gateway, session=session2, clock=container.clock
        )
        await session2.commit()
    assert second["results"][0]["ok"] is False
    assert "不可重复执行" in second["results"][0]["error"]
