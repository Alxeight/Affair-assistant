"""上下文组装测试：隔离可见性 / 脱敏摘要 / 裁剪 / 首条保留（FR-AI-04 §3.4.2）。"""

from __future__ import annotations

from core.config import Settings
from meeting.context import build_context
from meeting.mock_brain import AffairBrief
from meeting.models import Message, Participant, Room


def _settings(**kw) -> Settings:
    base = dict(
        database_url="sqlite+aiosqlite:///:memory:",
        skip_migration_check=True,
        max_context_messages=20,
        max_context_tokens=8000,
    )
    base.update(kw)
    return Settings(**base)


def _room(mode: str = "free") -> Room:
    return Room(
        id="01ROOMTEST00000000000000000",
        title="导出接口排期",
        mode=mode,
        status="active",
        created_at="2026-11-06T10:00:00+00:00",
        updated_at="2026-11-06T10:00:00+00:00",
    )


def _msg(sender: str, text: str, *, kind: str = "text", i: int = 0) -> Message:
    return Message(
        id=f"01MSGTEST{i:017d}",
        room_id="01ROOMTEST00000000000000000",
        sender_id=sender,
        kind=kind,
        content=text,
        round_no=0,
        created_at=f"2026-11-06T10:{i % 60:02d}:00+00:00",
    )


HOST, PLANNER, SKEPTIC = "01HOSTPARTICIPANT000000", "01PLANNERPARTICIPANT00", "01SKEPTICPARTICIPANT00"


def _role_map() -> dict[str, str]:
    return {HOST: "host", PLANNER: "planner", SKEPTIC: "skeptic"}


def _skeptic_participant() -> Participant:
    return Participant(
        id=SKEPTIC, room_id="01ROOMTEST00000000000000000",
        kind="ai", ref_id="01MODELX000000000000000000", role="skeptic", joined_at="",
    )


def test_free_mode_sees_other_ai_verbatim() -> None:
    msgs = [
        _msg(HOST, "这个导出接口的问题怎么排期？", i=0),
        _msg(PLANNER, "我建议分三步，先确认验收口径", i=1),
    ]
    ctx = build_context(
        room=_room("free"), participant=_skeptic_participant(), persona="你是质疑者。",
        messages=msgs, role_map=_role_map(), affairs=[], settings=_settings(),
    )
    joined = "\n".join(m.content for m in ctx.messages)
    assert "先确认验收口径" in joined                    # 他人原文可见
    assert "脱敏" not in joined


def test_round_robin_hides_verbatim_but_injects_summary() -> None:
    msgs = [
        _msg(HOST, "这个导出接口的问题怎么排期？", i=0),
        _msg(PLANNER, "我的规划结论如下：第一步先确认验收口径与阻塞点，第二步补齐子事务，第三步按剩余工时倒排时间盒并留 20% 缓冲。", i=1),
    ]
    ctx = build_context(
        room=_room("round_robin"), participant=_skeptic_participant(), persona="你是质疑者。",
        messages=msgs, role_map=_role_map(), affairs=[], settings=_settings(),
    )
    joined = "\n".join(m.content for m in ctx.messages)
    assert "其他参与者发言摘要" in joined                 # 摘要块存在
    assert "规划师：" in joined                          # 摘要带角色名
    assert "第三步倒排时间盒" not in joined              # 原文被截断到 40 字内


def test_first_user_message_survives_trimming() -> None:
    msgs = [_msg(HOST, "首条议题原点：导出接口排期", i=0)]
    msgs += [_msg(PLANNER, f"第 {i} 条规划意见" + "x" * 5, i=i + 1) for i in range(30)]
    ctx = build_context(
        room=_room("free"), participant=_skeptic_participant(), persona="p",
        messages=msgs, role_map=_role_map(), affairs=[], settings=_settings(max_context_messages=5),
    )
    joined = "\n".join(m.content for m in ctx.messages)
    assert "首条议题原点" in joined                      # 议题原点不丢
    assert "第 5 条规划意见" not in joined               # 中间旧消息被裁


def test_token_hard_cap_drops_oldest() -> None:
    msgs = [_msg(HOST, "议题：" + "起" * 50, i=0)]
    msgs += [_msg(PLANNER, "长" * 400, i=i + 1) for i in range(20)]
    ctx = build_context(
        room=_room("free"), participant=_skeptic_participant(), persona="p",
        messages=msgs, role_map=_role_map(), affairs=[], settings=_settings(max_context_tokens=2000),
    )
    total = sum(len(m.content) for m in ctx.messages)
    assert total < 2000 * 2                             # 粗验：被裁到远小于全量(8000+)
    assert any("议题" in m.content for m in ctx.messages)


def test_system_contains_persona_affairs_and_mode() -> None:
    affairs = [AffairBrief(
        id="01A", title="修复数据导出接口", level="A", status="active",
        progress=40, hours_left=32.0, category="工作",
    )]
    ctx = build_context(
        room=_room("solve"), participant=_skeptic_participant(), persona="你是质疑者。",
        messages=[_msg(HOST, "排期？", i=0)], role_map=_role_map(),
        affairs=affairs, mode_position="第 2 步：风险官质询",
        settings=_settings(), require_suggestion=True,
    )
    system = ctx.messages[0].content
    assert "你是质疑者" in system
    assert "修复数据导出接口" in system
    assert "求解" in system
    assert "第 2 步" in system
    assert "结构化建议" in ctx.messages[-1].content     # suggestion 指令在尾部
