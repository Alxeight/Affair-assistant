"""EventBus（FR-CORE-02）。

四条硬约束（都有对应单测）：
1. 单个 handler 抛异常，不影响其他 handler，也不回滚主业务；
2. 所有事件写 event_logs 表（1s 窗口批量刷盘），支持回溯；
3. 同一事件名的 handler 按注册顺序串行执行；
4. payload 禁止超过 8KB —— 传 ID，让订阅方自己查。

另有两条 M0 补充的工程约束：
5. 事件必须在**事务 commit 成功之后**才投递（用 buffer() 收集），否则回滚后会产生幽灵事件；
6. 禁止 handler 内再 publish 同名事件形成环。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import event_names, ids, timeutil, trace
from .logging import get_logger
from .models import EventLog

MAX_PAYLOAD_BYTES = 8 * 1024


@dataclass(slots=True)
class Event:
    event: str
    payload: dict[str, Any]
    event_uuid: str = field(default_factory=ids.new_id)
    trace_id: str = field(default_factory=trace.get_trace_id)
    created_at: str = field(default_factory=lambda: timeutil.to_iso(timeutil.now_utc()))


Handler = Callable[[dict[str, Any]], Any]


@dataclass(slots=True)
class _Registration:
    name: str
    handler: Handler
    failed: int = 0


class EventBus:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        persist: bool = True,
        flush_window: float = 1.0,
    ) -> None:
        self._handlers: dict[str, list[_Registration]] = {}
        self._session_factory = session_factory
        self._persist = persist and session_factory is not None
        self._flush_window = flush_window
        self._pending: list[Event] = []
        self._tasks: set[asyncio.Task[Any]] = set()
        self._flusher: asyncio.Task[Any] | None = None
        self._buffer: ContextVar[list[Event] | None] = ContextVar(f"event_buffer_{id(self)}", default=None)
        self._dispatching: ContextVar[frozenset[str]] = ContextVar(
            f"event_dispatching_{id(self)}", default=frozenset()
        )
        self.log = get_logger("core.events")

    # ---------------- 订阅 ----------------
    def subscribe(self, event: str, handler: Handler, *, name: str | None = None) -> None:
        reg = _Registration(name=name or getattr(handler, "__name__", "handler"), handler=handler)
        self._handlers.setdefault(event, []).append(reg)

    def unsubscribe(self, event: str, name: str) -> None:
        self._handlers[event] = [r for r in self._handlers.get(event, []) if r.name != name]

    def handler_names(self, event: str) -> list[str]:
        return [r.name for r in self._handlers.get(event, [])]

    # ---------------- 发布 ----------------
    def publish(
        self,
        event: str,
        payload: dict[str, Any],
        *,
        trace_id: str | None = None,
        sync: bool = False,
    ) -> None:
        if len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"事件 payload 超过 8KB：{event}（请改为只传 ID）")

        if event in self._dispatching.get():
            self.log.warn("event.recursion_dropped", event=event)
            return

        evt = Event(event=event, payload=payload, trace_id=trace_id or trace.get_trace_id())

        buffer = self._buffer.get()
        if buffer is not None:
            buffer.append(evt)      # 等事务提交后再放行
            return

        self._release([evt], sync=sync)

    @contextmanager
    def buffer(self) -> Iterator[list[Event]]:
        """收集事件，commit 成功后由调用方 flush —— 防止幽灵事件。"""
        bucket: list[Event] = []
        token = self._buffer.set(bucket)
        try:
            yield bucket
        finally:
            self._buffer.reset(token)

    async def flush(self, events: list[Event]) -> None:
        """commit 成功后调用：落库 + 投递。"""
        if not events:
            return
        self._release(events, sync=False)

    def _release(self, events: list[Event], *, sync: bool) -> None:
        if self._persist:
            self._pending.extend(events)
        for evt in events:
            if sync:
                self._run_sync(evt)
            else:
                task = asyncio.create_task(self._dispatch(evt))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    def _run_sync(self, evt: Event) -> None:
        """同步场景：普通函数立即执行，协程 handler 交给事件循环。"""
        for reg in self._handlers.get(evt.event, []):
            try:
                result = reg.handler(evt.payload)
                if asyncio.iscoroutine(result):
                    task = asyncio.create_task(result)
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            except Exception as exc:  # noqa: BLE001 - 隔离是设计目标
                reg.failed += 1
                self.log.error(
                    "event.handler_failed",
                    event=evt.event,
                    handler=reg.name,
                    error=str(exc),
                )

    async def _dispatch(self, evt: Event) -> None:
        token = self._dispatching.set(self._dispatching.get() | {evt.event})
        try:
            for reg in list(self._handlers.get(evt.event, [])):
                try:
                    result = reg.handler(evt.payload)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as exc:  # noqa: BLE001
                    reg.failed += 1
                    self.log.error(
                        "event.handler_failed",
                        event=evt.event,
                        handler=reg.name,
                        error=str(exc),
                    )
        finally:
            self._dispatching.reset(token)

    async def drain(self) -> None:
        """等待已投递的 handler 全部执行完（测试与优雅关闭用）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def flush_pending(self) -> None:
        """立即把待刷盘事件写入 event_logs（不等 1s 窗口）。"""
        await self._flush_once()

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        if self._persist and self._flusher is None:
            self._flusher = asyncio.create_task(self._flush_loop())

    async def stop(self) -> None:
        if self._flusher:
            self._flusher.cancel()
            try:
                await self._flusher
            except asyncio.CancelledError:
                pass
            self._flusher = None
        await self.drain()
        await self._flush_once()

    async def _flush_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._flush_window)
                await self._flush_once()
        except asyncio.CancelledError:  # pragma: no cover - 正常退出路径
            raise

    async def _flush_once(self) -> None:
        if not self._pending or not self._session_factory:
            return
        batch, self._pending = self._pending, []
        try:
            async with self._session_factory() as session:
                session.add_all(
                    [
                        EventLog(
                            id=ids.new_id(),
                            event_uuid=e.event_uuid,
                            event=e.event,
                            payload=json.dumps(e.payload, ensure_ascii=False, default=str),
                            trace_id=e.trace_id,
                            created_at=e.created_at,
                        )
                        for e in batch
                    ]
                )
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - 日志失败不得影响主流程
            self.log.error("event.persist_failed", error=str(exc), count=len(batch))

    # ---------------- 工具 ----------------
    async def recent(self, limit: int = 50, event: str | None = None) -> list[dict[str, Any]]:
        """只读查询事件日志（供自检工具使用）。"""
        if not self._session_factory:
            return []
        from sqlalchemy import select

        stmt = select(EventLog).order_by(EventLog.created_at.desc()).limit(max(1, min(limit, 200)))
        if event:
            stmt = stmt.where(EventLog.event == event)
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [
            {
                "event": r.event,
                "event_uuid": r.event_uuid,
                "payload": json.loads(r.payload or "{}"),
                "trace_id": r.trace_id,
                "created_at": r.created_at,
            }
            for r in rows
        ]


def now_iso() -> str:
    return timeutil.to_iso(datetime.now().astimezone())


__all__ = ["EventBus", "Event", "event_names", "now_iso"]
