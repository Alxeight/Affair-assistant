"""affairs module tables (M1)

Revision ID: 20261105_03
Revises: 20261105_02
Create Date: 2026-11-05

六张对象：affairs / subtasks / tags / affair_tags / reminders / affairs_fts（FTS5 虚拟表）。
FTS5 虚拟表无法用 sa.Table 表达，用 raw SQL 建立与删除；
content='' 表示不存原文本，删除行用 'delete' 命令索引语法。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261105_03"
down_revision: Union[str, None] = "20261105_02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ---- affairs 主表 ----
    op.create_table(
        "affairs",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("level", sa.String(1), nullable=False, server_default="C"),
        sa.Column("category", sa.String(16), nullable=False, server_default="杂项"),
        sa.Column("start_at", sa.String(32), nullable=False),
        sa.Column("end_at", sa.String(32), nullable=False),
        sa.Column("is_done", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("progress", sa.Integer, nullable=False, server_default="0"),
        sa.Column("remark", sa.Text(), nullable=True),
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("pinned", sa.Integer, nullable=False, server_default="0"),
        sa.Column("sort_weight", sa.Integer, nullable=False, server_default="0"),
        sa.Column("recurrence_rule", sa.String(200), nullable=True),
        sa.Column("rank_score", sa.Integer, nullable=False, server_default="0"),
        sa.Column("reminders_enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("archived_at", sa.String(32), nullable=True),
        sa.Column("archive_reason", sa.String(16), nullable=True),
        sa.Column("deleted_at", sa.String(32), nullable=True),
        sa.Column("deleted_by", sa.String(64), nullable=True),
        sa.Column("delete_reason", sa.String(200), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_affairs_status", "affairs", ["status"])
    op.create_index("idx_affairs_end_at", "affairs", ["end_at"])
    op.create_index("idx_affairs_cat_status", "affairs", ["category", "status"])
    op.create_index("idx_affairs_rank", "affairs", ["status", "rank_score"])
    op.create_index("idx_affairs_source", "affairs", ["source"])

    # ---- subtasks 子事务 ----
    op.create_table(
        "subtasks",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("affair_id", sa.String(26), sa.ForeignKey("affairs.id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("is_done", sa.Integer, nullable=False, server_default="0"),
        sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("deleted_at", sa.String(32), nullable=True),
        sa.Column("deleted_by", sa.String(64), nullable=True),
        sa.Column("delete_reason", sa.String(200), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_subtasks_affair", "subtasks", ["affair_id"])

    # ---- tags 标签字典 ----
    op.create_table(
        "tags",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("color", sa.String(9), nullable=False, server_default="#534AB7"),
        sa.Column("usage_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(32), nullable=False),
    )

    # ---- affair_tags 关联 ----
    op.create_table(
        "affair_tags",
        sa.Column("affair_id", sa.String(26), sa.ForeignKey("affairs.id"), primary_key=True),
        sa.Column("tag_id", sa.String(26), sa.ForeignKey("tags.id"), primary_key=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.UniqueConstraint("affair_id", "tag_id", name="uq_affair_tag"),
    )

    # ---- reminders 提醒 ----
    op.create_table(
        "reminders",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("affair_id", sa.String(26), sa.ForeignKey("affairs.id"), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("trigger_at", sa.String(32), nullable=False),
        sa.Column("offset_minutes", sa.Integer, nullable=False, server_default="0"),
        sa.Column("channel", sa.String(16), nullable=False, server_default="in_app"),
        sa.Column("sent_at", sa.String(32), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
    )
    op.create_index("idx_reminders_due", "reminders", ["status", "trigger_at"])
    op.create_index("idx_reminders_affair", "reminders", ["affair_id"])

    # ---- affairs_fts 虚拟表（raw SQL；FTS5 不走 ORM） ----
    # 注：规格原文 content=''（contentless）会导致 MATCH 结果所有列均为 NULL，
    # 无法回读 affair_id —— 改为普通内容表，检索语义才成立（见开发日志 004 决策）。
    op.execute(
        "CREATE VIRTUAL TABLE affairs_fts USING fts5("
        "affair_id UNINDEXED, title, remark, tags_text, "
        "tokenize='unicode61')"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS affairs_fts")
    op.drop_index("idx_reminders_affair", table_name="reminders")
    op.drop_index("idx_reminders_due", table_name="reminders")
    op.drop_table("reminders")
    op.drop_table("affair_tags")
    op.drop_table("tags")
    op.drop_index("idx_subtasks_affair", table_name="subtasks")
    op.drop_table("subtasks")
    op.drop_index("idx_affairs_source", table_name="affairs")
    op.drop_index("idx_affairs_rank", table_name="affairs")
    op.drop_index("idx_affairs_cat_status", table_name="affairs")
    op.drop_index("idx_affairs_end_at", table_name="affairs")
    op.drop_index("idx_affairs_status", table_name="affairs")
    op.drop_table("affairs")
