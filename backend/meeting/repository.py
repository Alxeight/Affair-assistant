"""meeting 仓储层：纯数据访问，无业务规则。

JSON 字段的序列化边界：bind_affair_ids / expertise / reasons / risks / actions
写入时 dumps、读取交给视图层 loads；content 由调用方按 kind 处理。

v1.0 租户隔离：
    `ai_models` 是全局配置（五张人格卡所有人共用），不加 owner；其余五张表
    （rooms / participants / messages / suggestions / ai_usage_logs）全部按 owner 过滤。
    注意 `session.get()` 会绕开任何 where 条件，所以凡是用户私有实体一律改成
    select + owner 条件，取不到就返回 None —— 与"不存在"同一个结果，不泄露存在性。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Select, func, select

from core import tenant_ctx
from core.db import AsyncSession

from .models import AiModel, AiUsageLog, Message, Participant, Room, Suggestion


class MeetingRepository:
    def __init__(self, session: AsyncSession, owner_id: str = "") -> None:
        self.session = session
        self.owner_id = owner_id or tenant_ctx.current_user_id()

    # ---------------------------------------------------------------- 内部
    def _o(self, stmt: Select, model) -> Select:
        """挂归属条件。owner 为空视为编码错误，让它在开发期就炸出来。"""
        column = getattr(model, "owner_id", None)
        if column is None:
            return stmt
        if not self.owner_id:
            from core.repository import TenantContextError

            raise TenantContextError(f"{model.__name__} 查询缺少 owner_id")
        return stmt.where(column == self.owner_id)

    async def _get_owned(self, model, entity_id: str):
        stmt = self._o(select(model).where(model.id == entity_id), model)
        return (await self.session.execute(stmt)).scalars().first()

    # ================================================================ rooms
    async def get_room(self, room_id: str) -> Room | None:
        return await self._get_owned(Room, room_id)

    async def list_rooms(
        self, *, status: str = "active", limit: int = 50, offset: int = 0
    ) -> list[Room]:
        stmt = self._o(select(Room).where(Room.status == status), Room)
        stmt = stmt.order_by(Room.updated_at.desc()).limit(limit).offset(offset)
        return list((await self.session.execute(stmt)).scalars().all())

    async def count_rooms(self, *, status: str = "active") -> int:
        stmt = self._o(
            select(func.count()).select_from(Room).where(Room.status == status), Room
        )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def message_counts(self, room_ids: list[str]) -> dict[str, int]:
        if not room_ids:
            return {}
        stmt = self._o(
            select(Message.room_id, func.count()).where(
                Message.room_id.in_(room_ids), Message.deleted_at.is_(None)
            ),
            Message,
        ).group_by(Message.room_id)
        return {rid: int(n) for rid, n in (await self.session.execute(stmt)).all()}

    # ================================================================ participants
    async def participants_of(self, room_id: str) -> list[Participant]:
        stmt = self._o(
            select(Participant).where(Participant.room_id == room_id), Participant
        ).order_by(Participant.joined_at)
        return list((await self.session.execute(stmt)).scalars().all())

    async def role_map(self, room_id: str) -> dict[str, str]:
        """sender_id → role 映射，消息视图用。"""
        rows = await self.participants_of(room_id)
        return {p.id: p.role for p in rows}

    async def ai_participant_by_role(
        self, room_id: str, role: str
    ) -> Participant | None:
        stmt = self._o(
            select(Participant).where(
                Participant.room_id == room_id,
                Participant.kind == "ai",
                Participant.role == role,
            ),
            Participant,
        )
        return (await self.session.execute(stmt)).scalars().first()

    # ================================================================ messages
    async def list_messages(
        self, room_id: str, *, include_deleted: bool = False, limit: int = 500
    ) -> list[Message]:
        stmt = self._o(select(Message).where(Message.room_id == room_id), Message)
        if not include_deleted:
            stmt = stmt.where(Message.deleted_at.is_(None))
        stmt = stmt.order_by(Message.created_at).limit(limit)
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_message(self, message_id: str) -> Message | None:
        return await self._get_owned(Message, message_id)

    async def last_user_message(self, room_id: str) -> Message | None:
        stmt = self._o(
            select(Message).where(
                Message.room_id == room_id, Message.deleted_at.is_(None)
            ),
            Message,
        )
        stmt = stmt.order_by(Message.created_at.desc()).limit(50)
        role_map = await self.role_map(room_id)
        for msg in (await self.session.execute(stmt)).scalars().all():
            if msg.kind == "text" and role_map.get(msg.sender_id) == "host":
                return msg
        return None

    # ================================================================ ai_models（全局）
    async def all_models(self, *, enabled_only: bool = False) -> list[AiModel]:
        stmt = select(AiModel).order_by(AiModel.created_at)
        if enabled_only:
            stmt = stmt.where(AiModel.enabled == 1)
        return list((await self.session.execute(stmt)).scalars().all())

    async def models_by_role(self) -> dict[str, AiModel]:
        return {m.role: m for m in await self.all_models()}

    async def builtin_count(self) -> int:
        stmt = select(func.count()).select_from(AiModel).where(AiModel.is_builtin == 1)
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def get_model(self, model_id: str) -> AiModel | None:
        # 全局配置表，不受租户限制
        return await self.session.get(AiModel, model_id)

    # ================================================================ suggestions
    async def get_suggestion(self, suggestion_id: str) -> Suggestion | None:
        return await self._get_owned(Suggestion, suggestion_id)

    async def suggestion_by_message(self, message_id: str) -> Suggestion | None:
        stmt = self._o(
            select(Suggestion).where(Suggestion.message_id == message_id), Suggestion
        ).limit(1)
        return (await self.session.execute(stmt)).scalars().first()

    async def suggestions_of_room(self, room_id: str) -> list[Suggestion]:
        stmt = self._o(
            select(Suggestion).where(Suggestion.room_id == room_id), Suggestion
        ).order_by(Suggestion.created_at.desc())
        return list((await self.session.execute(stmt)).scalars().all())

    # ================================================================ usage
    async def log_usage(self, log: AiUsageLog) -> None:
        if not getattr(log, "owner_id", ""):
            log.owner_id = self.owner_id
        self.session.add(log)

    async def usage_of_room(self, room_id: str) -> list[AiUsageLog]:
        stmt = self._o(
            select(AiUsageLog).where(AiUsageLog.room_id == room_id), AiUsageLog
        )
        stmt = stmt.order_by(AiUsageLog.created_at.desc()).limit(200)
        return list((await self.session.execute(stmt)).scalars().all())

    async def usage_summary(self) -> dict[str, Any]:
        """看板：总消耗 / 总成本 / 按模型成本。v1.0 只统计当前用户的花费。"""
        total = self._o(
            select(
                func.count(),
                func.coalesce(func.sum(AiUsageLog.tokens_in + AiUsageLog.tokens_out), 0),
                func.coalesce(func.sum(AiUsageLog.cost), 0.0),
            ),
            AiUsageLog,
        )
        n, tokens, cost = (await self.session.execute(total)).one()

        by_model = self._o(
            select(
                AiUsageLog.model_id,
                func.sum(AiUsageLog.cost),
                func.sum(AiUsageLog.tokens_in + AiUsageLog.tokens_out),
            ),
            AiUsageLog,
        ).group_by(AiUsageLog.model_id)
        model_rows = [
            {"model_id": mid, "cost": round(float(c or 0), 6), "tokens": int(t or 0)}
            for mid, c, t in (await self.session.execute(by_model)).all()
        ]
        return {
            "calls": int(n or 0),
            "tokens": int(tokens or 0),
            "cost": round(float(cost or 0), 6),
            "by_model": sorted(model_rows, key=lambda r: -r["cost"]),
        }


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
