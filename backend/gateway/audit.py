"""审计落库（FR-CORE-04 第⑤段）。

三条铁律：
1. 即使调用失败也要记；
2. params 只存 sha256 前 16 位，不存明文（避免密钥/隐私进库）；
3. 审计写失败不得影响主流程（只记 ERROR 日志）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import ids, timeutil
from core.logging import get_logger
from core.models import ToolAuditLog


def params_hash(params: dict[str, Any] | None) -> str:
    payload = json.dumps(params or {}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class AuditLog:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], clock: timeutil.Clock | None = None) -> None:
        self._session_factory = session_factory
        self._clock = clock or timeutil.SystemClock()
        self.log = get_logger("gateway.audit")

    async def record(
        self,
        *,
        request_id: str,
        actor_type: str,
        actor_id: str,
        tool: str,
        params: dict[str, Any] | None,
        result_code: str,
        fields: list[str] | None = None,
        affected: int = 0,
        elapsed_ms: int = 0,
        user_id: str = "",
        params_preview: str | None = None,
    ) -> None:
        row = ToolAuditLog(
            id=ids.new_id(),
            request_id=request_id,
            actor_type=actor_type,
            actor_id=actor_id,
            user_id=user_id,
            tool=tool,
            params_hash=params_hash(params),
            params_preview=params_preview,
            result_code=result_code,
            fields=json.dumps(fields, ensure_ascii=False) if fields else None,
            affected=affected,
            elapsed_ms=elapsed_ms,
            created_at=timeutil.to_iso(self._clock.now_utc()),
        )
        try:
            async with self._session_factory() as session:
                session.add(row)
                await session.commit()
        except Exception as exc:  # noqa: BLE001
            self.log.error("audit.write_failed", tool=tool, error=str(exc))

    async def recent(self, limit: int = 50, *, tool: str | None = None, result_code: str | None = None) -> list[dict[str, Any]]:
        from sqlalchemy import select as _select

        stmt = _select(ToolAuditLog).order_by(ToolAuditLog.created_at.desc()).limit(max(1, min(limit, 200)))
        if tool:
            stmt = stmt.where(ToolAuditLog.tool == tool)
        if result_code:
            stmt = stmt.where(ToolAuditLog.result_code == result_code)
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [
            {
                "request_id": r.request_id,
                "actor": f"{r.actor_type}:{r.actor_id}",
                "tool": r.tool,
                "params_hash": r.params_hash,
                "result_code": r.result_code,
                "fields": json.loads(r.fields) if r.fields else None,
                "affected": r.affected,
                "elapsed_ms": r.elapsed_ms,
                "created_at": r.created_at,
            }
            for r in rows
        ]

    async def count(self) -> int:
        async with self._session_factory() as session:
            rows = (await session.execute(select(ToolAuditLog.id))).all()
        return len(rows)
