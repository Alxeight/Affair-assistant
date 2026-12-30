"""内核层自有的四张表（不含任何业务实体）。

迁移 `20261026_01_init_core` 与这里一一对应：
schema_migrations（投影）/ event_logs / tool_audit_logs / idempotency_records / backups
"""

from __future__ import annotations

from sqlalchemy import Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class SchemaMigration(Base):
    """迁移历史投影表。

    真源是 Alembic 的 alembic_version；本表只由迁移钩子写入，供人查看"何时上过哪版"。
    """

    __tablename__ = "schema_migrations"

    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    description: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    applied_at: Mapped[str] = mapped_column(String(32), nullable=False)


class EventLog(Base):
    """事件持久化，支持回溯与重放（FR-CORE-02 §3.2.3）。"""

    __tablename__ = "event_logs"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    event_uuid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    trace_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # v1.0：事件也要能按用户筛（运维台"这个用户发生了什么"）
    user_id: Mapped[str] = mapped_column(String(26), nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_event_logs_event", "event"),
        Index("idx_event_logs_created", "created_at"),
        Index("idx_event_logs_user", "user_id"),
    )


class ToolAuditLog(Base):
    """工具调用审计（FR-CORE-04 §3.4.4）。params 只存 hash，不存明文。

    v1.0 增补两列：
    - `user_id`：多租户后必须能按用户筛审计（运维台"这个 agent 干了什么"）
    - `params_preview`：只对 AI 身份记录脱敏后的参数摘要。旧版只有 16 位 hash，
      管理员看得到"它调了 affair.create"却看不到"建了什么"，无法判断智能体行为是否
      合理。人类用户的参数仍然只存 hash —— 人的数据敏感度高于机器的调用记录。
    """

    __tablename__ = "tool_audit_logs"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(26), nullable=False, default="")
    tool: Mapped[str] = mapped_column(String(64), nullable=False)
    params_hash: Mapped[str] = mapped_column(String(16), nullable=False)
    params_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_code: Mapped[str] = mapped_column(String(32), nullable=False)
    fields: Mapped[str | None] = mapped_column(Text, nullable=True)
    affected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    elapsed_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_audit_request", "request_id"),
        Index("idx_audit_tool", "tool"),
        Index("idx_audit_created", "created_at"),
        Index("idx_audit_user", "user_id"),
    )


class IdempotencyRecord(Base):
    """幂等记录（FR-CORE-04 第③段）。

    规格的数据模型总览里漏了这张表，但"幂等 TTL 24h"要求它必须跨进程存活；
    原型用内存 Map，重启即失效，恰好在"服务崩了客户端重试"场景失效，故补齐。
    """

    __tablename__ = "idempotency_records"

    request_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tool: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    result_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (Index("idx_idem_expires", "expires_at"),)


class BackupRecord(Base):
    """备份台账（FR-OPS-01）。M0 只建表与留钩子，执行逻辑在 M5。"""

    __tablename__ = "backups"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    kind: Mapped[str] = mapped_column(String(24), nullable=False, default="manual")
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    entity_counts: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
