"""notes 数据模型（模块规格 05 §2）。

四张对象表 + 一张 FTS 虚拟表（虚拟表由迁移 raw SQL 创建，不在 ORM 里）。

相对规格 §2 的两处补充（对应 M3 的既有先例，见开发日志）：
1. notes 补 updated_at 上的排序索引 idx_notes_updated（列表默认 updated_at DESC）；
2. note_templates 补 updated_at 列——模板可编辑（FR-N-03 用户自定义模板），
   规格表定义漏列，按「编辑需留痕」补齐。
3. note_affair_links 刻意不加外键（规格明示弱引用）：外键会阻止事务删除
   或级联删除链接行，两者都与「笔记穿透事务删除」冲突。
"""

from __future__ import annotations

from sqlalchemy import Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from core.ownership import OwnedMixin
from core.softdelete import SoftDeleteMixin

# ---- 枚举常量（贫血模型：只放字面量，不放行为） ----
NOTE_SOURCES = ("manual", "ai", "meeting", "template")
NOTE_STATUSES = ("active", "archived", "deleted")
NOTE_CATEGORIES = ("工作", "生活", "杂项")
# 快照状态里除事务四态外多一个 "gone"：物理删除后事务查不到，快照置 gone。
AFFAIR_SNAPSHOT_GONE = "gone"


class Note(OwnedMixin, SoftDeleteMixin, Base):
    """笔记主表（FR-N-02）。status 枚举 active/archived/deleted。v1.0 按用户隔离。"""

    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(16), nullable=False, default="杂项")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    source_room_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    template_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    word_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pinned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_notes_status", "status"),
        Index("idx_notes_category", "category", "status"),
        Index("idx_notes_updated", "updated_at"),
        Index("idx_notes_source", "source", "source_room_id"),
    )


class NoteAffairLink(OwnedMixin, Base):
    """笔记 ⇄ 事务弱引用（FR-N-04 核心）。

    无外键、无级联：事务物理删除后链接行保留，靠快照标题说明「原来是关于什么的」。
    v1.0 加 owner_id：弱引用不校验事务是否存在，若不按用户过滤，A 的笔记能关联到
    B 的事务 id 并通过快照标题读出 B 的标题。
    """

    __tablename__ = "note_affair_links"

    note_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    affair_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    affair_title_snapshot: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    affair_status_snapshot: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_note_affair_links_affair", "affair_id"),
        Index("idx_note_affair_links_note", "note_id"),
    )


class NoteTemplate(Base):
    """笔记模板（FR-N-03）。内置 builtin=1：不可删除、不可改内容，可停用。

    v1.0：owner_id 可空 —— NULL 表示全局内置模板（所有人可见），
    非空表示某用户自建模板（只有他能看见）。这里不用 OwnedMixin，
    因为那个 mixin 的语义是「必须有主人」，与"全局共享"冲突。
    """

    __tablename__ = "note_templates"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    owner_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str | None] = mapped_column(String(16), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    builtin: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    usage_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("idx_note_templates_enabled", "enabled"),
        Index("idx_note_templates_usage", "usage_count"),
    )


class NoteTag(OwnedMixin, Base):
    """笔记 ⇄ 标签关联。tag_id 指向共享字典表 tags（FR-T-06），刻意不加外键。"""

    __tablename__ = "note_tags"

    note_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    tag_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (Index("idx_note_tags_tag", "tag_id"),)
