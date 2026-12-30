"""meeting module tables (M3)

Revision ID: 20261106_01
Revises: 20261105_03
Create Date: 2026-11-06

六张对象：ai_models / rooms / participants / messages / suggestions / ai_usage_logs。

偏离说明（相对 04 文档 §2.5 / §3.8.2，详见《M3开工前漏洞台账与决策清单》D 类）：
1. 迁移命名不采用规格的 20261026_04（该日期早于 M2 head 20261105_03，
   会形成双 head，Alembic 启动直接拒绝）；
2. ai_models 的成本字段由单列 cost_per_1k_tokens 拆为
   cost_per_1k_in / cost_per_1k_out——规格计费公式
   (in×RATE + out×RATE)/1000 × cost_per_1k_tokens 存在量纲重复
   （会算成 10 倍），且云端模型输入/输出费率本就不同（如 DeepSeek
   输入 $0.15 / 输出 $0.60 每 1M），拆分后公式为
   cost = tokens_in/1000 × cost_per_1k_in + tokens_out/1000 × cost_per_1k_out；
3. messages 补 deleted_at 列——规格 §3.4.4 要求消息可软删除，
   但 §2.3 表定义未列该字段。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261106_01"
down_revision: Union[str, None] = "20261105_03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ---- ai_models 模型注册表 ----
    op.create_table(
        "ai_models",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("role", sa.String(32), nullable=False, server_default="guest"),
        sa.Column("provider_type", sa.String(32), nullable=False, server_default="mock"),
        sa.Column("endpoint", sa.String(500), nullable=True),
        sa.Column("api_key_ref", sa.String(100), nullable=True),
        sa.Column("model_name", sa.String(100), nullable=True),
        sa.Column("persona", sa.Text(), nullable=False),
        sa.Column("expertise", sa.Text(), nullable=True),
        sa.Column("avatar_color", sa.String(9), nullable=False, server_default="#534AB7"),
        sa.Column("is_builtin", sa.Integer, nullable=False, server_default="0"),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("timeout_ms", sa.Integer, nullable=False, server_default="30000"),
        sa.Column("max_retries", sa.Integer, nullable=False, server_default="2"),
        sa.Column("cost_per_1k_in", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_per_1k_out", sa.Float(), nullable=False, server_default="0"),
        sa.Column("failure_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_ai_models_role", "ai_models", ["role"])
    op.create_index("idx_ai_models_enabled", "ai_models", ["enabled"])

    # ---- rooms 会议室 ----
    op.create_table(
        "rooms",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False, server_default="free"),
        sa.Column("bind_affair_ids", sa.Text(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("round_limit", sa.Integer(), nullable=True),
        sa.Column("current_round", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("token_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.Column("deleted_at", sa.String(32), nullable=True),
    )
    op.create_index("idx_rooms_status", "rooms", ["status"])
    op.create_index("idx_rooms_updated", "rooms", ["updated_at"])

    # ---- participants 参与者 ----
    op.create_table(
        "participants",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("room_id", sa.String(26), sa.ForeignKey("rooms.id"), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("ref_id", sa.String(64), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("is_muted", sa.Integer, nullable=False, server_default="0"),
        sa.Column("joined_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_participants_room", "participants", ["room_id"])
    op.create_index("idx_participants_ref", "participants", ["ref_id"])

    # ---- messages 消息流 ----
    op.create_table(
        "messages",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("room_id", sa.String(26), sa.ForeignKey("rooms.id"), nullable=False),
        sa.Column("sender_id", sa.String(26), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="text"),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("reply_to", sa.String(26), nullable=True),
        sa.Column("round_no", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tokens_in", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer, nullable=False, server_default="0"),
        sa.Column("model_id", sa.String(26), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("deleted_at", sa.String(32), nullable=True),
    )
    op.create_index("idx_messages_room", "messages", ["room_id", "created_at"])
    op.create_index("idx_messages_sender", "messages", ["sender_id"])

    # ---- suggestions 结构化建议 ----
    op.create_table(
        "suggestions",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("message_id", sa.String(26), sa.ForeignKey("messages.id"), nullable=False),
        sa.Column("room_id", sa.String(26), sa.ForeignKey("rooms.id"), nullable=False),
        sa.Column("conclusion", sa.Text(), nullable=False),
        sa.Column("reasons", sa.Text(), nullable=True),
        sa.Column("risks", sa.Text(), nullable=True),
        sa.Column("actions", sa.Text(), nullable=True),
        sa.Column("applied_at", sa.String(32), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_suggestions_room", "suggestions", ["room_id"])
    op.create_index("idx_suggestions_message", "suggestions", ["message_id"])

    # ---- ai_usage_logs 成本账本 ----
    op.create_table(
        "ai_usage_logs",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("model_id", sa.String(26), nullable=False),
        sa.Column("room_id", sa.String(26), nullable=True),
        sa.Column("tokens_in", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cost", sa.Float(), nullable=False, server_default="0"),
        sa.Column("elapsed_ms", sa.Integer, nullable=False, server_default="0"),
        sa.Column("success", sa.Integer, nullable=False, server_default="1"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("fallback_used", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_usage_room", "ai_usage_logs", ["room_id"])
    op.create_index("idx_usage_model", "ai_usage_logs", ["model_id"])
    op.create_index("idx_usage_created", "ai_usage_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("idx_usage_created", table_name="ai_usage_logs")
    op.drop_index("idx_usage_model", table_name="ai_usage_logs")
    op.drop_index("idx_usage_room", table_name="ai_usage_logs")
    op.drop_table("ai_usage_logs")
    op.drop_index("idx_suggestions_message", table_name="suggestions")
    op.drop_index("idx_suggestions_room", table_name="suggestions")
    op.drop_table("suggestions")
    op.drop_index("idx_messages_sender", table_name="messages")
    op.drop_index("idx_messages_room", table_name="messages")
    op.drop_table("messages")
    op.drop_index("idx_participants_ref", table_name="participants")
    op.drop_index("idx_participants_room", table_name="participants")
    op.drop_table("participants")
    op.drop_index("idx_rooms_updated", table_name="rooms")
    op.drop_index("idx_rooms_status", table_name="rooms")
    op.drop_table("rooms")
    op.drop_index("idx_ai_models_enabled", table_name="ai_models")
    op.drop_index("idx_ai_models_role", table_name="ai_models")
    op.drop_table("ai_models")
