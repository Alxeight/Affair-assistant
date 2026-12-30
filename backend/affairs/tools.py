"""affair.* 工具（模块规格 03 §5 契约，7 个）。

权限与写性质在装饰器上声明，网关五段流水线负责执行：
- affair.create / update / delete / set_done → user+ai，写
- affair.query / stats → user+ai，读
- affair.restore → 仅 user（AI 不得从回收站恢复）
- affair.delete → forbid_ai_hard=True（AI 物理删除在鉴权段拦截）

工具不写业务规则，全部转交 AffairService。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from core import timeutil
from gateway.errors import ValidationFailed
from gateway.registry import ToolContext, register_tool
from gateway.schemas import Actor
from sqlalchemy import func, select

from . import fts as fts_mod
from .models import Affair
from .repository import AffairRepository
from .schemas import (
    AffairCreateParams,
    AffairDeleteParams,
    AffairPinParams,
    AffairQueryParams,
    AffairReorderParams,
    AffairRestoreParams,
    AffairSetDoneParams,
    AffairStatsParams,
    AffairSubtasksParams,
    AffairUpdateParams,
    affair_view,
)
from .service import AffairService


def _service(ctx: ToolContext) -> AffairService:
    return AffairService(
        ctx.session,
        bus=ctx.bus,
        clock=ctx.clock,
        settings=ctx.settings,
        owner_id=ctx.owner_id,
    )


async def _note_count(ctx: ToolContext, affair_id: str) -> int:
    """M4：经网关内部通道查笔记数（notes 模块已落地；无网关时保持 0 占位）。

    _internal=True：聚合取数不重复审计/限流——外层 affair.* 调用已完整记录；
    且避免内部审计写库与外层未提交写锁在 SQLite WAL 单写者下互锁。
    """
    gateway = getattr(ctx, "gateway", None)
    if gateway is None:
        return 0
    env = await gateway.invoke(
        "note.query",
        {"related_affair_id": affair_id, "limit": 1, "resolve_affairs": False},
        Actor(type=ctx.actor_type, id=ctx.actor_id),
        _internal=True,
    )
    if not env.ok:
        return 0
    return int(env.data.get("total") or 0)


async def _enrich(ctx: ToolContext, affair: Affair) -> dict[str, Any]:
    """单条视图的聚合字段：剩余小时 / 标签 / 子事务统计（与 query 返回项同构）。"""
    repo = AffairRepository(ctx.session, ctx.owner_id)
    stats = await repo.subtask_stats([affair.id])
    tags_map = await repo.tag_names_for([affair.id])
    now = ctx.clock.now_utc()
    return {
        "hours_left": round((timeutil.to_utc(affair.end_at) - now).total_seconds() / 3600, 2),
        "tags": tags_map.get(affair.id, []),
        "subtasks": stats.get(affair.id, {"total": 0, "done": 0}),
        "note_count": await _note_count(ctx, affair.id),  # M4 起真实计数（原占位 0）
    }


# ---------------------------------------------------------------- create
@register_tool(
    "affair.create",
    "创建事务（六字段 + 标签 + 子事务 + 默认提醒；同日同名仅告警不拒绝）",
    params_model=AffairCreateParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def affair_create(ctx: ToolContext, params: AffairCreateParams) -> dict[str, Any]:
    svc = _service(ctx)
    affair = await svc.create(
        title=params.title,
        level=params.level,
        category=params.category,
        start_at=params.start_at,
        end_at=params.end_at,
        remark=params.remark,
        tag_names=params.tags,
        subtask_specs=params.subtasks,
        pinned=params.pinned,
        reminders_enabled=params.reminders_enabled,
        source="ai" if ctx.is_ai else "manual",
    )
    ctx.affected = 1
    ctx.warnings.extend(svc.warnings)
    return affair_view(affair, ctx.settings.display_timezone, extra=await _enrich(ctx, affair))


# ---------------------------------------------------------------- update
@register_tool(
    "affair.update",
    "修改事务字段（时间变更自动重建提醒；AI 修改非 AI 创建的数据会在响应中标注）",
    params_model=AffairUpdateParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def affair_update(ctx: ToolContext, params: AffairUpdateParams) -> dict[str, Any]:
    svc = _service(ctx)
    affair = await svc.update(
        affair_id=params.id,
        fields={
            "title": params.title,
            "level": params.level,
            "category": params.category or params.category_move,
            "remark": params.remark,
            "pinned": params.pinned,
            "reminders_enabled": params.reminders_enabled,
            "start_at": params.start_at,
            "end_at": params.end_at,
        },
        tag_names=params.tags,
        subtask_specs=params.set_subtasks,
    )
    ctx.affected = 1
    ctx.warnings.extend(svc.warnings)
    if ctx.is_ai and affair.source != "ai":
        # FR §5：AI 改非 AI 数据 → 响应标注；审计行天然记录 actor=ai 可事后追踪
        ctx.warnings.append("AI 修改了非 AI 创建的数据，已高亮记录")
    return affair_view(affair, ctx.settings.display_timezone, extra=await _enrich(ctx, affair))


# ---------------------------------------------------------------- query
@register_tool(
    "affair.query",
    "多维查询（默认 pending+active；keyword 走 FTS 全文检索；含惰性归档纠正）",
    params_model=AffairQueryParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def affair_query(ctx: ToolContext, params: AffairQueryParams) -> dict[str, Any]:
    svc = _service(ctx)
    correction = await svc.lazy_correction()
    repo = AffairRepository(ctx.session, ctx.owner_id)

    keyword_ids: list[str] | None = None
    if params.keyword:
        keyword_ids = await fts_mod.search_ids_with_session(
            ctx.session, params.keyword, limit=500
        )

    # 规格 §5：status 默认 ["pending","active"]；但 FR-T-08 要求检索结果含归档数据
    # —— 带 keyword 且未显式指定 status 时，自动放宽为三态（回收站仍默认隔离）。
    # M3 补丁（B1）：带 ids 时同样放宽 —— 会议室绑定的可能是已完成/已归档的事务，
    # 被状态过滤掉就等于「绑了看不见」，讨论必然跑偏。
    if params.status:
        status_filter = params.status
    elif params.keyword or params.ids:
        status_filter = ["pending", "active", "archived"]
    else:
        status_filter = ["pending", "active"]

    # ids 精确取时不能被默认 limit=20 截断（绑定 30 条也要全取回）
    limit = params.limit
    if params.ids:
        limit = min(200, max(limit, len(params.ids)))

    total, items = await repo.query(
        {
            "ids": params.ids,
            "levels": params.levels,
            "categories": params.categories,
            "tags": params.tags,
            "status": status_filter,
            "pinned": params.pinned,
            "end_from": params.end_from,
            "end_to": params.end_to,
            "source": params.source,
            "has_subtasks": params.has_subtasks,
            "keyword_ids": keyword_ids,
            "order_by": params.order_by,
            "order": params.order,
            "limit": limit,
            "offset": params.offset,
            "include_deleted": params.include_deleted,
        }
    )

    # §3.4.3 缓存策略：当前页数据重算评分（≤5000 条规模下等价于全量重算的覆盖率）
    now = ctx.clock.now_utc()
    for a in items:
        svc._recompute_rank(a, now=now)
    await ctx.session.flush()

    views = []
    ids = [a.id for a in items]
    sub_stats = await repo.subtask_stats(ids)
    tags_map = await repo.tag_names_for(ids)
    # M4：note_count 逐条经内部通道取数（外层会话可能持有未提交写锁，
    # 内部通道不写库故无 WAL 互锁；页面 ≤200 条时开销可控）
    note_counts = {a.id: await _note_count(ctx, a.id) for a in items}
    for a in items:
        views.append(
            affair_view(
                a,
                ctx.settings.display_timezone,
                extra={
                    "hours_left": round(
                        (timeutil.to_utc(a.end_at) - now).total_seconds() / 3600, 2
                    ),
                    "tags": tags_map.get(a.id, []),
                    "subtasks": sub_stats.get(a.id, {"total": 0, "done": 0}),
                    "note_count": note_counts.get(a.id, 0),
                },
            )
        )
    if correction["activated"] or correction["expired_archived"]:
        ctx.warnings.append(
            f"本次查询触发惰性纠正：激活 {correction['activated']} 条，到期归档 {correction['expired_archived']} 条"
        )
    return {"total": total, "count": len(views), "items": views}


# ---------------------------------------------------------------- set_done
@register_tool(
    "affair.set_done",
    "勾选完成 / 取消完成（status⇄is_done 双向同步；过期件取消完成需先改结束时间）",
    params_model=AffairSetDoneParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def affair_set_done(ctx: ToolContext, params: AffairSetDoneParams) -> dict[str, Any]:
    svc = _service(ctx)
    affair = await svc.set_done(params.id, params.done)
    ctx.affected = 1
    ctx.warnings.extend(svc.warnings)
    return affair_view(affair, ctx.settings.display_timezone, extra=await _enrich(ctx, affair))


# ---------------------------------------------------------------- delete
@register_tool(
    "affair.delete",
    "批量删除事务（软删除为主，级联子事务、取消提醒、保留关联笔记；AI 禁物理删除）",
    params_model=AffairDeleteParams,
    allowed_actors=("user", "ai"),
    write=True,
    forbid_ai_hard=True,
)
async def affair_delete(ctx: ToolContext, params: AffairDeleteParams) -> dict[str, Any]:
    if ctx.is_ai and not (params.reason or "").strip():
        raise ValidationFailed("AI 删除必须填写理由", fields=["reason"])
    svc = _service(ctx)
    result = await svc.delete(
        params.ids, hard=params.hard, reason=params.reason, actor=ctx.actor_id
    )
    ctx.affected = len(result["deleted"])
    return result


# ---------------------------------------------------------------- restore
@register_tool(
    "affair.restore",
    "从回收站恢复（仅 user；恢复后回到 archived，需显式重新激活）",
    params_model=AffairRestoreParams,
    allowed_actors=("user",),
    write=True,
)
async def affair_restore(ctx: ToolContext, params: AffairRestoreParams) -> dict[str, Any]:
    svc = _service(ctx)
    result = await svc.restore(params.ids)
    ctx.affected = len(result["restored"])
    return result


# ---------------------------------------------------------------- pin / reorder（FR-T-10）
@register_tool(
    "affair.pin",
    "置顶 / 取消置顶（上限读配置 PIN_MAX_COUNT，默认 5）",
    params_model=AffairPinParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def affair_pin(ctx: ToolContext, params: AffairPinParams) -> dict[str, Any]:
    affair = await _service(ctx).set_pinned(params.id, params.pinned)
    ctx.affected = 1
    return {"id": affair.id, "pinned": bool(affair.pinned)}


@register_tool(
    "affair.reorder",
    "按给定顺序重排（拖拽落点）；可同时改分类（跨泳道）或置顶（拖进置顶区）",
    params_model=AffairReorderParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def affair_reorder(ctx: ToolContext, params: AffairReorderParams) -> dict[str, Any]:
    result = await _service(ctx).reorder(
        params.ids, category=params.category, pinned=params.pinned
    )
    ctx.affected = int(result["updated"])
    return result


# ---------------------------------------------------------------- stats
@register_tool(
    "affair.stats",
    "数据看板聚合（分类分布 / 等级完成度 / 完成趋势 / 逾期 TOP5 / 周热力）",
    params_model=AffairStatsParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def affair_stats(ctx: ToolContext, params: AffairStatsParams) -> dict[str, Any]:
    session = ctx.session
    now = ctx.clock.now_utc()
    now_iso = timeutil.to_iso(now)
    days = params.days

    # ① 分类分布（pending+active）
    rows = (
        await session.execute(
            select(Affair.category, func.count())
            .where(Affair.status.in_(["pending", "active"]))
            .group_by(Affair.category)
        )
    ).all()
    category_distribution = {r[0]: int(r[1]) for r in rows}

    # ② 等级完成度（is_done 维度）
    rows = (
        await session.execute(
            select(Affair.level, Affair.is_done, func.count())
            .where(Affair.status != "deleted")
            .group_by(Affair.level, Affair.is_done)
        )
    ).all()
    level_completion: dict[str, dict[str, int]] = {}
    for level, done, count in rows:
        bucket = level_completion.setdefault(level, {"done": 0, "undone": 0})
        bucket["done" if done else "undone"] += int(count)

    # ③ 完成趋势（近 N 天，按 archived_at 归日——见开发日志：比 updated_at 更精确）
    rows = (
        await session.execute(
            select(Affair.archived_at).where(
                Affair.status == "archived",
                Affair.archived_at.is_not(None),
                Affair.archived_at >= timeutil.to_iso(now - timedelta(days=days)),
            )
        )
    ).scalars().all()
    completion_trend: dict[str, int] = {}
    for ts in rows:
        day = timeutil.to_display(timeutil.to_utc(ts), ctx.settings.display_timezone)[:10]
        completion_trend[day] = completion_trend.get(day, 0) + 1

    # ④ 逾期风险 TOP5（仅 pending/active，24h 内或已逾期）
    overdue_rows = list(
        (
            await session.execute(
                select(Affair)
                .where(
                    Affair.status.in_(["pending", "active"]),
                    Affair.end_at <= timeutil.to_iso(now + timedelta(hours=24)),
                )
                .order_by(Affair.end_at.asc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    overdue_top5 = [
        {
            "id": a.id,
            "title": a.title,
            "level": a.level,
            "category": a.category,
            "end_at": a.end_at,
            "hours_left": round((timeutil.to_utc(a.end_at) - now).total_seconds() / 3600, 2),
        }
        for a in overdue_rows
    ]

    # ⑤ 周活跃热力（12 周 × 7 天完成密度）
    heatmap: dict[str, dict[str, int]] = {}
    week_start = now - timedelta(days=now.weekday() + 7 * 11)  # 最近 12 周的周一
    arch_rows = (
        await session.execute(
            select(Affair.archived_at).where(
                Affair.archived_at.is_not(None),
                Affair.archived_at >= timeutil.to_iso(week_start),
            )
        )
    ).scalars().all()
    for ts in arch_rows:
        local = timeutil.to_utc(ts).astimezone(
            timeutil._zone(ctx.settings.display_timezone)
        )
        key = local.strftime("%Y-%m-%d")
        heatmap.setdefault(key, {"count": 0})
        heatmap[key]["count"] += 1

    return {
        "days": days,
        "category_distribution": category_distribution,
        "level_completion": level_completion,
        "completion_trend": completion_trend,
        "overdue_top5": overdue_top5,
        "weekly_heatmap": heatmap,
        "generated_at": now_iso,
    }


# ---------------------------------------------------------------- subtasks（P4）
@register_tool(
    "affair.subtasks",
    "读取事务的子任务清单明细（含 id / 完成状态 / 排序），供前端清单编辑与 AI 精准勾选",
    params_model=AffairSubtasksParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def affair_subtasks(ctx: ToolContext, params: AffairSubtasksParams) -> dict[str, Any]:
    svc = _service(ctx)
    affair = await svc.repo.get_or_404(params.id)          # 越权与不存在同一个错，不泄露存在性
    items = await svc.subtasks.list_for_affair(
        affair.id, include_deleted=params.include_deleted
    )
    counts = await svc.subtasks.counts(affair.id)
    return {
        "affair_id": affair.id,
        "items": [
            {
                "id": s.id,
                "title": s.title,
                "is_done": bool(s.is_done),
                "sort_order": s.sort_order,
                "status": s.status,
                "created_at": s.created_at,
                "updated_at": s.updated_at,
            }
            for s in items
        ],
        "total": counts["total"],
        "done": counts["done"],
        "progress": counts["progress"],
    }
