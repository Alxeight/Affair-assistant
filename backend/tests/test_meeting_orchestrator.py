"""编排器测试：四模式 / 工具调用入流 / 空库铁律 / 没电降级 / 预算 / 去重（FR-AI-04/05/06/08）。"""

from __future__ import annotations

import json

import pytest

from meeting.orchestrator import Orchestrator, _DEDUP
from meeting.repository import MeetingRepository
from meeting.schemas import MessageSendParams, RoomCreateParams
from meeting.service import MeetingService
from tests.conftest import invoke, ok, user


async def _mk_room(container, *, bind: list[str] | None = None, **kw) -> str:
    session = container.database.session()
    async with session:
        svc = MeetingService(session, bus=container.bus, clock=container.clock,
                             settings=container.settings)
        room = await svc.create_room(
            RoomCreateParams(title="导出接口排期", bind_affair_ids=bind, **kw)
        )
        await svc.send_user_message(
            MessageSendParams(room_id=room["id"], content="这个导出接口的问题怎么排期？")
        )
        await session.commit()
        return room["id"]


async def _mk_affair(container, title="修复数据导出接口", **kw) -> str:
    data = ok(await invoke(container, "affair.create", {"title": title, **kw}, user()))
    return data["id"]


async def _turn(container, room_id: str, **kw) -> list[dict]:
    _DEDUP.clear()
    events: list[dict] = []
    session = container.database.session()
    async with session:
        orch = Orchestrator(
            session, bus=container.bus, clock=container.clock,
            settings=container.settings, gateway=container.gateway,
            retry_backoff_base=0,
        )
        async for ev in orch.run_turn(room_id, **kw):
            events.append(ev)
        await session.commit()
    return events


def _texts(events) -> list[str]:
    return [
        e["data"]["content"] for e in events
        if e["event"] == "message" and e["data"]["kind"] == "text"
    ]


def _roles(events) -> list[str]:
    return [
        e["data"]["sender_role"] for e in events
        if e["event"] == "message" and e["data"]["kind"] == "text"
    ]


# ---------------------------------------------------------------- free
async def test_free_turn_with_tool_messages(container) -> None:
    aid = await _mk_affair(container, level="A", category="工作")
    room_id = await _mk_room(container, bind=[aid])
    events = await _turn(container, room_id)
    kinds = [e["data"]["kind"] for e in events if e["event"] == "message"]
    assert "tool_call" in kinds and "tool_result" in kinds    # 工具调用入流（§3.4.3）
    texts = _texts(events)
    assert texts, "free 模式至少一名 AI 发言"
    assert any("修复数据导出接口" in t for t in texts)        # 引用真实标题
    assert events[-1]["event"] == "done"


async def test_free_empty_db_admits_no_data(container) -> None:
    """铁律（经编排层）：空库时 AI 必须承认未查询到，不编造。"""
    room_id = await _mk_room(container)
    events = await _turn(container, room_id)
    texts = _texts(events)
    assert texts
    assert any("未查询到相关事务" in t for t in texts)
    assert all("修复" not in t or "未查询到" in t for t in texts)


async def test_dedup_window_rejects_repeat(container) -> None:
    room_id = await _mk_room(container)
    _DEDUP.clear()
    events: list[dict] = []
    session = container.database.session()
    async with session:
        orch = Orchestrator(session, bus=container.bus, clock=container.clock,
                            settings=container.settings, gateway=container.gateway)
        async for ev in orch.run_turn(room_id):
            events.append(ev)
        await session.commit()
    # 同一末条用户消息 5 秒内再跑：拒绝且不产生新计费
    assert not any(e["event"] == "error" for e in events)
    session2 = container.database.session()
    async with session2:
        orch2 = Orchestrator(session2, bus=container.bus, clock=container.clock,
                             settings=container.settings, gateway=container.gateway)
        events2 = [ev async for ev in orch2.run_turn(room_id)]
        await session2.commit()
    assert any(
        e["event"] == "error" and "频繁" in e["data"]["message"] for e in events2
    )


# ---------------------------------------------------------------- 四模式
async def test_round_robin_all_speak_once(container) -> None:
    aid = await _mk_affair(container, "某事务")
    room_id = await _mk_room(container, bind=[aid], mode="round_robin", round_limit=3)
    events = await _turn(container, room_id)
    roles = _roles(events)
    assert sorted(roles) == ["executor", "planner", "recorder", "risk_officer", "skeptic"]
    # 每人恰好一次
    assert len(roles) == len(set(roles)) == 5


async def test_round_robin_hits_limit(container) -> None:
    aid = await _mk_affair(container, "某事务")
    room_id = await _mk_room(container, bind=[aid], mode="round_robin", round_limit=1)
    await _turn(container, room_id)                      # 第 1 轮（达到上限 1）
    session = container.database.session()
    async with session:
        repo = MeetingRepository(session)
        room = await repo.get_room(room_id)
        assert room.current_round == 1
        await session.commit()
    events = await _turn(container, room_id)             # 第 2 次应被拦
    sys_msgs = [e["data"]["content"] for e in events if e["data"].get("kind") == "system"]
    assert any("轮次上限" in m for m in sys_msgs)
    assert not _texts(events)                            # 无 AI 发言


async def test_solve_five_steps_in_order(container) -> None:
    aid = await _mk_affair(container, "某事务")
    room_id = await _mk_room(container, bind=[aid], mode="solve")
    events = await _turn(container, room_id)
    roles = _roles(events)
    assert roles == ["planner", "risk_officer", "planner", "executor", "recorder"]


async def test_debate_pro_con_summary(container) -> None:
    aid = await _mk_affair(container, "某事务")
    room_id = await _mk_room(container, bind=[aid], mode="debate")
    events = await _turn(container, room_id)
    assert _roles(events) == ["planner", "skeptic", "recorder"]


# ---------------------------------------------------------------- 建议
async def test_suggestion_emitted_with_actions(container) -> None:
    aid = await _mk_affair(container, level="A", category="工作")
    room_id = await _mk_room(container, bind=[aid])
    events = await _turn(container, room_id, require_suggestion=True)
    sug_events = [e for e in events if e["data"].get("kind") == "suggestion"]
    assert sug_events
    payload = sug_events[0]["data"]["content"]
    assert payload["conclusion"]
    assert isinstance(payload["reasons"], list) and payload["reasons"]
    types = [a["type"] for a in payload["actions"]]
    assert types.count("create_affair") == 2 and "create_note" in types


async def test_suggestion_skipped_on_empty_db(container) -> None:
    room_id = await _mk_room(container)
    events = await _turn(container, room_id, require_suggestion=True)
    assert not [e for e in events if e["data"].get("kind") == "suggestion"]
    sys_msgs = [e["data"]["content"] for e in events if e["data"].get("kind") == "system"]
    assert any("未查询到相关事务" in m for m in sys_msgs)


# ---------------------------------------------------------------- 降级与预算
async def test_powerless_falls_back_to_mock(container) -> None:
    """没电检测：云端无 KEY → 系统提示「智能体没电了」+ 本地模拟继续。"""
    aid = await _mk_affair(container, "某事务")
    container.settings.ai_api_key = ""                    # 没电：无 KEY
    container.settings.ai_base_url = "https://api.invalid/v1"
    room_id = await _mk_room(container, bind=[aid])
    session = container.database.session()
    async with session:                                   # planner 切云端
        repo = MeetingRepository(session)
        for m in await repo.all_models():
            m.provider_type = "openai_compatible"
        await session.commit()
    events = await _turn(container, room_id)
    sys_msgs = [e["data"]["content"] for e in events if e["data"].get("kind") == "system"]
    assert any("智能体没电了" in m for m in sys_msgs)
    assert any("本地模拟" in m for m in sys_msgs)
    assert _texts(events)                                 # 讨论不中断
    # 账本标记 fallback
    session2 = container.database.session()
    async with session2:
        repo = MeetingRepository(session2)
        logs = await repo.usage_of_room(room_id)
        assert any(l.fallback_used for l in logs)
        await session2.commit()


async def test_budget_exhausted_forces_mock(container) -> None:
    aid = await _mk_affair(container, "某事务")
    room_id = await _mk_room(container, bind=[aid])
    session = container.database.session()
    async with session:
        repo = MeetingRepository(session)
        room = await repo.get_room(room_id)
        room.token_used = container.settings.ai_room_token_budget + 1   # 已打满
        await session.commit()
    events = await _turn(container, room_id)
    sys_msgs = [e["data"]["content"] for e in events if e["data"].get("kind") == "system"]
    assert any("预算" in m for m in sys_msgs)
    assert _texts(events)                                 # 强制 mock，仍能发言


# ---------------------------------------------------------------- 网关审计
async def test_ai_query_audited_via_gateway(container) -> None:
    """FR-AI-05 验收：AI 的数据访问全部经网关，审计可查。"""
    aid = await _mk_affair(container, "审计目标事务")
    room_id = await _mk_room(container, bind=[aid])
    await _turn(container, room_id)
    session = container.database.session()
    async with session:
        repo = MeetingRepository(session)
        msgs = await repo.list_messages(room_id)
        tool_calls = [m for m in msgs if m.kind == "tool_call"]
        assert tool_calls
        assert json.loads(tool_calls[0].content)["tool"] == "affair.query"
        await session.commit()
    # 网关审计表有 AI 记录
    import sqlite3
    db_path = container.settings.database_url.replace("sqlite+aiosqlite:///", "")
    con = sqlite3.connect(db_path)
    rows = con.execute(
        "select count(*) from tool_audit_logs where tool='affair.query' and actor_type='ai'"
    ).fetchone()[0]
    con.close()
    assert rows >= 1
