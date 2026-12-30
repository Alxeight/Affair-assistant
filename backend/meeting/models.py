"""meeting 数据模型（模块规格 04 §2，六张表）。

贫血模型：只放字面量常量与列映射，行为在 service。
JSON 字段（bind_affair_ids / expertise / reasons / risks / actions / content 部分
形态）统一以 Text 存 JSON 字符串，序列化边界在 repository / service。
"""

from __future__ import annotations

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from core.ownership import OwnedMixin

# ---- 枚举常量 ----
ROOM_MODES = ("free", "round_robin", "debate", "solve")
ROOM_STATUSES = ("active", "archived", "deleted")
PARTICIPANT_KINDS = ("user", "ai")
PARTICIPANT_ROLES = (
    "host", "planner", "executor", "risk_officer", "recorder", "skeptic", "guest",
)
MESSAGE_KINDS = ("text", "tool_call", "tool_result", "suggestion", "system")
PROVIDER_TYPES = ("mock", "openai_compatible", "echo")

# 内置人格卡：role → (显示名, 头像色)。五张卡不可删除（is_builtin=1），可停用。
BUILTIN_PERSONAS: tuple[tuple[str, str, str], ...] = (
    ("planner", "规划师", "#534AB7"),
    ("executor", "执行者", "#0F6E56"),
    ("risk_officer", "风险官", "#993C1D"),
    ("recorder", "记录员", "#185FA5"),
    ("skeptic", "质疑者", "#993556"),
)


class AiModel(Base):
    """模型注册表（FR-AI-01）。api_key_ref 只存环境变量名，严禁明文密钥。"""

    __tablename__ = "ai_models"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="guest")
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False, default="mock")
    endpoint: Mapped[str | None] = mapped_column(String(500), nullable=True)
    api_key_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    persona: Mapped[str] = mapped_column(Text, nullable=False)
    expertise: Mapped[str | None] = mapped_column(Text, nullable=True)
    avatar_color: Mapped[str] = mapped_column(String(9), nullable=False, default="#534AB7")
    is_builtin: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    timeout_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=30000)
    max_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    cost_per_1k_in: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cost_per_1k_out: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_ai_models_role", "role"),
        Index("idx_ai_models_enabled", "enabled"),
    )


class Room(OwnedMixin, Base):
    """会议室（FR-AI-02）。软删除级联消息，但不删已生成的纪要（M4）。

    v1.0：按用户隔离。一个人的会议室列表、消息流、建议卡都不该被另一个人看见。
    """

    __tablename__ = "rooms"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="free")
    bind_affair_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    round_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    current_round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    token_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)
    deleted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("idx_rooms_status", "status"),
        Index("idx_rooms_updated", "updated_at"),
    )


class Participant(OwnedMixin, Base):
    """参与者。一室有且仅有一个 kind=user 且 role=host（service 层保证）。"""

    __tablename__ = "participants"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    room_id: Mapped[str] = mapped_column(String(26), ForeignKey("rooms.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    ref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    is_muted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    joined_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_participants_room", "room_id"),
        Index("idx_participants_ref", "ref_id"),
    )


class Message(OwnedMixin, Base):
    """消息流。content 按 kind 存不同 JSON 形态（text 为裸字符串 JSON）。"""

    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    room_id: Mapped[str] = mapped_column(String(26), ForeignKey("rooms.id"), nullable=False)
    sender_id: Mapped[str] = mapped_column(String(26), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="text")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    reply_to: Mapped[str | None] = mapped_column(String(26), nullable=True)
    round_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    deleted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("idx_messages_room", "room_id", "created_at"),
        Index("idx_messages_sender", "sender_id"),
    )


class Suggestion(OwnedMixin, Base):
    """四段式建议（FR-AI-06）。actions 内每项含 type/payload/applied_at/applied_target_id。"""

    __tablename__ = "suggestions"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(26), ForeignKey("messages.id"), nullable=False)
    room_id: Mapped[str] = mapped_column(String(26), ForeignKey("rooms.id"), nullable=False)
    conclusion: Mapped[str] = mapped_column(Text, nullable=False)
    reasons: Mapped[str | None] = mapped_column(Text, nullable=True)
    risks: Mapped[str | None] = mapped_column(Text, nullable=True)
    actions: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_suggestions_room", "room_id"),
        Index("idx_suggestions_message", "message_id"),
    )


class AiUsageLog(OwnedMixin, Base):
    """成本账本（FR-AI-08）。计费公式（修正量纲后）：
    cost = tokens_in/1000 × cost_per_1k_in + tokens_out/1000 × cost_per_1k_out

    v1.0：owner_id 记录「谁花的钱」——每个用户用自己的 key，账单必须能分到人。
    """

    __tablename__ = "ai_usage_logs"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(26), nullable=False)
    room_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    elapsed_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fallback_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_usage_room", "room_id"),
        Index("idx_usage_model", "model_id"),
        Index("idx_usage_created", "created_at"),
    )
