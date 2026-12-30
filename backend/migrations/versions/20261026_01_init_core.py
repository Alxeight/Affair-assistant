"""init core tables

Revision ID: 20261026_01
Revises:
Create Date: 2026-11-05

只建内核层自有的 5 张表，不含任何业务实体：
schema_migrations / event_logs / tool_audit_logs / idempotency_records / backups
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261026_01"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "schema_migrations",
        sa.Column("version", sa.String(32), primary_key=True),
        sa.Column("description", sa.String(200), nullable=False, server_default=""),
        sa.Column("applied_at", sa.String(32), nullable=False),
    )

    op.create_table(
        "event_logs",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("event_uuid", sa.String(26), nullable=False, unique=True),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("trace_id", sa.String(32), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_event_logs_event", "event_logs", ["event"])
    op.create_index("idx_event_logs_created", "event_logs", ["created_at"])

    op.create_table(
        "tool_audit_logs",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("request_id", sa.String(40), nullable=False),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("params_hash", sa.String(16), nullable=False),
        sa.Column("result_code", sa.String(32), nullable=False),
        sa.Column("fields", sa.Text(), nullable=True),
        sa.Column("affected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("elapsed_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_audit_request", "tool_audit_logs", ["request_id"])
    op.create_index("idx_audit_tool", "tool_audit_logs", ["tool"])
    op.create_index("idx_audit_created", "tool_audit_logs", ["created_at"])

    op.create_table(
        "idempotency_records",
        sa.Column("request_id", sa.String(40), primary_key=True),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("result_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
    )
    op.create_index("idx_idem_expires", "idempotency_records", ["expires_at"])

    op.create_table(
        "backups",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kind", sa.String(24), nullable=False, server_default="manual"),
        sa.Column("schema_version", sa.String(32), nullable=False, server_default=""),
        sa.Column("entity_counts", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.String(32), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("backups")
    op.drop_index("idx_idem_expires", table_name="idempotency_records")
    op.drop_table("idempotency_records")
    op.drop_index("idx_audit_created", table_name="tool_audit_logs")
    op.drop_index("idx_audit_tool", table_name="tool_audit_logs")
    op.drop_index("idx_audit_request", table_name="tool_audit_logs")
    op.drop_table("tool_audit_logs")
    op.drop_index("idx_event_logs_created", table_name="event_logs")
    op.drop_index("idx_event_logs_event", table_name="event_logs")
    op.drop_table("event_logs")
    op.drop_table("schema_migrations")
