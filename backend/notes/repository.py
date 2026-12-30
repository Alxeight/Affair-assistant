"""notes 仓储层：纯数据读写与查询构造，不含业务判断。

关键设计：
- note.query() 承载 FR-N-05 的多维筛选（标签 AND、来源、关联事务、FTS 关键字）；
- 软删除隔离由 BaseRepository._select 统一保证；
- 标签字典 tags 表是事务/笔记共享资源（FR-T-06），本模块用轻量 table 表达式
  访问（不映射 ORM、不加外键），从而不 import affairs 任何代码。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from sqlalchemy import Insert, Select, delete, func, select, table, column, update

from core import ids as ids_mod
from core import timeutil
from core.repository import BaseRepository

from .models import AFFAIR_SNAPSHOT_GONE, Note, NoteAffairLink, NoteTag, NoteTemplate

# ---- 共享标签字典表的轻量表达式（仅用于 SQL 构造，不进 ORM metadata） ----
_tags = table(
    "tags",
    column("id"),
    column("owner_id"),
    column("name"),
    column("color"),
    column("usage_count"),
    column("created_at"),
)

_PALETTE = (
    "#534AB7", "#1D9E75", "#D85A30", "#993556", "#185FA5",
    "#BA7517", "#E24B4A", "#5F5E5A", "#7F77DD", "#0F6E56",
)
_palette_counter = 0


def _next_color() -> str:
    global _palette_counter
    _palette_counter += 1
    return _PALETTE[(_palette_counter - 1) % len(_PALETTE)]


class NoteRepository(BaseRepository[Note]):
    model = Note

    # ------------------------------------------------------------ 多维查询（FR-N-05 / §4.3 note.query）
    def _base_select(self, *, include_deleted: bool) -> Select[tuple[Note]]:
        stmt = select(Note)
        if not include_deleted:
            stmt = stmt.where(Note.status != "deleted")
        return self._scope(stmt)   # v1.0 租户边界

    def _apply_filters(self, stmt: Select, p: dict[str, Any]) -> Select:
        if p.get("ids"):
            stmt = stmt.where(Note.id.in_(list(p["ids"])))
        if p.get("categories"):
            stmt = stmt.where(Note.category.in_(p["categories"]))
        if p.get("source"):
            stmt = stmt.where(Note.source.in_(p["source"]))
        if p.get("source_room_id"):
            stmt = stmt.where(Note.source_room_id == p["source_room_id"])
        if p.get("pinned") is not None:
            stmt = stmt.where(Note.pinned == (1 if p["pinned"] else 0))

        status = p.get("status")
        if status:
            stmt = stmt.where(Note.status.in_(list(status)))

        if p.get("keyword_ids") is not None:  # FTS 命中（空列表 = 无命中）
            if not p["keyword_ids"]:
                stmt = stmt.where(Note.id == "__fts_no_hit__")
            else:
                stmt = stmt.where(Note.id.in_(p["keyword_ids"]))

        if p.get("tags"):
            names = [n for n in p["tags"] if n]
            if names:
                sub = (
                    select(NoteTag.note_id)
                    .join(_tags, _tags.c.id == NoteTag.tag_id)
                    .where(_tags.c.name.in_(names), NoteTag.owner_id == self.owner_id)
                    .group_by(NoteTag.note_id)
                    .having(func.count(func.distinct(_tags.c.name)) == len(names))
                )
                stmt = stmt.where(Note.id.in_(sub))

        if p.get("related_affair_id"):
            sub = select(NoteAffairLink.note_id).where(
                NoteAffairLink.affair_id == p["related_affair_id"],
                NoteAffairLink.owner_id == self.owner_id,
            )
            stmt = stmt.where(Note.id.in_(sub))

        return stmt

    async def query(self, p: dict[str, Any]) -> tuple[int, list[Note]]:
        # 显式点名要看 deleted 视同 include_deleted（显式意图优先于默认隔离）
        status = p.get("status") or []
        include_deleted = bool(p.get("include_deleted")) or "deleted" in status
        stmt = self._base_select(include_deleted=include_deleted)
        stmt = self._apply_filters(stmt, {**p, "status": status, "include_deleted": include_deleted})

        total = int(
            (await self.session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        )

        order_by = p.get("order_by", "updated_at")
        descending = p.get("order", "desc") == "desc"
        if order_by == "updated_at":
            # 规格固定序：pinned DESC → updated_at（忽略 order 参数，列表语义）
            stmt = stmt.order_by(Note.pinned.desc(), Note.updated_at.desc(), Note.id.asc())
        else:
            column_obj = getattr(Note, order_by)
            stmt = stmt.order_by(column_obj.desc() if descending else column_obj.asc(), Note.id.asc())

        stmt = stmt.limit(int(p.get("limit", 20))).offset(int(p.get("offset", 0)))
        items = list((await self.session.execute(stmt)).scalars().all())
        return total, items

    async def count_by_affair(self, affair_id: str, *, include_deleted: bool = False) -> int:
        """某事务的关联笔记数（正向视图角标）。只数非删除链接。"""
        stmt = (
            select(func.count())
            .select_from(NoteAffairLink)
            .join(Note, Note.id == NoteAffairLink.note_id)
            .where(
                NoteAffairLink.affair_id == affair_id,
                NoteAffairLink.owner_id == self.owner_id,
            )
        )
        if not include_deleted:
            stmt = stmt.where(Note.status != "deleted")
        return int((await self.session.execute(stmt)).scalar_one())


class LinkRepository:
    """note_affair_links 弱引用仓储（FR-N-04）。"""

    def __init__(self, session, owner_id: str = "") -> None:
        self.session = session
        self.owner_id = owner_id or ""

    def _o(self, stmt: Select) -> Select:
        if not self.owner_id:
            from core.repository import TenantContextError

            raise TenantContextError("note_affair_links 查询缺少 owner_id")
        return stmt.where(NoteAffairLink.owner_id == self.owner_id)

    async def links_of(self, note_id: str) -> list[NoteAffairLink]:
        stmt = self._o(
            select(NoteAffairLink).where(NoteAffairLink.note_id == note_id)
        ).order_by(NoteAffairLink.created_at.asc(), NoteAffairLink.affair_id.asc())
        return list((await self.session.execute(stmt)).scalars().all())

    async def links_of_many(self, note_ids: Sequence[str]) -> dict[str, list[NoteAffairLink]]:
        if not note_ids:
            return {}
        stmt = self._o(
            select(NoteAffairLink).where(NoteAffairLink.note_id.in_(list(note_ids)))
        ).order_by(NoteAffairLink.created_at.asc(), NoteAffairLink.affair_id.asc())
        rows = list((await self.session.execute(stmt)).scalars().all())
        grouped: dict[str, list[NoteAffairLink]] = {}
        for link in rows:
            grouped.setdefault(link.note_id, []).append(link)
        return grouped

    async def notes_for_affair_ids(self, affair_ids: Sequence[str]) -> dict[str, list[str]]:
        """{affair_id: [note_id, ...]} —— 正向视图与 note_count 统计用。"""
        if not affair_ids:
            return {}
        stmt = select(NoteAffairLink.affair_id, NoteAffairLink.note_id).where(
            NoteAffairLink.affair_id.in_(list(affair_ids))
        )
        if self.owner_id:
            stmt = stmt.where(NoteAffairLink.owner_id == self.owner_id)
        rows = (await self.session.execute(stmt)).all()
        grouped: dict[str, list[str]] = {}
        for affair_id, note_id in rows:
            grouped.setdefault(affair_id, []).append(note_id)
        return grouped

    async def add(self, note_id: str, affair_id: str, *, title_snapshot: str, status_snapshot: str, now: datetime) -> None:
        self.session.add(
            NoteAffairLink(
                owner_id=self.owner_id,
                note_id=note_id,
                affair_id=affair_id,
                affair_title_snapshot=(title_snapshot or "")[:200],
                affair_status_snapshot=status_snapshot,
                created_at=timeutil.to_iso(now),
            )
        )
        await self.session.flush()

    async def remove(self, note_id: str, affair_id: str) -> None:
        await self.session.execute(
            delete(NoteAffairLink).where(
                NoteAffairLink.note_id == note_id,
                NoteAffairLink.affair_id == affair_id,
                NoteAffairLink.owner_id == self.owner_id,
            )
        )

    async def remove_all_for_note(self, note_id: str) -> None:
        stmt = delete(NoteAffairLink).where(NoteAffairLink.note_id == note_id)
        if self.owner_id:
            stmt = stmt.where(NoteAffairLink.owner_id == self.owner_id)
        await self.session.execute(stmt)

    # ---- 快照维护（事件订阅方调用；独立事务，见 notes/sync.py） ----
    async def update_status_snapshot(self, affair_ids: Sequence[str], status: str) -> int:
        if not affair_ids:
            return 0
        result = await self.session.execute(
            update(NoteAffairLink)
            .where(NoteAffairLink.affair_id.in_(list(affair_ids)))
            .values(affair_status_snapshot=status)
        )
        return int(result.rowcount or 0)

    async def update_title_snapshot(self, affair_id: str, title: str) -> int:
        result = await self.session.execute(
            update(NoteAffairLink)
            .where(NoteAffairLink.affair_id == affair_id)
            .values(affair_title_snapshot=(title or "")[:200])
        )
        return int(result.rowcount or 0)


class TemplateRepository(BaseRepository[NoteTemplate]):
    model = NoteTemplate

    async def list_templates(
        self, *, category: str | None = None, include_disabled: bool = False
    ) -> list[NoteTemplate]:
        """排序：usage_count DESC → builtin DESC → created_at（FR-N-03 §3.3.2）。"""
        stmt = select(NoteTemplate).where(self._visible())
        if not include_disabled:
            stmt = stmt.where(NoteTemplate.enabled == 1)
        if category:
            # 匹配分类或通用模板（category 为 null）
            stmt = stmt.where((NoteTemplate.category == category) | (NoteTemplate.category.is_(None)))
        stmt = stmt.order_by(
            NoteTemplate.usage_count.desc(), NoteTemplate.builtin.desc(), NoteTemplate.created_at.asc()
        )
        return list((await self.session.execute(stmt)).scalars().all())

    def _visible(self):
        """全局内置模板（owner 为 NULL）与自己的模板都可见，别人的不可见。"""
        return (NoteTemplate.owner_id.is_(None)) | (NoteTemplate.owner_id == self.owner_id)

    async def by_name(self, name: str) -> NoteTemplate | None:
        stmt = select(NoteTemplate).where(NoteTemplate.name == name, self._visible()).limit(1)
        return (await self.session.execute(stmt)).scalars().first()

    async def bump_usage(self, template_id: str, *, now: datetime) -> None:
        await self.session.execute(
            update(NoteTemplate)
            .where(NoteTemplate.id == template_id)
            .values(usage_count=NoteTemplate.usage_count + 1, updated_at=timeutil.to_iso(now))
        )


class NoteTagRepository:
    """note_tags 关联 + 共享 tags 字典访问（轻量表达式，不 import affairs）。"""

    def __init__(self, session, owner_id: str = "") -> None:
        self.session = session
        self.owner_id = owner_id or ""

    def _owner(self) -> str:
        if not self.owner_id:
            from core.repository import TenantContextError

            raise TenantContextError("标签操作缺少 owner_id")
        return self.owner_id

    async def _tag_id_by_name(self, name: str) -> str | None:
        row = (
            await self.session.execute(
                select(_tags.c.id)
                .where(_tags.c.name == name, _tags.c.owner_id == self._owner())
                .limit(1)
            )
        ).first()
        return row[0] if row else None

    async def _get_or_create_tag(self, name: str, *, now: datetime) -> str:
        existing = await self._tag_id_by_name(name)
        if existing is not None:
            return existing
        tag_id = ids_mod.new_id()
        await self.session.execute(
            Insert(_tags).values(
                id=tag_id, owner_id=self._owner(), name=name,
                color=_next_color(), usage_count=0,
                created_at=timeutil.to_iso(now),
            )
        )
        return tag_id

    async def sync_note_tags(self, note_id: str, names: list[str], *, now: datetime) -> None:
        """替换式同步笔记标签（与事务侧同一套字典，名字一致即同一 tag）。"""
        clean: list[str] = []
        seen: set[str] = set()
        for n in names:
            n = (n or "").strip().lstrip("#")
            if n and n not in seen:
                seen.add(n)
                clean.append(n)

        current_ids: set[str] = {
            r[0]
            for r in (
                await self.session.execute(
                    select(NoteTag.tag_id).where(
                        NoteTag.note_id == note_id, NoteTag.owner_id == self._owner()
                    )
                )
            ).all()
        }
        desired_ids: set[str] = set()
        for name in clean:
            desired_ids.add(await self._get_or_create_tag(name, now=now))

        for tag_id in desired_ids - current_ids:
            self.session.add(
                NoteTag(
                    owner_id=self._owner(),
                    note_id=note_id,
                    tag_id=tag_id,
                    created_at=timeutil.to_iso(now),
                )
            )
        if current_ids - desired_ids:
            await self.session.execute(
                delete(NoteTag).where(
                    NoteTag.note_id == note_id,
                    NoteTag.tag_id.in_(list(current_ids - desired_ids)),
                    NoteTag.owner_id == self._owner(),
                )
            )
        await self.session.flush()

    async def remove_all_for_note(self, note_id: str) -> None:
        await self.session.execute(
            delete(NoteTag).where(
                NoteTag.note_id == note_id, NoteTag.owner_id == self._owner()
            )
        )

    async def tag_names_for(self, note_ids: Sequence[str]) -> dict[str, list[str]]:
        if not note_ids:
            return {}
        stmt = (
            select(NoteTag.note_id, _tags.c.name)
            .join(_tags, _tags.c.id == NoteTag.tag_id)
            .where(
                NoteTag.note_id.in_(list(note_ids)),
                NoteTag.owner_id == self._owner(),
            )
            .order_by(_tags.c.name.asc())
        )
        rows = (await self.session.execute(stmt)).all()
        grouped: dict[str, list[str]] = {}
        for note_id, name in rows:
            grouped.setdefault(note_id, []).append(name)
        return grouped

    async def tag_cloud(self, limit: int = 100) -> list[dict[str, Any]]:
        """笔记侧标签云：按 note_tags 实数统计（FR-N-05 侧栏）。"""
        stmt = (
            select(_tags.c.name, func.count(NoteTag.note_id))
            .join(NoteTag, NoteTag.tag_id == _tags.c.id)
            .join(Note, Note.id == NoteTag.note_id)
            .where(Note.status != "deleted", NoteTag.owner_id == self._owner())
            .group_by(_tags.c.name)
            .order_by(func.count(NoteTag.note_id).desc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).all()
        return [{"name": r[0], "count": int(r[1])} for r in rows]


__all__ = [
    "NoteRepository",
    "LinkRepository",
    "TemplateRepository",
    "NoteTagRepository",
    "AFFAIR_SNAPSHOT_GONE",
]
