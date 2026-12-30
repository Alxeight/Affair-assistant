"""自检工具集：用真实工具驱动内核层，供便携测试台与 pytest 共用。

这些工具不是业务功能，命名统一 `demo.*` / `system.*`，M1 起可整包移除。
注册即代表"走过网关五段流水线"，因此它们同时是内核的活体验收用例。

M3 补丁（B2/B3）：本模块所有工具统一按「调试工具」注册 ——
  1. `category=debug`：`/api/v1/tools` 默认不返回，AI 装配工具清单时也不会看到；
  2. `allowed_actors` 强制收为 ("user",)：AI 直接调用会得到 PERMISSION_DENIED，
     而不是"能调但看不全"。调试工具能写数据（demo.create / system.echo_write），
     把它们从 AI 手里拿走是安全边界问题，不是整洁问题。
"""

from __future__ import annotations

from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

from core import event_names, ids, timeutil
from gateway.errors import Conflict, ValidationFailed
from gateway.registry import CATEGORY_DEBUG, ToolContext, register_tool

from .models import DemoRecord, DemoRepository


def _debug_tool(
    name: str,
    summary: str,
    *,
    params_model: type[BaseModel] | None = None,
    write: bool = False,
    forbid_ai_hard: bool = False,
    allowed_actors: Iterable[str] = ("user",),
):
    """调试工具的注册入口：分类固定 debug、调用方固定仅 user。

    `allowed_actors` 形参保留只为签名兼容，传什么都会被收成 ("user",)。
    """
    return register_tool(
        name,
        summary,
        params_model=params_model,
        allowed_actors=("user",),
        write=write,
        forbid_ai_hard=forbid_ai_hard,
        category=CATEGORY_DEBUG,
    )


# ---------------------------------------------------------------- 参数模型
class DemoCreateParams(BaseModel):
    title: str = Field(min_length=1, max_length=200, description="标题，1-200 字")
    remark: str | None = Field(default=None, max_length=1000)
    start_at: str | None = Field(default=None, description="ISO 8601，可带 +08:00；省略取当前时刻")
    status: Literal["active", "archived"] = "active"


class DemoQueryParams(BaseModel):
    include_deleted: bool = Field(default=False, description="是否包含回收站数据")
    status: list[Literal["active", "archived", "deleted"]] | None = None
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class DemoDeleteParams(BaseModel):
    id: str = Field(min_length=26, max_length=26)
    hard: bool = Field(default=False, description="物理删除；AI 一律被鉴权段拦截")
    reason: str | None = Field(default=None, max_length=200)


class DemoRestoreParams(BaseModel):
    id: str = Field(min_length=26, max_length=26)


class EchoParams(BaseModel):
    message: str = Field(default="pong", max_length=500)
    hard: bool = Field(default=False, description="仅用于验证鉴权段是否拦截 AI 硬删")


class EchoWriteParams(BaseModel):
    tag: str = Field(default="rate-limit-probe", max_length=64)


class IdsSampleParams(BaseModel):
    count: int = Field(default=20, ge=1, le=200)


class AuditQueryParams(BaseModel):
    limit: int = Field(default=20, ge=1, le=200)
    tool: str | None = None
    result_code: str | None = None


class EventQueryParams(BaseModel):
    limit: int = Field(default=20, ge=1, le=200)
    event: str | None = None


class FailParams(BaseModel):
    message: str = Field(default="自检：故意抛错", max_length=200)


class EmptyParams(BaseModel):
    pass


# ---------------------------------------------------------------- 序列化
def _record_view(record: DemoRecord, tz: str) -> dict[str, Any]:
    return {
        "id": record.id,
        "title": record.title,
        "remark": record.remark,
        "status": record.status,
        "start_at": record.start_at,                       # 数据库原样（UTC 固定格式）
        "start_at_display": timeutil.to_display(timeutil.to_utc(record.start_at), tz) if record.start_at else None,
        "deleted_at": record.deleted_at,
        "deleted_by": record.deleted_by,
        "delete_reason": record.delete_reason,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _repo(ctx: ToolContext) -> DemoRepository:
    return DemoRepository(ctx.session)


# ---------------------------------------------------------------- demo.*
@_debug_tool(
    "demo.create",
    "创建一个自检记录（验证 ULID、时间规范、事件投递、幂等）",
    params_model=DemoCreateParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def demo_create(ctx: ToolContext, params: DemoCreateParams) -> dict[str, Any]:
    now = ctx.clock.now_utc()
    start_at = timeutil.to_utc(params.start_at, ctx.settings.display_timezone) if params.start_at else now

    record = DemoRecord(
        id=ids.new_id(),
        title=params.title.strip(),
        remark=params.remark,
        start_at=timeutil.to_iso(start_at),
        status=params.status,
        created_at=timeutil.to_iso(now),
        updated_at=timeutil.to_iso(now),
    )
    await _repo(ctx).add(record)
    ctx.affected = 1

    # 事件进 buffer，由网关在 commit 成功后放行（防幽灵事件）
    ctx.bus.publish(
        event_names.SELFCHECK_RECORD_CREATED,
        {
            "record_id": record.id,
            "title": record.title,
            "status": record.status,
            "source": "ai" if ctx.is_ai else "manual",
        },
    )
    return _record_view(record, ctx.settings.display_timezone)


@_debug_tool(
    "demo.query",
    "查询自检记录（默认排除已删除，验证仓储层查询隔离）",
    params_model=DemoQueryParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def demo_query(ctx: ToolContext, params: DemoQueryParams) -> dict[str, Any]:
    repo = _repo(ctx)
    items = await repo.list(
        include_deleted=params.include_deleted,
        status=params.status,
        limit=params.limit,
        offset=params.offset,
        order_by="created_at",
    )
    total = await repo.count(
        include_deleted=params.include_deleted,
        status=params.status,
    )
    return {
        "total": total,
        "count": len(items),
        "include_deleted": params.include_deleted,
        "items": [_record_view(item, ctx.settings.display_timezone) for item in items],
    }


@_debug_tool(
    "demo.delete",
    "删除自检记录（软删除为主；AI 物理删除会在鉴权段被拦截）",
    params_model=DemoDeleteParams,
    allowed_actors=("user", "ai"),
    write=True,
    forbid_ai_hard=True,
)
async def demo_delete(ctx: ToolContext, params: DemoDeleteParams) -> dict[str, Any]:
    repo = _repo(ctx)
    record = await repo.get_or_404(params.id, include_deleted=True)
    now = ctx.clock.now_utc()

    if params.hard:
        await repo.delete(record)
        ctx.affected = 1
        ctx.bus.publish(
            event_names.SELFCHECK_RECORD_DELETED,
            {"record_id": params.id, "hard": True, "actor_type": ctx.actor_type},
        )
        return {"id": params.id, "hard_deleted": True}

    if record.is_deleted:
        ctx.warnings.append("该记录已处于删除状态，本次未产生变更")
        return {**_record_view(record, ctx.settings.display_timezone), "changed": False}

    # AI 删除必填理由（规格 CORE-05 §3.5.3）
    if ctx.is_ai and not (params.reason or "").strip():
        raise ValidationFailed("AI 删除必须填写理由", fields=["reason"])

    repo.soft_delete(record, actor=ctx.actor_id, reason=params.reason, now=now)
    record.updated_at = timeutil.to_iso(now)
    ctx.affected = 1
    ctx.bus.publish(
        event_names.SELFCHECK_RECORD_DELETED,
        {
            "record_id": record.id,
            "hard": False,
            "actor_type": ctx.actor_type,
            "reason": params.reason,
        },
    )
    return {**_record_view(record, ctx.settings.display_timezone), "changed": True}


@_debug_tool(
    "demo.restore",
    "从回收站恢复（仅 user；恢复后回到 archived 而非 active）",
    params_model=DemoRestoreParams,
    allowed_actors=("user",),
    write=True,
)
async def demo_restore(ctx: ToolContext, params: DemoRestoreParams) -> dict[str, Any]:
    repo = _repo(ctx)
    record = await repo.get_or_404(params.id, include_deleted=True)
    if not record.is_deleted:
        raise Conflict("该记录未被删除，无需恢复")

    repo.restore(record, now=ctx.clock.now_utc())
    record.updated_at = timeutil.to_iso(ctx.clock.now_utc())
    ctx.affected = 1
    ctx.bus.publish(
        event_names.SELFCHECK_RECORD_RESTORED,
        {"record_id": record.id, "status": record.status},
    )
    return _record_view(record, ctx.settings.display_timezone)


# ---------------------------------------------------------------- system.*
@_debug_tool(
    "system.echo",
    "回显调用信息（验证鉴权、信封、trace 贯通）",
    params_model=EchoParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def system_echo(ctx: ToolContext, params: EchoParams) -> dict[str, Any]:
    return {
        "message": params.message,
        "request_id": ctx.request_id,
        "trace_id": ctx.trace_id,
        "actor": {"type": ctx.actor_type, "id": ctx.actor_id},
        "now_utc": timeutil.to_iso(ctx.clock.now_utc()),
        "now_display": timeutil.to_display(ctx.clock.now_utc(), ctx.settings.display_timezone),
    }


@_debug_tool(
    "system.echo_write",
    "无副作用的写工具（专供限流验证：60 次/分钟）",
    params_model=EchoWriteParams,
    allowed_actors=("user", "ai"),
    write=True,
)
async def system_echo_write(ctx: ToolContext, params: EchoWriteParams) -> dict[str, Any]:
    return {"tag": params.tag, "counted_as_write": True}


@_debug_tool(
    "system.ids.sample",
    "批量生成 ULID（验证格式与单调性）",
    params_model=IdsSampleParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def system_ids_sample(ctx: ToolContext, params: IdsSampleParams) -> dict[str, Any]:
    batch = [ids.new_id() for _ in range(params.count)]
    return {
        "count": params.count,
        "ids": batch,
        "all_26_chars": all(len(x) == 26 for x in batch),
        "strictly_increasing": all(a < b for a, b in zip(batch, batch[1:])),
        "first_timestamp_ms": ids.timestamp_ms(batch[0]),
    }


@_debug_tool(
    "system.audit.query",
    "查看工具调用审计（验证失败也留痕、参数只存 hash）",
    params_model=AuditQueryParams,
    allowed_actors=("user",),
    write=False,
)
async def system_audit_query(ctx: ToolContext, params: AuditQueryParams) -> dict[str, Any]:
    rows = await ctx.audit.recent(params.limit, tool=params.tool, result_code=params.result_code)
    return {"count": len(rows), "items": rows}


@_debug_tool(
    "system.events.query",
    "查看事件日志（验证 EventBus 持久化）",
    params_model=EventQueryParams,
    allowed_actors=("user",),
    write=False,
)
async def system_events_query(ctx: ToolContext, params: EventQueryParams) -> dict[str, Any]:
    rows = await ctx.bus.recent(params.limit, event=params.event)
    return {"count": len(rows), "items": rows}


@_debug_tool(
    "system.events.flush",
    "立即把待刷盘事件写入 event_logs（诊断用；正常由 1s 窗口自动刷）",
    params_model=EmptyParams,
    allowed_actors=("user",),
    write=False,
)
async def system_events_flush(ctx: ToolContext, params: EmptyParams) -> dict[str, Any]:
    await ctx.bus.flush_pending()
    return {"flushed": True}


@_debug_tool(
    "system.fail",
    "故意抛错（验证 INTERNAL_ERROR 与失败审计）",
    params_model=FailParams,
    allowed_actors=("user",),
    write=False,
)
async def system_fail(ctx: ToolContext, params: FailParams) -> dict[str, Any]:
    raise RuntimeError(params.message)
