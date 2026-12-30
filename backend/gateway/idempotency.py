"""幂等存储（FR-CORE-04 第③段）。

与原型的关键差异：这里**落 SQLite**，不是内存 Map。
原因：幂等键存在的意义就是"客户端重试时不产生第二次副作用"，
而最需要它的场景恰好是"服务崩了、客户端重试" —— 内存实现正好在那一刻失效。

策略：只缓存**写工具的成功结果**。读操作缓存会返回陈旧数据；
失败结果缓存会阻止用户修正后重试。
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import ids, timeutil
from core.logging import get_logger
from core.models import IdempotencyRecord


class IdempotencyStore:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        ttl_hours: int = 24,
        clock: timeutil.Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._ttl = timedelta(hours=ttl_hours)
        self._clock = clock or timeutil.SystemClock()
        self.log = get_logger("gateway.idempotency")

    async def get(self, request_id: str) -> dict[str, Any] | None:
        if not request_id:
            return None
        async with self._session_factory() as session:
            stmt = select(IdempotencyRecord).where(IdempotencyRecord.request_id == request_id)
            record = (await session.execute(stmt)).scalar_one_or_none()
        if record is None:
            return None
        if record.expires_at <= timeutil.to_iso(self._clock.now_utc()):
            return None
        try:
            return json.loads(record.result_json)
        except json.JSONDecodeError:  # pragma: no cover - 数据损坏兜底
            self.log.warn("idempotency.corrupted", request_id=request_id)
            return None

    async def put(self, request_id: str, *, tool: str, actor_id: str, result: dict[str, Any]) -> None:
        if not request_id:
            return
        now = self._clock.now_utc()
        async with self._session_factory() as session:
            session.add(
                IdempotencyRecord(
                    request_id=request_id,
                    tool=tool,
                    actor_id=actor_id,
                    result_json=json.dumps(result, ensure_ascii=False, default=str),
                    created_at=timeutil.to_iso(now),
                    expires_at=timeutil.to_iso(now + self._ttl),
                )
            )
            try:
                await session.commit()
            except Exception:  # 主键冲突 = 并发重复请求，先到者为准
                await session.rollback()

    async def purge_expired(self) -> int:
        now_iso = timeutil.to_iso(self._clock.now_utc())
        async with self._session_factory() as session:
            result = await session.execute(
                delete(IdempotencyRecord).where(IdempotencyRecord.expires_at <= now_iso)
            )
            await session.commit()
        return int(result.rowcount or 0)

    async def count(self) -> int:
        async with self._session_factory() as session:
            result = await session.execute(select(IdempotencyRecord.request_id))
            return len(result.all())


def new_request_id() -> str:
    return ids.new_prefixed("req")
