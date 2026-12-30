"""note.* 工具（模块规格 05 §4.3 契约，6 个）。

权限与写性质在装饰器上声明，网关五段流水线负责执行：
- note.create / update / delete → user+ai，写
- note.query / template.list    → user+ai，读
- note.restore                  → 仅 user（AI 不得从回收站恢复）
- note.delete                   → forbid_ai_hard=True（AI 物理删除在鉴权段拦截）

工具不写业务规则，全部转交 NoteService；关联事务状态经 ctx.gateway
嵌套调用 affair.query 获取（模块隔离铁律）。
"""

from __future__ import annotations

from typing import Any

from gateway.registry import ToolContext, register_tool

from .schemas import (
    NoteCreateParams,
    NoteDeleteParams,
    NoteQueryParams,
    NoteRestoreParams,
    NoteTemplateListParams,
    NoteUpdateParams,
)
from .service import NoteService


def _service(ctx: ToolContext) -> NoteService:
    from gateway.schemas import Actor

    return NoteService(
        ctx.session,
        bus=ctx.bus, clock=ctx.clock, settings=ctx.settings,
        gateway=getattr(ctx, "gateway", None),
        actor=Actor(type=ctx.actor_type, id=ctx.actor_id),
    )


# ---------------------------------------------------------------- create
@register_tool(
    "note.create",
    "创建笔记（Markdown 正文 + 标签 + 弱引用关联事务；来源自动推断 manual/ai/meeting/template）",
    params_model=NoteCreateParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def note_create(ctx: ToolContext, params: NoteCreateParams) -> dict[str, Any]:
    svc = _service(ctx)
    note = await svc.create(
        title=params.title,
        content=params.content,
        category=params.category,
        tag_names=params.tags,
        related_affair_ids=params.related_affair_ids,
        source_room_id=params.source_room_id,
        template_id=params.template_id,
        pinned=params.pinned,
    )
    ctx.affected = 1
    ctx.warnings.extend(svc.warnings)
    views = await svc.build_views([note])
    return views[0]


# ---------------------------------------------------------------- update
@register_tool(
    "note.update",
    "修改笔记（标题/正文/分类/标签/置顶/归档；关联事务替换式设置并保留快照）",
    params_model=NoteUpdateParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def note_update(ctx: ToolContext, params: NoteUpdateParams) -> dict[str, Any]:
    svc = _service(ctx)
    note = await svc.update(
        note_id=params.id,
        fields={
            "title": params.title,
            "content": params.content,
            "category": params.category,
            "pinned": params.pinned,
            "status": params.status,
        },
        tag_names=params.tags,
        related_affair_ids=params.related_affair_ids,
    )
    ctx.affected = 1
    ctx.warnings.extend(svc.warnings)
    views = await svc.build_views([note])
    return views[0]


# ---------------------------------------------------------------- query
@register_tool(
    "note.query",
    "多维查询笔记（keyword 走 FTS 全文检索；返回关联事务实时状态与 exists 标记；默认只见未删除）",
    params_model=NoteQueryParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def note_query(ctx: ToolContext, params: NoteQueryParams) -> dict[str, Any]:
    svc = _service(ctx)
    result = await svc.query(
        {
            "keyword": params.keyword,
            "ids": params.ids,
            "categories": params.categories,
            "tags": params.tags,
            "status": params.status,
            "pinned": params.pinned,
            "source": params.source,
            "source_room_id": params.source_room_id,
            "related_affair_id": params.related_affair_id,
            "order_by": params.order_by,
            "order": params.order,
            "limit": params.limit,
            "offset": params.offset,
            "include_deleted": params.include_deleted,
            "resolve_affairs": params.resolve_affairs,
        }
    )
    ctx.warnings.extend(svc.warnings)
    return result


# ---------------------------------------------------------------- delete
@register_tool(
    "note.delete",
    "批量删除笔记（软删除进回收站；保留全部关联事务与链接；AI 禁物理删除）",
    params_model=NoteDeleteParams,
    allowed_actors=("user", "ai"),
    write=True,
    forbid_ai_hard=True,
)
async def note_delete(ctx: ToolContext, params: NoteDeleteParams) -> dict[str, Any]:
    svc = _service(ctx)
    result = await svc.delete(
        params.ids, hard=params.hard, reason=params.reason, actor=ctx.actor_key
    )
    ctx.affected = len(result["deleted"])
    return result


# ---------------------------------------------------------------- restore
@register_tool(
    "note.restore",
    "从回收站恢复笔记（仅 user；恢复后进入归档区，需显式取消归档回到主列表）",
    params_model=NoteRestoreParams,
    allowed_actors=("user",),
    write=True,
)
async def note_restore(ctx: ToolContext, params: NoteRestoreParams) -> dict[str, Any]:
    svc = _service(ctx)
    result = await svc.restore(params.ids)
    ctx.affected = len(result["restored"])
    return result


# ---------------------------------------------------------------- template.list
@register_tool(
    "note.template.list",
    "列出可用笔记模板（按使用次数与内置优先排序；含 5 套内置模板）",
    params_model=NoteTemplateListParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def note_template_list(ctx: ToolContext, params: NoteTemplateListParams) -> dict[str, Any]:
    svc = _service(ctx)
    items = await svc.list_templates(
        category=params.category, include_disabled=params.include_disabled
    )
    return {"total": len(items), "items": items}


__all__ = [
    "note_create", "note_update", "note_query",
    "note_delete", "note_restore", "note_template_list",
]
