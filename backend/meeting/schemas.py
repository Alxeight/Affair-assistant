"""meeting Pydantic 契约（入参校验）与视图函数（出参组装）。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from .models import (
    AiModel,
    AiUsageLog,
    Message,
    Participant,
    Room,
    ROOM_MODES,
    Suggestion,
)


# ================================================================ 入参
class RoomCreateParams(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    mode: str = Field(default="free", pattern="^(free|round_robin|debate|solve)$")
    bind_affair_ids: list[str] | None = None
    roles: list[str] = Field(
        default_factory=lambda: ["planner", "executor", "risk_officer", "recorder", "skeptic"],
        description="参与的 AI 角色，默认五张人格卡全选",
    )
    round_limit: int | None = Field(default=None, ge=1, le=50)


class RoomUpdateParams(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    mode: str | None = Field(default=None, pattern="^(free|round_robin|debate|solve)$")
    bind_affair_ids: list[str] | None = None
    summary: str | None = Field(default=None, max_length=2000)
    round_limit: int | None = Field(default=None, ge=1, le=50)


class RoomModeParams(BaseModel):
    mode: str = Field(pattern="^(free|round_robin|debate|solve)$")


class ParticipantUpdateParams(BaseModel):
    roles: list[str] | None = None       # 追加/移除 AI 角色（全量替换）
    is_muted: bool | None = None
    participant_id: str | None = None


class MessageSendParams(BaseModel):
    room_id: str
    content: str = Field(min_length=1, max_length=4000)
    mention: str | None = Field(
        default=None, description="free 模式 @指定角色发言；None 时按 talk policy 挑选"
    )
    require_suggestion: bool = Field(
        default=False, description="是否要求产出四段式建议"
    )


class MessageActionParams(BaseModel):
    message_id: str
    action: str = Field(pattern="^(regenerate|continue_with|delete)$")
    role: str | None = None              # continue_with：让哪个角色接续


class SuggestionApplyParams(BaseModel):
    suggestion_id: str
    action_indexes: list[int] = Field(min_length=1, description="勾选的动作下标")


class AiConfigParams(BaseModel):
    """管理台保存的云端直连配置（写 .env，不落库）。"""

    ai_base_url: str | None = Field(default=None, max_length=500)
    ai_api_key: str | None = Field(default=None, max_length=500)
    ai_model_name: str | None = Field(default=None, max_length=100)
    apply_to_personas: bool = Field(
        default=False, description="保存后把五张内置人格卡切到该云端模型"
    )


# ================================================================ 视图
def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def model_view(m: AiModel) -> dict[str, Any]:
    return {
        "id": m.id,
        "name": m.name,
        "role": m.role,
        "provider_type": m.provider_type,
        "model_name": m.model_name,
        "expertise": _loads(m.expertise, []),
        "avatar_color": m.avatar_color,
        "is_builtin": bool(m.is_builtin),
        "enabled": bool(m.enabled),
        "failure_count": m.failure_count,
        "has_key": True,               # 占位：由 service 按配置覆盖
        "timeout_ms": m.timeout_ms,
        "cost_per_1k_in": m.cost_per_1k_in,
        "cost_per_1k_out": m.cost_per_1k_out,
    }


def participant_view(p: Participant, *, models: dict[str, AiModel] | None = None) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": p.id,
        "room_id": p.room_id,
        "kind": p.kind,
        "ref_id": p.ref_id,
        "role": p.role,
        "is_muted": bool(p.is_muted),
        "joined_at": p.joined_at,
    }
    if p.kind == "ai" and models and p.ref_id in models:
        m = models[p.ref_id]
        view["name"] = m.name
        view["avatar_color"] = m.avatar_color
        view["provider_type"] = m.provider_type
        view["enabled"] = bool(m.enabled)
    return view


def message_view(
    msg: Message,
    *,
    role_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    content: Any = msg.content
    if msg.kind != "text":
        content = _loads(msg.content, msg.content)
    return {
        "id": msg.id,
        "room_id": msg.room_id,
        "sender_id": msg.sender_id,
        "sender_role": (role_map or {}).get(msg.sender_id, "unknown"),
        "kind": msg.kind,
        "content": content,
        "reply_to": msg.reply_to,
        "round_no": msg.round_no,
        "tokens_in": msg.tokens_in,
        "tokens_out": msg.tokens_out,
        "model_id": msg.model_id,
        "created_at": msg.created_at,
        "deleted": msg.deleted_at is not None,
    }


def suggestion_view(s: Suggestion) -> dict[str, Any]:
    applied_actions = _loads(s.actions, [])
    return {
        "id": s.id,
        "message_id": s.message_id,
        "room_id": s.room_id,
        "conclusion": s.conclusion,
        "reasons": _loads(s.reasons, []),
        "risks": _loads(s.risks, []),
        "actions": applied_actions,
        "applied_at": s.applied_at,
        "created_at": s.created_at,
        "all_applied": bool(s.applied_at)
        and all(a.get("applied_at") for a in applied_actions),
    }


def room_view(
    room: Room,
    *,
    participants: list[Participant],
    message_count: int,
    budget: int,
    models: dict[str, AiModel] | None = None,
) -> dict[str, Any]:
    return {
        "id": room.id,
        "title": room.title,
        "mode": room.mode,
        "bind_affair_ids": _loads(room.bind_affair_ids, []),
        "summary": room.summary,
        "status": room.status,
        "round_limit": room.round_limit,
        "current_round": room.current_round,
        "token_used": room.token_used,
        "budget": budget,
        "budget_ratio": round(room.token_used / budget, 4) if budget else 0,
        "participants": [participant_view(p, models=models) for p in participants],
        "message_count": message_count,
        "created_at": room.created_at,
        "updated_at": room.updated_at,
    }


def usage_view(u: AiUsageLog) -> dict[str, Any]:
    return {
        "id": u.id,
        "model_id": u.model_id,
        "room_id": u.room_id,
        "tokens_in": u.tokens_in,
        "tokens_out": u.tokens_out,
        "cost": u.cost,
        "elapsed_ms": u.elapsed_ms,
        "success": bool(u.success),
        "error_code": u.error_code,
        "fallback_used": bool(u.fallback_used),
        "created_at": u.created_at,
    }


VALID_MODES = ROOM_MODES
