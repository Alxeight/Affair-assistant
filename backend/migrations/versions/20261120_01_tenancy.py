"""v1.0 多租户：users / invite_codes + 全表 owner_id

Revision ID: 20261120_01
Revises: 20261107_01
Create Date: 2026-11-20

做的事：
1. 新建 users（用户与 AI 身份）与 invite_codes（一次性邀请码）
2. 13 张业务表加 owner_id，3 张日志表加 user_id
3. tags 的 `name` 从"全局唯一"改为"(owner_id, name) 唯一"
4. tool_audit_logs 加 params_preview（AI 参数摘要，人类用户仍只存 hash）

为什么 tags / affair_tags 要整表重建：
    SQLite 不支持 DROP CONSTRAINT。tags.name 是列级 inline UNIQUE，名字由
    sqlite 自动生成（sqlite_autoindex_...），Alembic 的 batch 模式拿它没办法。
    而且 DROP TABLE tags 会被 affair_tags 的外键挡住。所以顺序是：
      ① 先重建 affair_tags（同时去掉指向 tags 的外键，与 note_tags 的既有风格一致）
      ② 再重建 tags（此时已无子表引用，可以安全 DROP）
    两步都在同一个事务里，任何一步失败整体回滚。

关于 owner_id 的默认值：
    迁移时不填任何真实用户（那时还没有用户）。统一留空串，等第一个账号注册成功
    后由应用层的 claim_orphans() 认领——这样"老数据归谁"是可配置的，而不是
    写死在迁移里。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261120_01"
down_revision: Union[str, None] = "20261107_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 需要加 owner_id 的业务表（有 owner_id 就按用户过滤）
OWNED_TABLES = (
    "affairs",
    "subtasks",
    "reminders",
    "notes",
    "note_affair_links",
    "note_tags",
    "rooms",
    "participants",
    "messages",
    "suggestions",
    "ai_usage_logs",
)

# 只需要一个归属标记、用途是统计与审计的表
LOG_TABLES = ("event_logs", "tool_audit_logs", "idempotency_records")


def _add_owner(table: str) -> None:
    op.add_column(
        table,
        sa.Column("owner_id", sa.String(26), nullable=False, server_default=""),
    )
    op.create_index(f"ix_{table}_owner_id", table, ["owner_id"])


def _drop_owner(table: str) -> None:
    op.drop_index(f"ix_{table}_owner_id", table_name=table)
    with op.batch_alter_table(table) as batch:
        batch.drop_column("owner_id")


def upgrade() -> None:
    # ================================================================ 身份层
    op.create_table(
        "users",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("username", sa.String(32), nullable=False, unique=True),
        sa.Column("kind", sa.String(8), nullable=False, server_default="human"),
        sa.Column("role", sa.String(16), nullable=False, server_default="member"),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("token_hint", sa.String(8), nullable=False, server_default=""),
        sa.Column("ai_key_mode", sa.String(8), nullable=False, server_default="off"),
        sa.Column("ai_key_cipher", sa.String(1200), nullable=True),
        sa.Column("ai_base_url", sa.String(300), nullable=True),
        sa.Column("ai_model_name", sa.String(100), nullable=True),
        sa.Column("ai_key_status", sa.String(64), nullable=True),
        sa.Column("ai_key_checked_at", sa.String(32), nullable=True),
        sa.Column("disabled", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.Column("last_seen_at", sa.String(32), nullable=True),
    )
    op.create_index("idx_users_kind", "users", ["kind"])
    op.create_index("idx_users_created", "users", ["created_at"])

    op.create_table(
        "invite_codes",
        sa.Column("code", sa.String(24), primary_key=True),
        sa.Column("kind", sa.String(8), nullable=False, server_default="user"),
        sa.Column("note", sa.String(100), nullable=False, server_default=""),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
        sa.Column("used_by", sa.String(26), nullable=True),
        sa.Column("used_at", sa.String(32), nullable=True),
    )
    op.create_index("idx_invite_used", "invite_codes", ["used_by"])
    op.create_index("idx_invite_kind", "invite_codes", ["kind"])

    # ================================================================ tags 重建
    # ① affair_tags：加 owner_id，去掉指向 tags 的外键（与 note_tags 一致）
    op.execute(
        """
        CREATE TABLE affair_tags_v2 (
            affair_id VARCHAR(26) NOT NULL,
            tag_id    VARCHAR(26) NOT NULL,
            owner_id  VARCHAR(26) NOT NULL DEFAULT '',
            created_at VARCHAR(32) NOT NULL,
            PRIMARY KEY (affair_id, tag_id),
            CONSTRAINT uq_affair_tag UNIQUE (affair_id, tag_id)
        )
        """
    )
    op.execute(
        """
        INSERT INTO affair_tags_v2 (affair_id, tag_id, owner_id, created_at)
        SELECT affair_id, tag_id, '', created_at FROM affair_tags
        """
    )
    op.execute("DROP TABLE affair_tags")
    op.execute("ALTER TABLE affair_tags_v2 RENAME TO affair_tags")
    op.create_index("ix_affair_tags_owner_id", "affair_tags", ["owner_id"])
    op.create_index("idx_affair_tags_tag", "affair_tags", ["tag_id"])

    # ② tags：name 全局唯一 → (owner_id, name) 唯一
    op.execute(
        """
        CREATE TABLE tags_v2 (
            id VARCHAR(26) NOT NULL PRIMARY KEY,
            owner_id VARCHAR(26) NOT NULL DEFAULT '',
            name VARCHAR(64) NOT NULL,
            color VARCHAR(9) NOT NULL DEFAULT '#534AB7',
            usage_count INTEGER NOT NULL DEFAULT 0,
            created_at VARCHAR(32) NOT NULL,
            CONSTRAINT uq_tag_owner_name UNIQUE (owner_id, name)
        )
        """
    )
    op.execute(
        """
        INSERT INTO tags_v2 (id, owner_id, name, color, usage_count, created_at)
        SELECT id, '', name, color, usage_count, created_at FROM tags
        """
    )
    op.execute("DROP TABLE tags")
    op.execute("ALTER TABLE tags_v2 RENAME TO tags")
    op.create_index("ix_tags_owner_id", "tags", ["owner_id"])

    # ================================================================ 其余业务表
    for table in OWNED_TABLES:
        _add_owner(table)

    # note_templates 的 owner 可空：NULL = 全局内置模板
    op.add_column("note_templates", sa.Column("owner_id", sa.String(26), nullable=True))
    op.create_index("ix_note_templates_owner_id", "note_templates", ["owner_id"])

    # ================================================================ 日志表
    for table in LOG_TABLES:
        op.add_column(
            table,
            sa.Column("user_id", sa.String(26), nullable=False, server_default=""),
        )
        op.create_index(f"ix_{table}_user_id", table, ["user_id"])

    op.add_column("tool_audit_logs", sa.Column("params_preview", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("tool_audit_logs", "params_preview")
    for table in LOG_TABLES:
        op.drop_index(f"ix_{table}_user_id", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_column("user_id")

    op.drop_index("ix_note_templates_owner_id", table_name="note_templates")
    with op.batch_alter_table("note_templates") as batch:
        batch.drop_column("owner_id")

    for table in OWNED_TABLES:
        _drop_owner(table)

    # tags / affair_tags 回退：恢复全局唯一
    op.execute("DROP INDEX IF EXISTS ix_affair_tags_owner_id")
    op.execute("DROP INDEX IF EXISTS idx_affair_tags_tag")
    op.execute(
        """
        CREATE TABLE affair_tags_v1 (
            affair_id VARCHAR(26) NOT NULL,
            tag_id VARCHAR(26) NOT NULL,
            created_at VARCHAR(32) NOT NULL,
            PRIMARY KEY (affair_id, tag_id),
            CONSTRAINT uq_affair_tag UNIQUE (affair_id, tag_id),
            FOREIGN KEY(tag_id) REFERENCES tags (id)
        )
        """
    )
    op.execute(
        "INSERT INTO affair_tags_v1 (affair_id, tag_id, created_at) "
        "SELECT affair_id, tag_id, created_at FROM affair_tags"
    )
    op.execute("DROP TABLE affair_tags")
    op.execute("ALTER TABLE affair_tags_v1 RENAME TO affair_tags")

    op.execute("DROP INDEX IF EXISTS ix_tags_owner_id")
    op.execute(
        """
        CREATE TABLE tags_v1 (
            id VARCHAR(26) NOT NULL PRIMARY KEY,
            name VARCHAR(64) NOT NULL UNIQUE,
            color VARCHAR(9) NOT NULL DEFAULT '#534AB7',
            usage_count INTEGER NOT NULL DEFAULT 0,
            created_at VARCHAR(32) NOT NULL
        )
        """
    )
    op.execute(
        "INSERT INTO tags_v1 (id, name, color, usage_count, created_at) "
        "SELECT id, name, color, usage_count, created_at FROM tags"
    )
    op.execute("DROP TABLE tags")
    op.execute("ALTER TABLE tags_v1 RENAME TO tags")

    op.drop_index("idx_invite_kind", table_name="invite_codes")
    op.drop_index("idx_invite_used", table_name="invite_codes")
    op.drop_table("invite_codes")
    op.drop_index("idx_users_created", table_name="users")
    op.drop_index("idx_users_kind", table_name="users")
    op.drop_table("users")
