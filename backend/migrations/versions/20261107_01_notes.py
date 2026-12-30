"""notes module tables (M4)

Revision ID: 20261107_01
Revises: 20261106_01
Create Date: 2026-11-07

五张对象：notes / note_affair_links / note_templates / note_tags / notes_fts（FTS5 虚拟表）。

偏离说明（相对 05 文档 §2，详见《M4 开发日志》）：
1. 迁移命名不采用规格的 20261026_03（该日期早于 M3 head 20261106_01，
   会形成双 head，Alembic 直接拒绝启动——与 M3 同类问题）；
2. notes_fts 采用普通内容表而非规格的 content=''（contentless）——
   与 affairs_fts 同一决策：contentless 的 MATCH 结果所有列为 NULL，
   无法回读 note_id；
3. note_templates 补 updated_at 列（模板可编辑，规格漏列）。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261107_01"
down_revision: Union[str, None] = "20261106_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ---- notes 笔记主表 ----
    op.create_table(
        "notes",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("category", sa.String(16), nullable=False, server_default="杂项"),
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("source_room_id", sa.String(26), nullable=True),
        sa.Column("template_id", sa.String(26), nullable=True),
        sa.Column("word_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("pinned", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.Column("deleted_at", sa.String(32), nullable=True),
        sa.Column("deleted_by", sa.String(64), nullable=True),
        sa.Column("delete_reason", sa.String(200), nullable=True),
    )
    op.create_index("idx_notes_status", "notes", ["status"])
    op.create_index("idx_notes_category", "notes", ["category", "status"])
    op.create_index("idx_notes_updated", "notes", ["updated_at"])
    op.create_index("idx_notes_source", "notes", ["source", "source_room_id"])

    # ---- note_affair_links 弱引用（刻意无外键：穿透事务删除） ----
    op.create_table(
        "note_affair_links",
        sa.Column("note_id", sa.String(26), primary_key=True),
        sa.Column("affair_id", sa.String(26), primary_key=True),
        sa.Column("affair_title_snapshot", sa.String(200), nullable=False, server_default=""),
        sa.Column("affair_status_snapshot", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_note_affair_links_affair", "note_affair_links", ["affair_id"])
    op.create_index("idx_note_affair_links_note", "note_affair_links", ["note_id"])

    # ---- note_templates 模板库 ----
    op.create_table(
        "note_templates",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("category", sa.String(16), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("builtin", sa.Integer, nullable=False, server_default="0"),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("usage_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_note_templates_enabled", "note_templates", ["enabled"])
    op.create_index("idx_note_templates_usage", "note_templates", ["usage_count"])

    # ---- note_tags（tag_id 指向共享字典表 tags，刻意无外键） ----
    op.create_table(
        "note_tags",
        sa.Column("note_id", sa.String(26), primary_key=True),
        sa.Column("tag_id", sa.String(26), primary_key=True),
        sa.Column("created_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_note_tags_tag", "note_tags", ["tag_id"])

    # ---- notes_fts 虚拟表（raw SQL；FTS5 不走 ORM） ----
    op.execute(
        "CREATE VIRTUAL TABLE notes_fts USING fts5("
        "note_id UNINDEXED, title, content, tags_text, "
        "tokenize='unicode61')"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS notes_fts")
    op.drop_index("idx_note_tags_tag", table_name="note_tags")
    op.drop_table("note_tags")
    op.drop_index("idx_note_templates_usage", table_name="note_templates")
    op.drop_index("idx_note_templates_enabled", table_name="note_templates")
    op.drop_table("note_templates")
    op.drop_index("idx_note_affair_links_note", table_name="note_affair_links")
    op.drop_index("idx_note_affair_links_affair", table_name="note_affair_links")
    op.drop_table("note_affair_links")
    op.drop_index("idx_notes_source", table_name="notes")
    op.drop_index("idx_notes_updated", table_name="notes")
    op.drop_index("idx_notes_category", table_name="notes")
    op.drop_index("idx_notes_status", table_name="notes")
    op.drop_table("notes")
