"""meeting REST 路由 + SSE 流式（FR-AI-02/04/06/08/09）。

挂载：app.py 的 create_app() 调用 register_meeting_routes(app, container)。
SSE：POST /rooms/{id}/send 返回 text/event-stream；
     AI 文本消息先分块推送 chunk 事件（打字机效果），再推完整 message。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from core import auth, tenant_ctx, user_ai
from core.config import BASE_DIR
from core.tenant import User

from .orchestrator import Orchestrator
from .providers import cloud_powerless_reason
from .repository import MeetingRepository
from .schemas import (
    AiConfigParams,
    MessageSendParams,
    RoomCreateParams,
    RoomUpdateParams,
    model_view,
    suggestion_view,
)
from .service import MeetingService
from .suggestions import apply_suggestion


# ---------------------------------------------------------------- 请求体
class SendBody(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    mention: str | None = None
    require_suggestion: bool = False


class ParticipantsBody(BaseModel):
    roles: list[str] | None = None
    is_muted: bool | None = None
    participant_id: str | None = None


class SuggestionApplyBody(BaseModel):
    action_indexes: list[int] = Field(min_length=1)


class MessageDeleteBody(BaseModel):
    pass


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def register_meeting_routes(app: FastAPI, container) -> None:
    @app.get("/api/v1/meeting/rooms")
    async def meeting_rooms(limit: int = 50, offset: int = 0) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            data = await svc.list_rooms(limit=limit, offset=offset)
            await session.commit()
        return {"ok": True, **data}

    @app.post("/api/v1/meeting/rooms", status_code=201)
    async def meeting_room_create(body: RoomCreateParams, request: Request) -> Any:
        async with container.database.session() as session:
            # v1.0：会议室按用户开启。没配 Key 的人开不了房 —— 否则讨论会用
            # 服务器全局 Key 跑，等于全体用户共享一个账单。
            eff, reason = await _ai_settings(session, container, request)
            if reason != "ok":
                return {
                    "ok": False,
                    "error": user_ai.message_for(reason),
                    "code": "MEETING_NOT_ENABLED",
                    "reason": reason,
                }
            svc = _svc_with(session, container, eff)
            room = await svc.create_room(body)
            await session.commit()
        return {"ok": True, "room": room}

    @app.get("/api/v1/meeting/rooms/{room_id}")
    async def meeting_room_detail(room_id: str) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            room = await svc.get_room(room_id)
            # 绑定事务卡片：经网关以 user 身份查询（等级/剩余时间/进度）
            cards = await _affair_cards(container, room["bind_affair_ids"])
        return {"ok": True, "room": room, "bind_affairs": cards}

    @app.patch("/api/v1/meeting/rooms/{room_id}")
    async def meeting_room_update(room_id: str, body: RoomUpdateParams) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            room = await svc.update_room(room_id, body)
            await session.commit()
        return {"ok": True, "room": room}

    @app.delete("/api/v1/meeting/rooms/{room_id}")
    async def meeting_room_delete(room_id: str) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            await svc.delete_room(room_id)
            await session.commit()
        return {"ok": True}

    @app.post("/api/v1/meeting/rooms/{room_id}/archive")
    async def meeting_room_archive(room_id: str) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            room = await svc.archive_room(room_id)
            await session.commit()
        return {"ok": True, "room": room}

    @app.put("/api/v1/meeting/rooms/{room_id}/participants")
    async def meeting_participants(room_id: str, body: ParticipantsBody) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            room = await svc.set_participants(
                room_id, roles=body.roles, is_muted=body.is_muted,
                participant_id=body.participant_id,
            )
            await session.commit()
        return {"ok": True, "room": room}

    @app.get("/api/v1/meeting/rooms/{room_id}/messages")
    async def meeting_messages(room_id: str) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            items = await svc.list_messages(room_id)
            await session.commit()
        return {"ok": True, "items": items}

    @app.post("/api/v1/meeting/rooms/{room_id}/send")
    async def meeting_send(room_id: str, body: SendBody, request: Request) -> Any:
        """用户发言 → SSE：用户消息回显 → 编排事件流（stage/message/chunk/budget/done）。"""
        container.settings.ensure_dirs()

        principal = getattr(request.state, "principal", None)
        owner_id = getattr(principal, "user_id", "") if principal else ""
        user_kind = getattr(principal, "user_kind", "") if principal else ""

        # 真 AI 与否在进流之前就定下来：SSE 生成器跑在中间件返回之后，
        # 那时 contextvar 已 reset，session 也关了，不能再查库。
        async with container.database.session() as session:
            eff, reason = await _ai_settings(session, container, request)
        if reason != "ok":
            return {
                "ok": False,
                "error": user_ai.message_for(reason),
                "code": "MEETING_NOT_ENABLED",
                "reason": reason,
            }

        async def gen():
            # SSE 的 body 在中间件返回后才迭代，contextvar 已被 reset —— 这里自己绑。
            tokens = tenant_ctx.bind(owner_id, user_kind)
            try:
                # ① 用户消息独立事务落库（先 commit，避免与编排事务争写锁）
                async with container.database.session() as session:
                    svc = _svc_with(session, container, eff)
                    user_msg = await svc.send_user_message(
                        MessageSendParams(
                            room_id=room_id, content=body.content, mention=body.mention,
                            require_suggestion=body.require_suggestion,
                        )
                    )
                    await session.commit()
                yield _sse("message", user_msg)

                # ② 编排（独立 session；事件逐条推送）
                async with container.database.session() as session:
                    orch = Orchestrator(
                        session, bus=container.bus, clock=container.clock,
                        settings=eff, gateway=container.gateway,
                    )
                    async for ev in orch.run_turn(
                        room_id, mention=body.mention,
                        require_suggestion=body.require_suggestion,
                    ):
                        if ev["event"] == "message" and ev["data"].get("kind") == "text" \
                                and ev["data"].get("sender_role") != "host":
                            # 打字机：AI 文本分块
                            text = str(ev["data"].get("content", ""))
                            for i in range(0, len(text), 24):
                                yield _sse("chunk", {
                                    "sender_role": ev["data"]["sender_role"],
                                    "delta": text[i : i + 24],
                                })
                        yield _sse(ev["event"], ev["data"])
                    await session.commit()
            finally:
                tenant_ctx.reset(tokens)

        return StreamingResponse(
            gen(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/meeting/messages/{message_id}/delete")
    async def meeting_message_delete(message_id: str) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            await svc.soft_delete_message(message_id)
            await session.commit()
        return {"ok": True}

    @app.post("/api/v1/meeting/suggestions/{suggestion_id}/apply")
    async def meeting_suggestion_apply(
        suggestion_id: str, body: SuggestionApplyBody
    ) -> dict[str, Any]:
        async with container.database.session() as session:
            result = await apply_suggestion(
                suggestion_id, body.action_indexes,
                gateway=container.gateway, session=session, clock=container.clock,
            )
            repo = MeetingRepository(session)
            sug = await repo.get_suggestion(suggestion_id)
            view = suggestion_view(sug) if sug else None
            await session.commit()
        return {"ok": True, **result, "suggestion": view}

    @app.post("/api/v1/meeting/suggestions/by-message/{message_id}/apply")
    async def meeting_suggestion_apply_by_message(
        message_id: str, body: SuggestionApplyBody
    ) -> dict[str, Any]:
        """前端建议卡落地入口：建议消息 ID → suggestion 行 → 逐条执行。"""
        async with container.database.session() as session:
            repo = MeetingRepository(session)
            sug = await repo.suggestion_by_message(message_id)
            if sug is None:
                return {"ok": False, "error": "该消息没有关联的结构化建议"}
            result = await apply_suggestion(
                sug.id, body.action_indexes,
                gateway=container.gateway, session=session, clock=container.clock,
            )
            await session.commit()
            view = suggestion_view(sug)
        return {"ok": True, **result, "suggestion": view}

    @app.get("/api/v1/meeting/models")
    async def meeting_models() -> dict[str, Any]:
        async with container.database.session() as session:
            repo = MeetingRepository(session)
            models = [model_view(m) for m in await repo.all_models()]
            await session.commit()
        return {"ok": True, "items": models}

    @app.get("/api/v1/meeting/usage")
    async def meeting_usage(room_id: str | None = None) -> dict[str, Any]:
        async with container.database.session() as session:
            repo = MeetingRepository(session)
            summary = await repo.usage_summary()
            items = (
                await repo.usage_of_room(room_id) if room_id else []
            )
            await session.commit()
        from .schemas import usage_view

        return {
            "ok": True, **summary,
            "room_items": [usage_view(u) for u in items],
        }

    @app.get("/api/v1/meeting/rooms/{room_id}/minutes/draft")
    async def meeting_minutes_draft(room_id: str) -> dict[str, Any]:
        """生成会议纪要草稿（FR-AI-07，M4 联调）。

        只生成、不落库——草稿必须经编辑器人工修订后由 note.create 显式保存
        （source='meeting'、回填 source_room_id、自动关联绑定事务）。
        """
        from .minutes import build_minutes_draft

        async with container.database.session() as session:
            repo = MeetingRepository(session)
            room = await repo.get_room(room_id)
            if room is None or room.status not in ("active", "archived"):
                return {"ok": False, "error": "会议室不存在或不可用"}
            draft = await build_minutes_draft(
                session, room, clock=container.clock,
                tz=container.settings.display_timezone,
            )
            await session.commit()
        return {"ok": True, "draft": draft}

    # ================================================================ AI 配置（管理台）
    @app.get("/api/v1/ai/config")
    async def ai_config(request: Request) -> dict[str, Any]:
        """当前用户视角的 AI 配置：他自己的 Key 优先，没配才显示服务器全局。"""
        async with container.database.session() as session:
            eff, reason = await _ai_settings(session, container, request)
            repo = MeetingRepository(session)
            models = [
                {"id": m.id, "role": m.role, "name": m.name,
                 "provider_type": m.provider_type, "enabled": bool(m.enabled)}
                for m in await repo.all_models()
            ]
            await session.commit()
        s = eff
        powerless = cloud_powerless_reason(s)
        return {
            "ok": True,
            "ai_base_url": s.ai_base_url,
            "ai_model_name": s.ai_model_name,
            "has_key": bool(s.ai_api_key.strip()),
            "key_masked": _mask(s.ai_api_key),
            "cloud_state": powerless or "ready",
            "powerless_message": None if not powerless else _powerless_msg(powerless),
            "meeting_enabled": reason == "ok",
            "meeting_reason": reason,
            "meeting_message": user_ai.message_for(reason),
            "require_user_key": container.settings.meeting_require_user_key,
            "cost_per_1k_in": s.ai_cost_per_1k_in,
            "cost_per_1k_out": s.ai_cost_per_1k_out,
            "personas": models,
        }

    @app.put("/api/v1/ai/config")
    async def ai_config_save(body: AiConfigParams, request: Request) -> Any:
        """管理台保存：写 .env（持久）+ 进程内热生效 + 可选把五卡切到云端。

        写的是服务器全局 Key。普通用户改自己的 Key 走 /api/v1/auth/ai-key。
        """
        principal = getattr(request.state, "principal", None)
        if principal is not None and principal.role not in (auth.ROLE_ADMIN, auth.ROLE_LOCAL):
            return {"ok": False, "error": "仅管理员可修改服务器全局配置", "code": "FORBIDDEN"}
        s = container.settings
        # ASGI 测试传输不触发 lifespan，人格卡可能尚未种子；此处幂等补种
        async with container.database.session() as session:
            await _svc(session, container).ensure_builtin_models()
            await session.commit()
        changes: dict[str, str] = {}
        if body.ai_base_url is not None:
            s.ai_base_url = body.ai_base_url.strip()
            changes["AI_BASE_URL"] = s.ai_base_url
        if body.ai_api_key is not None and body.ai_api_key.strip():
            s.ai_api_key = body.ai_api_key.strip()      # 空值不覆盖旧 KEY（避免误清）
            changes["AI_API_KEY"] = s.ai_api_key
        if body.ai_model_name is not None:
            s.ai_model_name = body.ai_model_name.strip()
            changes["AI_MODEL_NAME"] = s.ai_model_name
        if changes:
            _write_env(changes)

        switched = 0
        if body.apply_to_personas:
            async with container.database.session() as session:
                repo = MeetingRepository(session)
                use_cloud = bool(s.ai_base_url and s.ai_api_key)
                for m in await repo.all_models():
                    if not m.is_builtin:
                        continue
                    m.provider_type = "openai_compatible" if use_cloud else "mock"
                    m.endpoint = s.ai_base_url or None
                    m.model_name = s.ai_model_name or None
                    m.api_key_ref = "AI_API_KEY"          # 只存变量名，严禁明文
                    m.failure_count = 0
                    switched += 1
                await session.commit()

        reason = cloud_powerless_reason(s)
        return {
            "ok": True,
            "saved": sorted(changes.keys()),
            "personas_switched": switched,
            "cloud_state": reason or "ready",
            "powerless_message": None if not reason else _powerless_msg(reason),
        }

    @app.get("/api/v1/ai/health")
    async def ai_health() -> dict[str, Any]:
        """云端连通性探测。没电类错误直接给出「智能体没电了」。"""
        reason = cloud_powerless_reason(container.settings)
        if reason:
            return {"ok": False, "powerless": True, "message": _powerless_msg(reason)}
        async with container.database.session() as session:
            repo = MeetingRepository(session)
            models = [m for m in await repo.all_models() if m.provider_type == "openai_compatible"]
            await session.commit()
        if not models:
            return {"ok": True, "message": "当前全部人格卡为本地模拟模式（未启用云端）"}
        from .providers import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider(models[0], container.settings)
        ok, detail = await provider.health_check()
        return {"ok": ok, "powerless": not ok and "没电" in detail, "message": detail or "云端连接正常"}


# ---------------------------------------------------------------- helpers
class MeetingLocked(Exception):
    """该用户没有可用的 AI Key —— 会议室未开启。"""

    def __init__(self, reason: str) -> None:
        super().__init__(user_ai.message_for(reason) or reason)
        self.reason = reason
        self.message = user_ai.message_for(reason) or "会议室未开启"


async def _ai_settings(session, container, request) -> tuple[Any, str]:
    """算出「这个用户视角的 settings」。返回 (生效 settings, 原因码)。

    没配 Key 的用户拿到的是全局 settings（用于展示/预算），但原因码非 ok，
    调用方据此决定是否放行 —— 而不是偷偷用服务器 Key 替他花钱。
    """
    principal = getattr(request.state, "principal", None)
    settings = container.settings
    if principal is None:
        return settings, "ok"

    me = await session.get(User, principal.user_id)
    profile = user_ai.profile_of(
        me, master=(getattr(settings, "ai_key_secret", "") or "")
    )
    enabled, reason = user_ai.meeting_state(
        settings, profile,
        from_local=principal.from_local,
        is_local_owner=principal.is_local_owner,
        require_key=settings.meeting_require_user_key,
    )
    if not enabled:
        return settings, reason
    return user_ai.bearing(settings, profile, from_local=principal.from_local), reason


def _svc(session, container) -> MeetingService:
    return MeetingService(
        session, bus=container.bus, clock=container.clock, settings=container.settings
    )


def _svc_with(session, container, settings) -> MeetingService:
    return MeetingService(
        session, bus=container.bus, clock=container.clock, settings=settings
    )


async def _affair_cards(container, bind_ids: list[str]) -> list[dict[str, Any]]:
    """绑定事务卡片：经网关 user 身份查询（meeting 不直连 affairs 表）。"""
    if not bind_ids:
        return []
    from gateway.schemas import Actor

    env = await container.gateway.invoke(
        "affair.query", {"ids": bind_ids, "limit": max(len(bind_ids), 20)},
        Actor(type="user", id="meeting-ui"),
    )
    if not env.ok:
        return []
    out = []
    for it in env.data.get("items", []):
        out.append({
            "id": it.get("id"), "title": it.get("title"), "level": it.get("level"),
            "status": it.get("status"), "progress": it.get("progress"),
            "hours_left": it.get("hours_left"), "category": it.get("category"),
        })
    return out


def _mask(key: str) -> str:
    if not key:
        return ""
    return key[:3] + "***" + key[-4:] if len(key) > 8 else "***"


def _powerless_msg(reason: str) -> str:
    from .providers import POWERLESS_MESSAGES

    return POWERLESS_MESSAGES.get(reason, f"智能体没电了：{reason}")


def _write_env(changes: dict[str, str]) -> None:
    """把 AI_* 配置写回 .env（保留其余行）。密钥只落 .env，不进数据库。"""
    env_path = BASE_DIR / ".env"
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in changes:
            out.append(f"{key}={changes[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in changes.items():
        if key not in seen:
            out.append(f"{key}={value}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
