"""事务引擎服务层（FR-T-01 状态机 / FR-T-02 校验 / FR-T-05 进度推导）。

状态迁移矩阵（规格 §3.1.1，7 条路径）：
    (无) → pending            创建且 start_at > now
    (无) → active             创建且 start_at <= now
    pending → active          now >= start_at（惰性纠正，随查询触发）
    active → archived         is_done=true（reason=done）或 now >= end_at（reason=expired）
    archived → active         取消完成勾选，且 end_at > now（否则 VALIDATION_FAILED）
    任意 → deleted            软删除（级联子事务，取消 pending 提醒，不动笔记）
    deleted → archived        回收站恢复（core 契约：恢复回 archived，不直接回 active）

is_done ⇄ status 双向同步（§3.1.2）：
    置 done=true  → status=archived, archived_at=now, archive_reason=done
    置 status=active → done=false
    到期归档      → done 保持 false，archive_reason=expired（做完了 ≠ 过期了）

双保险归档（§3.1.3）：惰性归档（每次查询事务开头，保证数据正确）为主；
定时扫描（ReminderScheduler / 独立扫描任务，只管通知副作用）为辅。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from core import event_names, ids, tenant_ctx, timeutil
from gateway.errors import Conflict, ValidationFailed
from sqlalchemy import func, select

from . import rank as rank_mod
from . import reminders as reminder_mod
from .models import Affair, Reminder, Subtask
from .repository import (
    AffairRepository,
    ReminderRepository,
    SubtaskRepository,
    TagRepository,
)
from .schemas import TagSpec

MAX_SPAN_DAYS = 366


def _iso(dt: datetime) -> str:
    return timeutil.to_iso(dt)


class AffairService:
    """一次工具调用一个实例（由 tools.py 组装）；Session 边界与 commit 由网关负责。"""

    def __init__(self, session, *, bus, clock, settings, owner_id: str = "") -> None:
        self.session = session
        self.bus = bus
        self.clock = clock
        self.settings = settings
        # v1.0：owner_id 是这条链上唯一的数据边界。所有仓储都由它构造，
        # 因此不需要在几十个业务方法里各写一次 where。未显式传入时取请求上下文
        # （REST 路由走这条路），工具通道则显式传 ctx.owner_id。
        owner_id = owner_id or tenant_ctx.current_user_id()
        self.owner_id = owner_id
        self.repo = AffairRepository(session, owner_id)
        self.subtasks = SubtaskRepository(session, owner_id)
        self.tags = TagRepository(session, owner_id)
        self.reminders = ReminderRepository(session, owner_id)
        self.warnings: list[str] = []

    # ================================================================ 时间与校验（FR-T-02）
    def _parse_time(self, value: str | None, *, field: str) -> datetime:
        try:
            return timeutil.to_utc(value, self.settings.display_timezone)
        except (ValueError, TypeError) as exc:
            raise ValidationFailed(str(exc), fields=[field]) from exc

    def _validate_span(self, start: datetime, end: datetime) -> None:
        if end <= start:
            raise ValidationFailed("结束时间必须晚于开始时间", fields=["end_at"])
        if end - start > timedelta(days=MAX_SPAN_DAYS):
            raise ValidationFailed(f"时间跨度过大（>{MAX_SPAN_DAYS} 天），请确认", fields=["end_at"])

    async def _warn_duplicate_title(self, title: str, start: datetime) -> None:
        same_day = timeutil.to_display(start, self.settings.display_timezone)[:10]
        rows = await self.repo.list(limit=50, order_by="created_at", descending=False)
        for row in rows:
            if row.title == title and row.status != "deleted":
                if timeutil.to_display(timeutil.to_utc(row.start_at), self.settings.display_timezone)[:10] == same_day:
                    self.warnings.append(f"存在同名事务「{title}」（同日），请确认是否重复创建")
                    return

    # ================================================================ 评分（FR-T-04）
    def _recompute_rank(self, affair: Affair, *, now: datetime) -> int:
        affair.rank_score = rank_mod.rank_score(
            level=affair.level,
            end_at=timeutil.to_utc(affair.end_at),
            now=now,
            progress=affair.progress,
            pinned=bool(affair.pinned),
        )
        return affair.rank_score

    # ================================================================ 惰性纠正（FR-T-01 §3.1.3）
    async def lazy_correction(self) -> dict[str, int]:
        """查询事务内的开头执行：① pending→active 到点激活；② 到期归档。"""
        now = self.clock.now_utc()
        now_iso = _iso(now)

        activated_ids: list[str] = []
        pending_rows = await self.repo.list(status=["pending"], limit=500, order_by="start_at", descending=False)
        for a in pending_rows:
            if a.start_at <= now_iso:
                a.status = "active"
                a.updated_at = now_iso
                activated_ids.append(a.id)
        if activated_ids:
            # autoflush=False（M0 设计）：先显式 flush，防止脏对象覆盖后续 Core UPDATE 的结果
            await self.session.flush()
        for aid in activated_ids:
            self.bus.publish(
                event_names.AFFAIR_UPDATED,
                {"affair_id": aid, "changed_fields": ["status"], "from": "pending"},
            )

        archived_ids = await self.repo.archive_expired(now)
        if archived_ids:
            self.bus.publish(
                event_names.AFFAIR_ARCHIVED_BULK,
                {"ids": archived_ids, "reason": "expired"},
            )
            # 到期归档的提醒必须立即取消（不依赖 60s 扫描周期）
            from sqlalchemy import update as sa_update

            await self.session.execute(
                sa_update(Reminder)
                .where(Reminder.affair_id.in_(archived_ids), Reminder.status == "pending")
                .values(status="cancelled")
            )
        return {"activated": len(activated_ids), "expired_archived": len(archived_ids)}

    # ================================================================ 创建（FR-T-02）
    async def create(
        self,
        *,
        title: str,
        level: str,
        category: str,
        start_at: str | None,
        end_at: str | None,
        remark: str | None,
        tag_names: list[str],
        subtask_specs: list[TagSpec],
        pinned: bool,
        reminders_enabled: bool,
        source: str,
    ) -> Affair:
        now = self.clock.now_utc()
        start = self._parse_time(start_at, field="start_at") if start_at else now
        if end_at:
            end = self._parse_time(end_at, field="end_at")
        else:
            end = start + timedelta(hours=int(getattr(self.settings, "default_duration_hours", 24)))
        self._validate_span(start, end)
        await self._warn_duplicate_title(title, start)

        affair = Affair(
            id=ids.new_id(),
            title=title.strip(),
            level=level,
            category=category,
            start_at=_iso(start),
            end_at=_iso(end),
            is_done=0,
            status="pending" if start > now else "active",
            progress=0,
            remark=remark,
            source=source,
            pinned=1 if pinned else 0,
            reminders_enabled=1 if reminders_enabled else 0,
            created_at=_iso(now),
            updated_at=_iso(now),
        )
        await self.repo.add(affair)
        self._recompute_rank(affair, now=now)

        if tag_names:
            await self.tags.sync_affair_tags(affair.id, tag_names, now=now)
        if subtask_specs:
            affair.progress = await self._replace_subtasks(affair, subtask_specs, now=now)

        if await reminder_mod.rebuild_for(
            affair, session=self.session, settings=self.settings, now=now, ids_module=ids
        ):
            pass  # 提醒行数不需要回传

        self.bus.publish(
            event_names.AFFAIR_CREATED,
            {
                "affair_id": affair.id,
                "title": affair.title,
                "level": affair.level,
                "category": affair.category,
                "source": affair.source,
            },
        )
        return affair

    # ================================================================ 更新（FR-T-02 / FR-T-03 / FR-T-05 / FR-T-06）
    async def update(
        self,
        *,
        affair_id: str,
        fields: dict[str, Any],
        tag_names: list[str] | None,
        subtask_specs: list[TagSpec] | None,
    ) -> Affair:
        affair = await self.repo.get_or_404(affair_id)
        if affair.is_deleted:
            raise Conflict("回收站中的事务不能编辑，请先恢复")
        now = self.clock.now_utc()

        start_changed = end_changed = False
        changed: list[str] = []

        if "title" in fields and fields["title"] is not None:
            affair.title = str(fields["title"]).strip()
            changed.append("title")
        if "level" in fields and fields["level"] is not None:
            affair.level = fields["level"]
            changed.append("level")
        if "category" in fields and fields["category"] is not None:
            affair.category = fields["category"]  # 含拖拽跨泳道（FR-T-03）
            changed.append("category")
        if "remark" in fields and fields["remark"] is not None:
            affair.remark = fields["remark"]
            changed.append("remark")
        if "pinned" in fields and fields["pinned"] is not None:
            affair.pinned = 1 if fields["pinned"] else 0
            changed.append("pinned")
        if "reminders_enabled" in fields and fields["reminders_enabled"] is not None:
            affair.reminders_enabled = 1 if fields["reminders_enabled"] else 0
            changed.append("reminders_enabled")

        if fields.get("start_at") is not None:
            start = self._parse_time(fields["start_at"], field="start_at")
            end = timeutil.to_utc(affair.end_at) if not fields.get("end_at") else None
            if end is not None:
                self._validate_span(start, end)
            affair.start_at = _iso(start)
            start_changed = True
            changed.append("start_at")
        if fields.get("end_at") is not None:
            end = self._parse_time(fields["end_at"], field="end_at")
            start = timeutil.to_utc(affair.start_at)
            self._validate_span(start, end)
            affair.end_at = _iso(end)
            end_changed = True
            changed.append("end_at")

        affair.updated_at = _iso(now)
        self._recompute_rank(affair, now=now)

        if tag_names is not None:
            added, removed = await self.tags.sync_affair_tags(affair.id, tag_names, now=now)
            if added or removed:
                changed.append("tags")
        if subtask_specs is not None:
            progress = await self._replace_subtasks(affair, subtask_specs, now=now)
            changed.append("subtasks")
            if progress != affair.progress:
                affair.progress = progress
                affair.updated_at = _iso(self.clock.now_utc())
                self._recompute_rank(affair, now=self.clock.now_utc())
                self.bus.publish(
                    event_names.SUBTASK_UPDATED,
                    {"affair_id": affair.id, "progress": progress},
                )
                if progress == 100:
                    self.warnings.append("全部子项已完成，是否标记本体完成？（非阻断提示）")

        # §3.7.2：start_at / end_at / status 任一变更 → 重建提醒
        if start_changed or end_changed or "reminders_enabled" in changed:
            await reminder_mod.rebuild_for(
                affair, session=self.session, settings=self.settings, now=self.clock.now_utc(), ids_module=ids
            )

        if "pinned" in changed and changed.count("pinned") == 1 and len(changed) == 1:
            self.bus.publish(
                event_names.AFFAIR_PINNED,
                {"affair_id": affair.id, "pinned": bool(affair.pinned)},
            )
        else:
            payload: dict[str, Any] = {
                "affair_id": affair.id,
                "changed_fields": sorted(set(changed)),
            }
            # M4 补丁：标题变更时携带新标题——notes 侧快照同步（FR-N-04 §4.1）
            # 需要在不查 affairs 表的前提下更新 affair_title_snapshot。
            if "title" in changed:
                payload["title"] = affair.title
            self.bus.publish(event_names.AFFAIR_UPDATED, payload)
        return affair

    # ================================================================ 置顶与手动排序（FR-T-10）
    async def set_pinned(self, affair_id: str, pinned: bool) -> Affair:
        """置顶 / 取消置顶（上限 `pin_max_count`，默认 5）。

        配额只统计 pending/active：归档件在主列表里看不到、也就点不到「取消置顶」，
        若让它占配额，用户会被一条自己看不见的事务长期堵住置顶位。
        """
        affair = await self.repo.get_or_404(affair_id)
        if pinned and not affair.pinned:
            count = (
                await self.session.execute(
                    select(func.count())
                    .select_from(Affair)
                    .where(Affair.pinned == 1, Affair.status.in_(("pending", "active")))
                )
            ).scalar_one()
            limit = int(getattr(self.settings, "pin_max_count", 5))
            if int(count) >= limit:
                raise Conflict(f"置顶已达上限 {limit} 条，请先取消其他置顶")
        affair.pinned = 1 if pinned else 0
        affair.updated_at = _iso(self.clock.now_utc())
        self.bus.publish(
            event_names.AFFAIR_PINNED,
            {"affair_id": affair.id, "pinned": bool(affair.pinned)},
        )
        return affair

    async def reorder(
        self,
        ids_in_order: list[str],
        *,
        category: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        """按传入顺序重排 `sort_weight`（FR-T-10 §2.6.1）。

        权重策略：`(index + 1) × step`（默认 step=1000）。
        规格里的「中间插入取中值、间隙耗尽再归一化」是针对**局部插入**的优化；
        这里直接整列重算 —— 一次拖拽最坏也就几十行 UPDATE，换来的是「永远不会出现
        权重耗尽」和「顺序完全可预测」。代价是并发拖拽会互相覆盖，单机单用户场景可接受。

        跨泳道：同时改 `category`，等价于 FR-T-03 的拖拽换分类。
        置顶区：`pinned=True/False` 批量生效（拖进置顶区自动置顶）。
        """
        if not ids_in_order:
            raise ValidationFailed("ids 不能为空")
        if len(set(ids_in_order)) != len(ids_in_order):
            raise ValidationFailed("ids 存在重复项")

        step = int(getattr(self.settings, "sort_weight_step", 1000))
        now = self.clock.now_utc()
        rows = (
            await self.session.execute(select(Affair).where(Affair.id.in_(ids_in_order)))
        ).scalars().all()
        found = {a.id: a for a in rows}
        missing = [i for i in ids_in_order if i not in found]
        if missing:
            raise ValidationFailed(f"事务不存在：{','.join(missing[:5])}")

        if pinned:
            newly = sum(1 for a in rows if not a.pinned)
            if newly:
                count = (
                    await self.session.execute(
                        select(func.count())
                        .select_from(Affair)
                        .where(Affair.pinned == 1, Affair.status != "deleted")
                    )
                ).scalar_one()
                limit = int(getattr(self.settings, "pin_max_count", 5))
                if int(count) + newly > limit:
                    raise Conflict(f"置顶已达上限 {limit} 条，请先取消其他置顶")

        weights: dict[str, int] = {}
        for index, affair_id in enumerate(ids_in_order):
            affair = found[affair_id]
            affair.sort_weight = (index + 1) * step
            affair.updated_at = _iso(now)
            if category is not None:
                affair.category = category
            if pinned is not None:
                affair.pinned = 1 if pinned else 0
            weights[affair_id] = affair.sort_weight

        self.bus.publish(
            event_names.AFFAIR_UPDATED,
            {"affair_id": ids_in_order[0], "changed_fields": ["sort_weight"]},
        )
        return {
            "updated": len(ids_in_order),
            "step": step,
            "weights": weights,
            "category": category,
            "pinned": pinned,
        }

    # ================================================================ 完成勾选（FR-T-01 §3.1.2）
    async def set_done(self, affair_id: str, done: bool) -> Affair:
        affair = await self.repo.get_or_404(affair_id)
        if affair.is_deleted:
            raise Conflict("回收站中的事务不能勾选完成，请先恢复")
        now = self.clock.now_utc()

        if done:
            # 置 done=true ⇒ status=archived, archived_at=now, reason=done
            if affair.status == "archived" and affair.archive_reason == "done":
                affair.updated_at = _iso(now)
                return affair  # 幂等：重复勾选不重复迁移
            affair.is_done = 1
            affair.status = "archived"
            affair.archive_reason = "done"
            affair.archived_at = _iso(now)
            affair.updated_at = _iso(now)
            await self._cancel_reminders(affair)
            self.bus.publish(
                event_names.AFFAIR_ARCHIVED,
                {"affair_id": affair.id, "reason": "done"},
            )
        else:
            if affair.is_done != 1 and affair.status == "active":
                affair.updated_at = _iso(now)
                return affair  # 幂等：取消一个未完成的勾选
            if timeutil.to_utc(affair.end_at) <= now:
                raise ValidationFailed(
                    "已过期，请修改结束时间后再重新激活", fields=["end_at"]
                )
            affair.is_done = 0
            affair.status = "active"
            affair.archive_reason = None
            affair.archived_at = None
            affair.updated_at = _iso(now)
            self._recompute_rank(affair, now=now)
            await reminder_mod.rebuild_for(
                affair, session=self.session, settings=self.settings, now=now, ids_module=ids
            )
            self.bus.publish(
                event_names.AFFAIR_UPDATED,
                {"affair_id": affair.id, "changed_fields": ["is_done", "status"], "from": "archived"},
            )
        return affair

    # ================================================================ 删除 / 恢复（FR-T-07 + core 契约）
    async def delete(
        self, ids: list[str], *, hard: bool, reason: str | None, actor: str
    ) -> dict[str, Any]:
        now = self.clock.now_utc()
        deleted, missing = [], []
        for affair_id in ids:
            affair = await self.repo.get(affair_id, include_deleted=True)
            if affair is None:
                missing.append(affair_id)
                continue
            if hard:
                await self._hard_delete(affair)
            else:
                if affair.is_deleted:
                    continue  # 已在回收站，不重复处理
                self.repo.soft_delete(affair, actor=actor, reason=reason, now=now)
                affair.updated_at = _iso(now)
                await self._cascade_soft_delete(affair, now=now)
                await self._cancel_reminders(affair)
            deleted.append(affair_id)
            self.bus.publish(
                event_names.AFFAIR_DELETED,
                {"affair_id": affair_id, "actor_type": actor, "hard": hard},
            )
        return {"deleted": deleted, "missing": missing, "hard": hard}

    async def restore(self, ids: list[str]) -> dict[str, Any]:
        now = self.clock.now_utc()
        restored, missing, skipped = [], [], []
        for affair_id in ids:
            affair = await self.repo.get(affair_id, include_deleted=True)
            if affair is None:
                missing.append(affair_id)
                continue
            if not affair.is_deleted:
                skipped.append(affair_id)
                continue
            self.repo.restore(affair, now=now)  # → archived（core 契约）
            affair.updated_at = _iso(now)
            # 子事务一并恢复；子事务无 archived 语义，恢复后直接回 active
            subs = await self.subtasks.list_for_affair(affair_id, include_deleted=True)
            for s in subs:
                if s.is_deleted:
                    self.subtasks.restore(s, now=now)
                    s.status = "active"
                    s.updated_at = _iso(now)
            restored.append(affair_id)
            self.bus.publish(event_names.AFFAIR_RESTORED, {"affair_id": affair_id})
        return {"restored": restored, "missing": missing, "skipped": skipped}

    # ================================================================ 子事务（FR-T-05）
    async def _replace_subtasks(
        self, affair: Affair, specs: list[TagSpec], *, now: datetime
    ) -> int:
        max_n = int(getattr(self.settings, "max_subtasks_per_affair", 50))
        if len(specs) > max_n:
            raise ValidationFailed(
                f"子事务上限 {max_n} 条（FR-T-05）", fields=["set_subtasks"]
            )
        existing = {s.id: s for s in await self.subtasks.list_for_affair(affair.id, include_deleted=True)}
        keep_ids = {sp.id for sp in specs if sp.id}

        # 不在新清单里的 → 软删除（含恢复项再次软删的幂等处理）
        for sub in existing.values():
            if sub.id not in keep_ids and not sub.is_deleted:
                self.subtasks.soft_delete(sub, actor="system", reason="replaced", now=now)
                sub.updated_at = _iso(now)

        for order, sp in enumerate(specs):
            if sp.id and sp.id in existing:
                sub = existing[sp.id]
                if sub.is_deleted:  # 恢复被移除后又加回的项
                    self.subtasks.restore(sub, now=now)
                    sub.status = "active"
                sub.title = sp.title
                sub.is_done = 1 if sp.is_done else 0
                sub.sort_order = sp.sort_order if sp.sort_order else order
                sub.updated_at = _iso(now)
            else:
                self.session.add(
                    Subtask(
                        id=ids.new_id(),
                        affair_id=affair.id,
                        title=sp.title,
                        is_done=1 if sp.is_done else 0,
                        sort_order=sp.sort_order if sp.sort_order else order,
                        status="active",
                        created_at=_iso(now),
                        updated_at=_iso(now),
                    )
                )
        await self.session.flush()
        return (await self.subtasks.counts(affair.id))["progress"]

    # ================================================================ 私有
    async def _cancel_reminders(self, affair: Affair) -> int:
        return await self.reminders.cancel_pending_for(affair.id)

    async def _cascade_soft_delete(self, affair: Affair, *, now: datetime) -> None:
        subs = await self.subtasks.list_for_affair(affair.id)
        for s in subs:
            self.subtasks.soft_delete(s, actor="system", reason="affair_deleted", now=now)
            s.updated_at = _iso(now)

    async def _hard_delete(self, affair: Affair) -> None:
        """物理删除仅 user 可达（网关鉴权段拦截 AI）。清理一切关联。"""
        from sqlalchemy import delete as sa_delete

        await self.session.execute(
            sa_delete(Subtask).where(Subtask.affair_id == affair.id)
        )
        from .models import AffairTag

        await self.session.execute(
            sa_delete(AffairTag).where(AffairTag.affair_id == affair.id)
        )
        await self.session.execute(
            sa_delete(Reminder).where(Reminder.affair_id == affair.id)
        )
        await self.repo.delete(affair)
