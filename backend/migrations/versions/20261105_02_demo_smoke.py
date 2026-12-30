"""demo smoke table (M0 selfcheck only)

Revision ID: 20261105_02
Revises: 20261026_01
Create Date: 2026-11-05

说明：这是内核自检实体，不是业务表。M1 的 affairs 迁移将是下一版
（建议命名 2026111x_03_affairs），届时本表可保留用于内核回归或直接下线。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261105_02"
down_revision: Union[str, None] = "20261026_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "demo_records",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("remark", sa.String(1000), nullable=True),
        sa.Column("start_at", sa.String(32), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("deleted_at", sa.String(32), nullable=True),
        sa.Column("deleted_by", sa.String(64), nullable=True),
        sa.Column("delete_reason", sa.String(200), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_demo_status", "demo_records", ["status"])
    op.create_index("idx_demo_created", "demo_records", ["created_at"])


def downgrade() -> None:
    op.drop_index("idx_demo_created", table_name="demo_records")
    op.drop_index("idx_demo_status", table_name="demo_records")
    op.drop_table("demo_records")
