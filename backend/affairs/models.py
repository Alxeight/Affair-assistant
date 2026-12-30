"""事务引擎数据模型（FR-T-01/02，模块规格 03 §2）。

五张业务表 + 一张 FTS 虚拟表（虚拟表由迁移的 raw SQL 创建，不在 ORM 里）。
所有可软删除实体继承 core.softdelete.SoftDeleteMixin，查询隔离由 BaseRepository 统一保证。

相对规格 §2.1 的三处补充（详见开发日志 002）：
- affairs 增加 archived_at / archive_reason：状态机 §3.1.2 明确写了
  `archived_at := now` 与 `archive_reason=done|expired`，但 §2.1 字段表漏列，按状态机补齐；
- affairs 增加 reminders_enabled：§3.7.4「用户可对单条事务关闭提醒」需要落点；
- subtasks 使用完整软删除四件套（规格只写了 deleted_at）：与内核契约对齐，避免两套删除语义。
"""

from __future__ import annotations

from sqlalchemy import ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.db import Base
from core.ownership import OwnedMixin
from core.softdelete import SoftDeleteMixin

# ---- 枚举常量（贫血模型：只放字面量，不放行为） ----
LEVELS = ("A", "B", "C", "D")
CATEGORIES = ("工作", "生活", "杂项")
AFFAIR_SOURCES = ("manual", "ai", "template", "recurring")
RECURRING_RULE: None = None  # S-12 未采纳，恒为 null；留位防止误用裸字符串


class Affair(OwnedMixin, SoftDeleteMixin, Base):
    """事务主表（FR-T-02）。status 枚举扩展为 pending/active/archived/deleted。

    v1.0：加 owner_id，事务按用户隔离。
    """

    __tablename__ = "affairs"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    level: Mapped[str] = mapped_column(String(1), nullable=False, default="C")
    category: Mapped[str] = mapped_column(String(16), nullable=False, default="杂项")
    start_at: Mapped[str] = mapped_column(String(32), nullable=False)
    end_at: Mapped[str] = mapped_column(String(32), nullable=False)
    is_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    pinned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sort_weight: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    recurrence_rule: Mapped[str | None] = mapped_column(String(200), nullable=True)
    rank_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reminders_enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    archived_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    archive_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_affairs_status", "status"),
        Index("idx_affairs_end_at", "end_at"),
        Index("idx_affairs_cat_status", "category", "status"),
        Index("idx_affairs_rank", "status", "rank_score"),
        Index("idx_affairs_source", "source"),
    )


class Subtask(OwnedMixin, SoftDeleteMixin, Base):
    """子事务（FR-T-05）。父删除时由 Service 级联软删除（无 FK 物理级联）。

    v1.0：子事务冗余 owner_id。理论上可由父事务 join 推导，但进度重算、清单
    读取都是高频路径，冗余一列省掉一次 join，代价是改 owner 时两处都要动
    （实际不会发生：事务不换主人）。
    """

    __tablename__ = "subtasks"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    affair_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("affairs.id"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    is_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (Index("idx_subtasks_affair", "affair_id"),)


class Tag(OwnedMixin, Base):
    """标签字典（FR-T-06）：事务与笔记共用，删除事务不删字典项。

    v1.0：name 从「全局唯一」改为「(owner_id, name) 唯一」。否则 A 用了
    「客户」这个标签名，B 就再也建不了「客户」——这是多租户下最典型的
    撞名 bug，且报错信息会是看不懂的 IntegrityError。
    """

    __tablename__ = "tags"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    color: Mapped[str] = mapped_column(String(9), nullable=False, default="#534AB7")
    usage_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    affair_links: Mapped[list["AffairTag"]] = relationship(
        back_populates="tag", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("owner_id", "name", name="uq_tag_owner_name"),
        Index("idx_tags_owner", "owner_id"),
    )


class AffairTag(OwnedMixin, Base):
    """事务 ⇄ 标签关联（联合主键）。v1.0 加 owner_id 便于直接按用户清理。"""

    __tablename__ = "affair_tags"

    affair_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("affairs.id"), primary_key=True
    )
    tag_id: Mapped[str] = mapped_column(String(26), ForeignKey("tags.id"), primary_key=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (UniqueConstraint("affair_id", "tag_id", name="uq_affair_tag"),)

    tag: Mapped[Tag] = relationship(back_populates="affair_links")


class Reminder(OwnedMixin, Base):
    """提醒（FR-T-07）。同一 reminder_id 靠 sent_at + status='sent' 保证只触发一次。"""

    __tablename__ = "reminders"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    affair_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("affairs.id"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    trigger_at: Mapped[str] = mapped_column(String(32), nullable=False)
    offset_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    channel: Mapped[str] = mapped_column(String(16), nullable=False, default="in_app")
    sent_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    __table_args__ = (
        Index("idx_reminders_due", "status", "trigger_at"),
        Index("idx_reminders_affair", "affair_id"),
    )
