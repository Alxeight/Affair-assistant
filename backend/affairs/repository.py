"""事务引擎仓储层（FR-CORE-01 §3.1.1：数据读写与查询构造，不含业务判断）。

关键点：
- archive_expired 是「双保险归档」的主机制，供 Service 在每次查询事务内开头调用；
- query() 承载 FR-T-03/04 的排序与多维筛选（标签 AND、has_subtasks、FTS 关键字）；
- 软删除隔离由 BaseRepository._select 统一保证，本层不重复写 where。
"""

from __future__ import annotations

import itertools
import threading
from datetime import datetime
from typing import Any, Sequence

from sqlalchemy import Select, delete, exists, func, select, update

from core import tenant_ctx, timeutil
from core.repository import BaseRepository

from .models import Affair, AffairTag, Reminder, Subtask, Tag

STATUS_ACTIVE_LIKE = ("pending", "active")


class AffairRepository(BaseRepository[Affair]):
    model = Affair

    # ------------------------------------------------------------ 惰性归档（FR-T-01 §3.1.3）
    async def archive_expired(self, now: datetime) -> list[str]:
        """把 end_at 已过期且仍在 pending/active 的事务批量归档，返回受影响 id 列表。

        定长 32 字符的 UTC 存储串保证 `end_at <= :now` 的字符串比较是正确的时间比较。
        v1.0：只归档当前用户名下的事务 —— 这是 UPDATE 语句，跨用户执行会改动别人的数据。
        """
        now_iso = timeutil.to_iso(now)
        stmt = select(Affair.id).where(
            Affair.end_at <= now_iso,
            Affair.status.in_(list(STATUS_ACTIVE_LIKE)),
        )
        stmt = self._scope(stmt)
        rows = (await self.session.execute(stmt)).scalars().all()
        ids = list(rows)
        if not ids:
            return []
        await self.session.execute(
            update(Affair)
            .where(Affair.id.in_(ids))
            .values(
                status="archived",
                archive_reason="expired",
                archived_at=now_iso,
                updated_at=now_iso,
            )
        )
        return ids

    # ------------------------------------------------------------ 多维查询（FR-T-03 / §5 affair.query）
    def _base_select(self, *, include_deleted: bool) -> Select[tuple[Affair]]:
        stmt = select(Affair)
        if not include_deleted:
            stmt = stmt.where(Affair.status != "deleted")
        # 租户边界：所有 query 都从这里出发，因此这一处就是事务列表的隔离点
        return self._scope(stmt)

    def _apply_filters(self, stmt: Select, p: dict[str, Any]) -> Select:
        if p.get("ids"):
            # M3 补丁（B1）：按 ID 精确取。会议室绑定 2 条事务后必须能原样取回，
            # 否则 AI 只能靠标题猜。空列表视为「无约束」以外的东西由调用方保证。
            stmt = stmt.where(Affair.id.in_(list(p["ids"])))
        if p.get("levels"):
            stmt = stmt.where(Affair.level.in_(p["levels"]))
        if p.get("categories"):
            stmt = stmt.where(Affair.category.in_(p["categories"]))
        if p.get("source"):
            stmt = stmt.where(Affair.source.in_(p["source"]))
        if p.get("pinned") is not None:
            stmt = stmt.where(Affair.pinned == (1 if p["pinned"] else 0))
        if p.get("end_from"):
            stmt = stmt.where(Affair.end_at >= timeutil.to_iso(p["end_from"]))
        if p.get("end_to"):
            stmt = stmt.where(Affair.end_at <= timeutil.to_iso(p["end_to"]))

        status = p.get("status")
        if status:
            stmt = stmt.where(Affair.status.in_(list(status)))

        if p.get("keyword_ids") is not None:  # FTS 命中（空列表 = 无命中）
            if not p["keyword_ids"]:
                stmt = stmt.where(Affair.id == "__fts_no_hit__")
            else:
                stmt = stmt.where(Affair.id.in_(p["keyword_ids"]))

        if p.get("tags"):
            names = [n for n in p["tags"] if n]
            if names:
                sub = (
                    select(AffairTag.affair_id)
                    .join(Tag, Tag.id == AffairTag.tag_id)
                    .where(
                        Tag.name.in_(names),
                        AffairTag.owner_id == self._require_owner(),
                    )
                    .group_by(AffairTag.affair_id)
                    .having(func.count(func.distinct(Tag.name)) == len(names))
                )
                stmt = stmt.where(Affair.id.in_(sub))

        if p.get("has_subtasks") is True:
            sub = (
                select(1)
                .where(
                    Subtask.affair_id == Affair.id,
                    Subtask.status != "deleted",
                )
                .limit(1)
            )
            stmt = stmt.where(exists(sub))
        elif p.get("has_subtasks") is False:
            sub = (
                select(1)
                .where(
                    Subtask.affair_id == Affair.id,
                    Subtask.status != "deleted",
                )
                .limit(1)
            )
            stmt = stmt.where(~exists(sub))

        return stmt

    async def query(self, p: dict[str, Any]) -> tuple[int, list[Affair]]:
        # 显式点名要看 deleted 视同 include_deleted（显式意图优先于默认隔离）
        status = p.get("status") or []
        include_deleted = bool(p.get("include_deleted")) or "deleted" in status
        stmt = self._base_select(include_deleted=include_deleted)
        stmt = self._apply_filters(stmt, {**p, "status": status, "include_deleted": include_deleted})

        total = (await self.session.execute(
            select(func.count()).select_from(stmt.subquery())
        )).scalar_one()

        order_by = p.get("order_by", "rank_score")
        descending = p.get("order", "desc") == "desc"
        if order_by == "rank_score":
            # 规格固定序：pinned DESC, rank_score DESC, end_at ASC, id ASC（忽略 order 参数）
            stmt = stmt.order_by(
                Affair.pinned.desc(), Affair.rank_score.desc(), Affair.end_at.asc(), Affair.id.asc()
            )
        elif order_by == "manual":
            # FR-T-10 手动序：置顶区在前，区按拖拽权重，未拖过的（权重相同）按更新时间。
            stmt = stmt.order_by(
                Affair.pinned.desc(),
                Affair.sort_weight.asc(),
                Affair.updated_at.desc(),
                Affair.id.asc(),
            )
        else:
            column = getattr(Affair, order_by)
            stmt = stmt.order_by(column.desc() if descending else column.asc(), Affair.id.asc())

        stmt = stmt.limit(int(p.get("limit", 20))).offset(int(p.get("offset", 0)))
        items = list((await self.session.execute(stmt)).scalars().all())
        return int(total), items

    # ------------------------------------------------------------ 汇总（供视图与 stats）
    async def subtask_stats(self, affair_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """{affair_id: {total, done}}，一次 IN 查询避免 N+1。"""
        if not affair_ids:
            return {}
        stmt = (
            select(
                Subtask.affair_id,
                func.count().label("total"),
                func.sum(Subtask.is_done).label("done"),
            )
            .where(
                Subtask.affair_id.in_(list(affair_ids)),
                Subtask.status != "deleted",
                Subtask.owner_id == self._require_owner(),
            )
            .group_by(Subtask.affair_id)
        )
        rows = (await self.session.execute(stmt)).all()
        return {
            r[0]: {"total": int(r[1] or 0), "done": int(r[2] or 0)} for r in rows
        }

    async def tag_names_for(self, affair_ids: Sequence[str]) -> dict[str, list[str]]:
        if not affair_ids:
            return {}
        stmt = (
            select(AffairTag.affair_id, Tag.name)
            .join(Tag, Tag.id == AffairTag.tag_id)
            .where(
                AffairTag.affair_id.in_(list(affair_ids)),
                AffairTag.owner_id == self._require_owner(),
            )
            .order_by(Tag.name.asc())
        )
        rows = (await self.session.execute(stmt)).all()
        grouped: dict[str, list[str]] = {}
        for affair_id, name in rows:
            grouped.setdefault(affair_id, []).append(name)
        return grouped


class SubtaskRepository(BaseRepository[Subtask]):
    model = Subtask

    async def list_for_affair(self, affair_id: str, *, include_deleted: bool = False) -> list[Subtask]:
        stmt = self._select(include_deleted).where(Subtask.affair_id == affair_id)
        stmt = stmt.order_by(Subtask.sort_order.asc(), Subtask.created_at.asc())
        return list((await self.session.execute(stmt)).scalars().all())

    async def counts(self, affair_id: str) -> dict[str, int]:
        """进度推导（FR-T-05）：progress = round(done/total*100)。"""
        stmt = (
            select(func.count().label("total"), func.sum(Subtask.is_done).label("done"))
            .where(
                Subtask.affair_id == affair_id,
                Subtask.status != "deleted",
                Subtask.owner_id == self._require_owner(),
            )
        )
        row = (await self.session.execute(stmt)).one()
        total, done = int(row[0] or 0), int(row[1] or 0)
        progress = round(done / total * 100) if total else 0
        return {"total": total, "done": done, "progress": progress}


class TagRepository:
    """标签字典仓储。tags 无软删除，但 v1.0 起按用户隔离。

    改这一层的直接原因：tags.name 原来是全局唯一。多用户后 A 建了「客户」，
    B 再建同名标签会撞唯一约束。现在唯一性降到 (owner_id, name)，
    所以每一次读写都必须带 owner，否则 B 的 get_by_name("客户") 会取到 A 的标签行。
    """

    def __init__(self, session, owner_id: str = "") -> None:
        self.session = session
        self.owner_id = owner_id or tenant_ctx.current_user_id()

    def _owner(self) -> str:
        if not self.owner_id:
            from core.repository import TenantContextError

            raise TenantContextError("标签操作缺少 owner_id")
        return self.owner_id

    async def get_by_name(self, name: str) -> Tag | None:
        row = (
            await self.session.execute(
                select(Tag).where(Tag.name == name, Tag.owner_id == self._owner())
            )
        ).scalar_one_or_none()
        return row

    async def get_or_create(self, name: str, *, color: str, now: datetime) -> Tag:
        tag = await self.get_by_name(name)
        if tag is None:
            tag = Tag(
                id=_new_tag_id(),
                owner_id=self._owner(),
                name=name,
                color=color,
                created_at=timeutil.to_iso(now),
            )
            self.session.add(tag)
            await self.session.flush()
        return tag

    async def sync_affair_tags(
        self, affair_id: str, names: list[str], *, now: datetime
    ) -> tuple[list[str], list[str]]:
        """替换式同步事务标签。返回 (added_names, removed_names)。usage_count 事后按链接数重算。"""
        clean = []
        seen = set()
        for n in names:
            n = (n or "").strip().lstrip("#")
            if n and n not in seen:
                seen.add(n)
                clean.append(n)

        current = {
            r[0]: r[1]
            for r in (
                await self.session.execute(
                    select(Tag.name, AffairTag.tag_id)
                    .join(AffairTag, AffairTag.tag_id == Tag.id)
                    .where(
                        AffairTag.affair_id == affair_id,
                        AffairTag.owner_id == self._owner(),
                    )
                )
            ).all()
        }

        added, removed = [], []
        for name in clean:
            if name not in current:
                tag = await self.get_or_create(name, color=_next_color(), now=now)
                self.session.add(
                    AffairTag(
                        affair_id=affair_id,
                        tag_id=tag.id,
                        owner_id=self._owner(),
                        created_at=timeutil.to_iso(now),
                    )
                )
                added.append(name)
        for name, tag_id in current.items():
            if name not in clean:
                await self.session.execute(
                    delete(AffairTag).where(
                        AffairTag.affair_id == affair_id,
                        AffairTag.tag_id == tag_id,
                        AffairTag.owner_id == self._owner(),
                    )
                )
                removed.append(name)

        if added or removed:
            await self.session.flush()  # autoflush=False：先落链接再数数
            await self.refresh_usage_counts(clean + list(current.keys()))
        return added, removed

    async def refresh_usage_counts(self, names: list[str]) -> None:
        """usage_count 以链接实数为准重算，避免删除/恢复路径上的计数漂移（FR-T-06）。"""
        if not names:
            return
        owner = self._owner()
        counts = {
            r[0]: int(r[1])
            for r in (
                await self.session.execute(
                    select(AffairTag.tag_id, func.count())
                    .join(Tag, Tag.id == AffairTag.tag_id)
                    .where(Tag.name.in_(names), AffairTag.owner_id == owner)
                    .group_by(AffairTag.tag_id)
                )
            ).all()
        }
        tags = list(
            (
                await self.session.execute(
                    select(Tag).where(Tag.name.in_(names), Tag.owner_id == owner)
                )
            )
            .scalars()
            .all()
        )
        for tag in tags:
            tag.usage_count = counts.get(tag.id, 0)

    async def list_cloud(self, limit: int = 100) -> list[Tag]:
        stmt = (
            select(Tag)
            .where(Tag.owner_id == self._owner())
            .order_by(Tag.usage_count.desc(), Tag.created_at.asc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())


class ReminderRepository(BaseRepository[Reminder]):
    model = Reminder

    async def cancel_pending_for(self, affair_id: str, *, reason: str = "rebuild") -> int:
        result = await self.session.execute(
            update(Reminder)
            .where(
                Reminder.affair_id == affair_id,
                Reminder.status == "pending",
                Reminder.owner_id == self._require_owner(),
            )
            .values(status="cancelled")
        )
        return int(result.rowcount or 0)

    async def due(self, now: datetime, *, limit: int = 100) -> list[Reminder]:
        """后台扫描：刻意跨用户。调用方是全局调度器，它需要一次取出所有人的到期提醒。

        这是本模块唯一一个合法的跨租户查询，因此不加 owner 条件 —— 而且必须
        显式标注出来，否则以后有人照抄这个方法时会以为过滤条件只是"忘了写"。
        """
        stmt = (
            select(Reminder)
            .where(Reminder.status == "pending", Reminder.trigger_at <= timeutil.to_iso(now))
            .order_by(Reminder.trigger_at.asc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def last_sent_at(self, affair_id: str, now: datetime, *, owner_id: str = "") -> str | None:
        """5 分钟打扰合并（FR-T-07 §3.7.4）：查该事务最近一次已发送时刻。

        owner_id 可由后台调度器显式传入（它手上已有一整行数据，不必再查一次）。
        """
        owner = owner_id or self._require_owner()
        stmt = (
            select(func.max(Reminder.sent_at))
            .where(
                Reminder.affair_id == affair_id,
                Reminder.status == "sent",
                Reminder.owner_id == owner,
            )
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()


def _new_tag_id() -> str:
    from core import ids

    return ids.new_id()


_PALETTE = (
    "#534AB7", "#1D9E75", "#D85A30", "#993556", "#185FA5",
    "#BA7517", "#E24B4A", "#5F5E5A", "#7F77DD", "#0F6E56",
)


def _next_color() -> str:
    """预设调色板轮询分配（FR-T-06）：无状态轮询，同一毫秒也取到不同色。"""
    import itertools
    import threading

    with _PALETTE_LOCK:
        counter = next(_PALETTE_COUNTER)
    return _PALETTE[counter % len(_PALETTE)]


_PALETTE_COUNTER = itertools.count()
_PALETTE_LOCK = threading.Lock()
