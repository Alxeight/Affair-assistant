"""EventBus（FR-CORE-02）。

四条必测：handler 异常隔离、按注册顺序串行、持久化、payload 上限。
外加 M0 补充的两条：commit 前不得投递（buffer）、禁止同名事件递归。
"""

from __future__ import annotations

import asyncio

import pytest

from app import Container
from core import event_names
from core.events import EventBus
from gateway.schemas import Actor


def user(actor_id: str = "user") -> Actor:
    return Actor(type="user", id=actor_id)


async def test_handler_receives_event(container: Container) -> None:
    received: list[dict] = []
    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, lambda p: received.append(p), name="t1")

    created = await container.gateway.invoke("demo.create", {"title": "事件样本"}, user())
    await container.bus.drain()

    assert len(received) == 1
    assert received[0]["record_id"] == created.data["id"]


async def test_handler_exception_does_not_break_business(container: Container) -> None:
    seen: list[str] = []

    def boom(_: dict) -> None:
        raise RuntimeError("handler 故意失败")

    async def ok_handler(payload: dict) -> None:
        seen.append(payload["record_id"])

    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, boom, name="bad")
    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, ok_handler, name="good")

    env = await container.gateway.invoke("demo.create", {"title": "隔离验证"}, user())
    await container.bus.drain()

    assert env.ok is True                     # 主流程不受影响
    assert seen                            # 其他 handler 正常执行


async def test_handlers_run_in_registration_order(container: Container) -> None:
    order: list[str] = []
    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, lambda p: order.append("a"), name="a")
    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, lambda p: order.append("b"), name="b")

    await container.gateway.invoke("demo.create", {"title": "顺序"}, user())
    await container.bus.drain()

    assert order == ["a", "b"]


async def test_events_persisted_to_log(container: Container) -> None:
    await container.gateway.invoke("demo.create", {"title": "落库"}, user())
    await container.bus.drain()
    await container.bus.flush_pending()

    rows = await container.bus.recent(20, event=event_names.SELFCHECK_RECORD_CREATED)
    assert rows
    assert rows[0]["payload"]["title"] == "落库"
    assert rows[0]["trace_id"]


async def test_buffered_events_dropped_when_not_flushed() -> None:
    """commit 失败时事件必须一起消失，否则就是幽灵事件。"""
    bus = EventBus(persist=False)
    received: list[dict] = []
    bus.subscribe("demo.x", lambda p: received.append(p), name="probe")

    with bus.buffer() as pending:
        bus.publish("demo.x", {"v": 1})
        assert len(pending) == 1
        # 模拟事务回滚：不调用 flush

    await bus.drain()
    assert received == []


async def test_payload_over_8kb_rejected() -> None:
    bus = EventBus(persist=False)
    with pytest.raises(ValueError):
        bus.publish("demo.x", {"blob": "x" * 9000})


async def test_recursion_guard() -> None:
    bus = EventBus(persist=False)
    hits: list[int] = []

    def handler(_: dict) -> None:
        hits.append(1)
        bus.publish("demo.loop", {"again": True})   # 应被丢弃

    bus.subscribe("demo.loop", handler, name="loop")
    bus.publish("demo.loop", {})
    await bus.drain()

    assert len(hits) == 1


async def test_unsubscribe(container: Container) -> None:
    hits: list[dict] = []
    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, lambda p: hits.append(p), name="tmp")
    container.bus.unsubscribe(event_names.SELFCHECK_RECORD_CREATED, "tmp")

    await container.gateway.invoke("demo.create", {"title": "退订"}, user())
    await container.bus.drain()

    assert hits == []
    assert "tmp" not in container.bus.handler_names(event_names.SELFCHECK_RECORD_CREATED)


async def test_publish_is_async_by_default(container: Container) -> None:
    """默认不阻塞调用方：publish 返回时 handler 可能还没跑完。"""
    gate = asyncio.Event()
    done: list[bool] = []

    async def slow(_: dict) -> None:
        await gate.wait()
        done.append(True)

    container.bus.subscribe(event_names.SELFCHECK_RECORD_CREATED, slow, name="slow")
    await container.gateway.invoke("demo.create", {"title": "异步"}, user())
    assert done == []        # 尚未完成
    gate.set()
    await container.bus.drain()
    assert done == [True]
