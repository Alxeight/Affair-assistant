"""meeting 服务层：会议室 CRUD 与用户消息（FR-AI-02/03）。

Session 边界：一次请求一个 MeetingService 实例，commit 由调用方（router）负责。
AI 发言编排（四模式）在 orchestrator.py；本文件只管会议室实体本身。
"""

from __future__ import annotations

from typing import Any

from core import event_names, ids, tenant_ctx, timeutil
from gateway.errors import Conflict, ValidationFailed

from . import personas
from .models import AiModel, Message, Participant, Room
from .repository import MeetingRepository, dumps
from .schemas import (
    MessageSendParams,
    RoomCreateParams,
    RoomUpdateParams,
    message_view,
    room_view,
)


def _iso(dt) -> str:
    return timeutil.to_iso(dt)


class MeetingService:
    def __init__(self, session, *, bus, clock, settings, owner_id: str = "") -> None:
        self.session = session
        self.bus = bus
        self.clock = clock
        self.settings = settings
        owner_id = owner_id or tenant_ctx.current_user_id()
        self.owner_id = owner_id
        self.repo = MeetingRepository(session, owner_id)

    # ================================================================ 内置人格卡（FR-AI-03）
    async def ensure_builtin_models(self) -> int:
        """幂等插入五张内置人格卡（provider 默认 mock）。返回本次新增数。"""
        now = _iso(self.clock.now_utc())
        existing = {m.role for m in await self.repo.all_models() if m.is_builtin}
        added = 0
        for role, spec in personas.PERSONAS.items():
            if role in existing:
                continue
            self.session.add(
                AiModel(
                    id=ids.new_id(),
                    name=str(spec["name"]),
                    role=role,
                    provider_type=self.settings.ai_default_provider,
                    persona=str(spec["persona"]),
                    expertise=dumps(spec["expertise"]),
                    avatar_color=str(spec["avatar_color"]),
                    is_builtin=1,
                    enabled=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            added += 1
        if added:
            await self.session.flush()
        return added

    async def list_models(self) -> list[dict[str, Any]]:
        from .schemas import model_view

        return [model_view(m) for m in await self.repo.all_models()]

    # ================================================================ 会议室 CRUD（FR-AI-02）
    async def _require_room(self, room_id: str, *, active_only: bool = True) -> Room:
        room = await self.repo.get_room(room_id)
        if room is None or (active_only and room.status != "active"):
            raise ValidationFailed("会议室不存在或不可用", fields=["room_id"])
        return room

    async def _require_models(self, roles: list[str]) -> dict[str, AiModel]:
        by_role = await self.repo.models_by_role()
        missing = [r for r in roles if r not in by_role or not by_role[r].enabled]
        if missing:
            raise ValidationFailed(
                f"以下角色不可用：{','.join(missing)}", fields=["roles"]
            )
        return {r: by_role[r] for r in roles}

    async def create_room(self, p: RoomCreateParams) -> dict[str, Any]:
        now = _iso(self.clock.now_utc())
        await self.ensure_builtin_models()
        roles = list(dict.fromkeys(p.roles))            # 去重保序
        models = await self._require_models(roles)
        if 1 + len(roles) > self.settings.meeting_max_participants:
            raise ValidationFailed(
                f"参与者上限 {self.settings.meeting_max_participants} 人（含主持人）",
                fields=["roles"],
            )

        room = Room(
            id=ids.new_id(),
            title=p.title.strip(),
            mode=p.mode,
            bind_affair_ids=dumps(p.bind_affair_ids or []),
            status="active",
            round_limit=p.round_limit,
            current_round=0,
            token_used=0,
            created_at=now,
            updated_at=now,
        )
        self.session.add(room)
        # 无 relationship 依赖声明时 unit-of-work 按类名字母序排插入
        # （Participant 先于 Room）会触发外键约束；先落 room 再挂参与者。
        await self.session.flush()

        host = Participant(
            id=ids.new_id(),
            room_id=room.id,
            kind="user",
            ref_id="user",
            role="host",
            joined_at=now,
        )
        self.session.add(host)
        for role in roles:
            self.session.add(
                Participant(
                    id=ids.new_id(),
                    room_id=room.id,
                    kind="ai",
                    ref_id=models[role].id,
                    role=role,
                    joined_at=now,
                )
            )
        await self.session.flush()

        self.bus.publish(
            event_names.ROOM_CREATED,
            {"room_id": room.id, "bind_affair_ids": p.bind_affair_ids or []},
        )
        return await self._view(room)

    async def list_rooms(
        self, *, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        rooms = await self.repo.list_rooms(limit=limit, offset=offset)
        total = await self.repo.count_rooms()
        counts = await self.repo.message_counts([r.id for r in rooms])
        items = []
        for room in rooms:
            participants = await self.repo.participants_of(room.id)
            items.append(
                room_view(
                    room,
                    participants=participants,
                    message_count=counts.get(room.id, 0),
                    budget=self.settings.ai_room_token_budget,
                    models=await self.repo.models_by_role(),
                )
            )
        return {"total": total, "items": items}

    async def get_room(self, room_id: str) -> dict[str, Any]:
        room = await self._require_room(room_id, active_only=False)
        return await self._view(room)

    async def _view(self, room: Room) -> dict[str, Any]:
        participants = await self.repo.participants_of(room.id)
        counts = await self.repo.message_counts([room.id])
        models_by_id = {m.id: m for m in await self.repo.all_models()}
        return room_view(
            room,
            participants=participants,
            message_count=counts.get(room.id, 0),
            budget=self.settings.ai_room_token_budget,
            models=models_by_id,
        )

    async def update_room(self, room_id: str, p: RoomUpdateParams) -> dict[str, Any]:
        room = await self._require_room(room_id)
        now = _iso(self.clock.now_utc())
        if p.title is not None:
            room.title = p.title.strip()
        if p.mode is not None:
            room.mode = p.mode
            room.current_round = 0          # 换模式重置轮次
        if p.bind_affair_ids is not None:
            room.bind_affair_ids = dumps(p.bind_affair_ids)
        if p.summary is not None:
            room.summary = p.summary
        if p.round_limit is not None:
            room.round_limit = p.round_limit
        room.updated_at = now
        await self.session.flush()
        return await self._view(room)

    async def delete_room(self, room_id: str) -> None:
        """软删除会议室，级联软删除其消息；不动已生成的纪要（M4 落库在 notes）。"""
        room = await self._require_room(room_id, active_only=False)
        if room.status == "deleted":
            return
        now = _iso(self.clock.now_utc())
        room.status = "deleted"
        room.deleted_at = now
        room.updated_at = now
        for msg in await self.repo.list_messages(room_id, include_deleted=True):
            if msg.deleted_at is None:
                msg.deleted_at = now
        for p in await self.repo.participants_of(room_id):
            await self.session.delete(p)
        await self.session.flush()

    async def archive_room(self, room_id: str) -> dict[str, Any]:
        room = await self._require_room(room_id)
        room.status = "archived"
        room.updated_at = _iso(self.clock.now_utc())
        await self.session.flush()
        return await self._view(room)

    # ================================================================ 参与者管理（FR-AI-02/03）
    async def set_participants(
        self, room_id: str, *, roles: list[str] | None = None, is_muted: bool | None = None,
        participant_id: str | None = None,
    ) -> dict[str, Any]:
        room = await self._require_room(room_id)
        now = _iso(self.clock.now_utc())

        if is_muted is not None and participant_id:
            target = next(
                (p for p in await self.repo.participants_of(room_id) if p.id == participant_id),
                None,
            )
            if target is None or target.kind != "ai":
                raise ValidationFailed("参与者不存在", fields=["participant_id"])
            target.is_muted = 1 if is_muted else 0
        elif roles is not None:
            models = await self._require_models(roles)
            current = await self.repo.participants_of(room_id)
            ai_roles_now = {p.role for p in current if p.kind == "ai"}
            for role in roles:
                if role not in ai_roles_now:
                    self.session.add(
                        Participant(
                            id=ids.new_id(), room_id=room_id, kind="ai",
                            ref_id=models[role].id, role=role, joined_at=now,
                        )
                    )
            for p in current:
                if p.kind == "ai" and p.role not in roles:
                    await self.session.delete(p)
            if 1 + len(roles) > self.settings.meeting_max_participants:
                raise Conflict(
                    f"参与者上限 {self.settings.meeting_max_participants} 人（含主持人）"
                )
        room.updated_at = now
        await self.session.flush()
        return await self._view(room)

    # ================================================================ 用户消息
    async def send_user_message(self, p: MessageSendParams) -> dict[str, Any]:
        """用户公开发言。AI 编排由 orchestrator 在 router 层接续（同一事务外）。"""
        room = await self._require_room(p.room_id)
        host = next(
            (x for x in await self.repo.participants_of(room.id) if x.kind == "user"),
            None,
        )
        if host is None:
            raise Conflict("会议室缺少主持人参与者（数据异常）")
        now = _iso(self.clock.now_utc())
        msg = Message(
            id=ids.new_id(),
            room_id=room.id,
            sender_id=host.id,
            kind="text",
            content=p.content.strip(),
            round_no=room.current_round,
            created_at=now,
        )
        self.session.add(msg)
        room.updated_at = now
        await self.session.flush()
        self.bus.publish(
            event_names.ROOM_MESSAGE,
            {"room_id": room.id, "message_id": msg.id, "sender_kind": "user"},
        )
        return message_view(msg, role_map=await self.repo.role_map(room.id))

    async def list_messages(self, room_id: str) -> list[dict[str, Any]]:
        await self._require_room(room_id, active_only=False)
        msgs = await self.repo.list_messages(room_id)
        role_map = await self.repo.role_map(room_id)
        return [message_view(m, role_map=role_map) for m in msgs]

    async def soft_delete_message(self, message_id: str) -> None:
        msg = await self.repo.get_message(message_id)
        if msg is None or msg.deleted_at is not None:
            return
        msg.deleted_at = _iso(self.clock.now_utc())
        await self.session.flush()
