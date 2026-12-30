"""ops.* 工具（规格 §3.2，6 个）。

权限策略：
    ops.backup.* / ops.export.create / ops.import.execute → 仅 user
        这些操作能整库覆盖或导出全量数据，AI 一旦被诱导即为「数据没了」。
    ops.metrics.get / ops.parse.quick_input → user + ai
        只读与纯函数，AI 用来「先看再动」是合理的。

import.execute 额外标 `forbid_ai_hard=True`：即使将来有人把 allowed_actors 放宽，
网关鉴权段仍会硬拦（规格要求不依赖上层自觉）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from gateway.errors import ToolException, ValidationFailed
from gateway.registry import ToolContext, register_tool

from . import shortcuts as shortcuts_mod
from .backup import BackupError, BackupService, load_package
from .metrics import MetricsService
from .parser import parse_quick_input


def _svc(ctx: ToolContext) -> BackupService:
    return BackupService(
        ctx.session,
        clock=ctx.clock,
        settings=ctx.settings,
        bus=getattr(ctx, "bus", None),
        backup_dir=Path(str(getattr(ctx.settings, "backup_dir"))),
    )


def _wrap_error(exc: BackupError) -> ToolException:
    return ValidationFailed(str(exc))


# ---------------------------------------------------------------- 参数模型
class BackupCreateParams(BaseModel):
    kind: Literal["manual", "auto", "pre_migration"] = "manual"
    note: str = Field(default="", max_length=40, description="文件名后缀，便于识别")


class BackupListParams(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)


class ExportCreateParams(BaseModel):
    note: str = Field(default="", max_length=40)


class ImportExecuteParams(BaseModel):
    backup_id: str | None = Field(default=None, max_length=26)
    path: str | None = Field(default=None, max_length=500, description="备份文件路径（与 backup_id 二选一）")
    strategy: Literal["merge", "overwrite", "rename"] = "merge"
    dry_run: bool = Field(default=True, description="默认只演练不落库；确认后才传 false")


class MetricsParams(BaseModel):
    window_hours: int = Field(default=1, ge=1, le=168)
    use_cache: bool = Field(default=True)


class QuickInputParams(BaseModel):
    text: str = Field(min_length=1, max_length=300, description="一句话，如「明天下午3点 交报告 A级 工作 #安全」")


# ---------------------------------------------------------------- 备份
@register_tool(
    "ops.backup.create",
    "手动触发一次备份（JSON 实体快照 + checksum），返回文件路径与各表条数",
    params_model=BackupCreateParams,
    allowed_actors=("user",),
    write=True,
)
async def ops_backup_create(ctx: ToolContext, params: BackupCreateParams) -> dict[str, Any]:
    try:
        return await _svc(ctx).create(kind=params.kind, note=params.note)
    except BackupError as exc:
        raise _wrap_error(exc) from exc


@register_tool(
    "ops.backup.list",
    "查看备份台账（路径、大小、类型、各表条数、文件是否还在）",
    params_model=BackupListParams,
    allowed_actors=("user",),
    write=False,
)
async def ops_backup_list(ctx: ToolContext, params: BackupListParams) -> dict[str, Any]:
    items = await _svc(ctx).list(limit=params.limit)
    return {
        "count": len(items),
        "items": items,
        "retention": int(getattr(ctx.settings, "backup_retention_count", 7)),
    }


@register_tool(
    "ops.export.create",
    "生成导出包（与备份同格式），用于换机迁移或交付留存",
    params_model=ExportCreateParams,
    allowed_actors=("user",),
    write=True,
)
async def ops_export_create(ctx: ToolContext, params: ExportCreateParams) -> dict[str, Any]:
    try:
        result = await _svc(ctx).create(kind="manual", note=params.note or "export")
    except BackupError as exc:
        raise _wrap_error(exc) from exc
    result["kind"] = "export"
    return result


# ---------------------------------------------------------------- 导入
@register_tool(
    "ops.import.execute",
    "执行导入（默认 dry-run 只演练）：merge 增量 / overwrite 整库覆盖 / rename 导入为副本",
    params_model=ImportExecuteParams,
    allowed_actors=("user",),
    write=True,
    forbid_ai_hard=True,
)
async def ops_import_execute(ctx: ToolContext, params: ImportExecuteParams) -> dict[str, Any]:
    path: Path | None = None
    if params.backup_id:
        rows = await _svc(ctx).list(limit=100)
        match = next((i for i in rows if i["id"] == params.backup_id), None)
        if not match:
            raise ValidationFailed(f"备份记录不存在：{params.backup_id}")
        path = Path(match["path"])
    elif params.path:
        path = Path(params.path)
    if path is None:
        raise ValidationFailed("必须提供 backup_id 或 path")

    try:
        package = load_package(path)
        return await _svc(ctx).import_package(
            package, strategy=params.strategy, dry_run=params.dry_run
        )
    except BackupError as exc:
        raise _wrap_error(exc) from exc


# ---------------------------------------------------------------- 指标
@register_tool(
    "ops.metrics.get",
    "运行指标：请求量 / 错误率 / P50-P95 / 慢调用 / AI 成功率与成本 / 存储体积 / 告警",
    params_model=MetricsParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def ops_metrics_get(ctx: ToolContext, params: MetricsParams) -> dict[str, Any]:
    svc = MetricsService(ctx.session, clock=ctx.clock, settings=ctx.settings)
    return await svc.snapshot(window_hours=params.window_hours, use_cache=params.use_cache)


# ---------------------------------------------------------------- 快捷录入解析
@register_tool(
    "ops.parse.quick_input",
    "把一句话解析成事务字段（纯函数，不落库）；置信度不足时不猜测",
    params_model=QuickInputParams,
    allowed_actors=("user", "ai"),
    write=False,
)
async def ops_parse_quick_input(ctx: ToolContext, params: QuickInputParams) -> dict[str, Any]:
    result = parse_quick_input(
        params.text,
        now=ctx.clock.now_utc(),
        timezone=str(getattr(ctx.settings, "display_timezone", "Asia/Shanghai")),
        confidence_min=float(getattr(ctx.settings, "quick_input_confidence_min", 0.6)),
        default_duration_hours=int(getattr(ctx.settings, "default_duration_hours", 24)),
    )
    return result.to_dict()


# ---------------------------------------------------------------- 快捷键（只读）
@register_tool(
    "ops.shortcuts.list",
    "快捷键注册表（唯一真源）：键位、动作、生效规则、浏览器保留键",
    allowed_actors=("user", "ai"),
    write=False,
)
async def ops_shortcuts_list(ctx: ToolContext, params: Any) -> dict[str, Any]:
    return shortcuts_mod.keymap()


def parse_to_create_payload(result: dict[str, Any]) -> dict[str, Any]:
    """便捷转换：解析结果 → affair.create 入参（供前端一键创建）。

    不直接注册成工具，避免「解析」与「创建」耦合：调用方仍需显式调 affair.create，
    这样幂等键、审计、限流都落在真正的写操作上。
    """
    payload: dict[str, Any] = {
        "title": result.get("title") or "",
        "level": result.get("level") or "C",
        "category": result.get("category") or "杂项",
        "tags": list(result.get("tags") or []),
    }
    if result.get("start_at"):
        payload["start_at"] = result["start_at"]
    if result.get("end_at"):
        payload["end_at"] = result["end_at"]
    return payload


__all__ = [
    "ops_backup_create",
    "ops_backup_list",
    "ops_export_create",
    "ops_import_execute",
    "ops_metrics_get",
    "ops_parse_quick_input",
    "ops_shortcuts_list",
    "parse_to_create_payload",
]
