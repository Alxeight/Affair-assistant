"""软删除统一契约（FR-CORE-05）。

四件套：status / deleted_at / deleted_by / delete_reason。
所有可软删除实体必须继承本 Mixin，查询隔离由 BaseRepository 统一保证
——下沉到基类，而不是依赖每个模块自觉。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from . import timeutil

STATUS_DELETED = "deleted"
STATUS_ARCHIVED = "archived"


class SoftDeleteMixin:
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", index=True)
    deleted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    deleted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # ---- 便捷判定（贫血模型只放只读属性，不放业务方法） ----
    @property
    def is_deleted(self) -> bool:
        return self.status == STATUS_DELETED

    def mark_deleted(self, actor: str, reason: str | None, now: datetime) -> None:
        self.status = STATUS_DELETED
        self.deleted_at = timeutil.to_iso(now)
        self.deleted_by = actor
        self.delete_reason = reason

    def mark_restored(self, now: datetime) -> None:
        """恢复回到 archived，而不是直接回 active —— 需用户显式激活。"""
        self.status = STATUS_ARCHIVED
        self.deleted_at = None
        self.deleted_by = None
        self.delete_reason = None
