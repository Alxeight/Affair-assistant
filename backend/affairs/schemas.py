"""affair.* 工具入参模型（FR-T-02 §5 契约）。

时间入参一律 ISO 8601 字符串（可带 +08:00 / Z），Service 内统一走 timeutil.to_utc。
枚举与长度的基础校验交给 pydantic；跨字段规则（end_at > start_at、跨度 ≤ 366 天）
在 Service 里做——因为需要先解析时区。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Level = Literal["A", "B", "C", "D"]
Category = Literal["工作", "生活", "杂项"]
StatusFilter = Literal["pending", "active", "archived", "deleted"]
SourceFilter = Literal["manual", "ai", "template", "recurring"]


class TagSpec(BaseModel):
    """新建/替换子事务条目。带 id 表示更新既有项，不带 id 表示新增。"""

    id: str | None = Field(default=None, min_length=26, max_length=26)
    title: str = Field(min_length=1, max_length=200)
    is_done: bool = False
    sort_order: int = Field(default=0, ge=0, le=100000)


class AffairCreateParams(BaseModel):
    title: str = Field(min_length=1, max_length=200, description="事项标题")
    level: Level = "C"
    category: Category = "杂项"
    start_at: str | None = Field(default=None, description="省略取当前时刻")
    end_at: str | None = Field(default=None, description="省略取 start_at + DEFAULT_DURATION_HOURS")
    remark: str | None = Field(default=None, max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=20, description="标签名列表，自动建字典")
    subtasks: list[TagSpec] = Field(default_factory=list, max_length=50, description="初始清单")
    pinned: bool = False
    reminders_enabled: bool = True


class AffairUpdateParams(BaseModel):
    id: str = Field(min_length=26, max_length=26)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    level: Level | None = None
    category: Category | None = None
    start_at: str | None = None
    end_at: str | None = None
    remark: str | None = Field(default=None, max_length=2000)
    tags: list[str] | None = Field(default=None, max_length=20, description="替换式设置")
    set_subtasks: list[TagSpec] | None = Field(
        default=None, max_length=50, description="替换式设置整个清单（增/改/排序/删一次完成）"
    )
    pinned: bool | None = None
    reminders_enabled: bool | None = None
    category_move: str | None = Field(
        default=None, description="FR-T-03 拖拽跨泳道：等价于 category 单独更新"
    )


class AffairQueryParams(BaseModel):
    keyword: str | None = Field(default=None, max_length=100, description="FTS 全文检索")
    ids: list[str] | None = Field(
        default=None,
        max_length=200,
        description=(
            "按 ID 精确批量取（AI 会议室绑定上下文用）。"
            "传了 ids 时状态默认放宽到含 archived，且 limit 自动不小于 ids 数量"
        ),
    )
    levels: list[Level] | None = None
    categories: list[Category] | None = None
    tags: list[str] | None = None
    status: list[StatusFilter] | None = None
    pinned: bool | None = None
    end_from: str | None = None
    end_to: str | None = None
    source: list[SourceFilter] | None = None
    has_subtasks: bool | None = None
    order_by: Literal[
        "rank_score", "manual", "sort_weight", "end_at", "created_at", "updated_at", "level", "progress", "title"
    ] = "rank_score"
    order: Literal["asc", "desc"] = "desc"
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0)
    include_deleted: bool = Field(default=False, description="回收站视图用")


class AffairDeleteParams(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100, description="批量删除")
    hard: bool = Field(default=False, description="物理删除；AI 一律被鉴权段拦截")
    reason: str | None = Field(default=None, max_length=200)


class AffairSetDoneParams(BaseModel):
    id: str = Field(min_length=26, max_length=26)
    done: bool = True


class AffairRestoreParams(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100)


class AffairPinParams(BaseModel):
    id: str = Field(min_length=26, max_length=26)
    pinned: bool = True


class AffairReorderParams(BaseModel):
    """FR-T-10：拖拽后的目标顺序。

    ids 必须包含同一列表内**全部可见项**，服务端按 `(index+1)*step` 重算权重。
    只传移动项也能工作，但会导致其余项权重不变、相对顺序不可控 —— 调用方负责传全量。
    """

    ids: list[str] = Field(min_length=1, max_length=200)
    category: Category | None = Field(default=None, description="跨泳道拖拽：同时改分类")
    pinned: bool | None = Field(default=None, description="拖进/拖出置顶区")


class AffairStatsParams(BaseModel):
    days: int = Field(default=30, ge=7, le=365, description="趋势窗口")


class AffairSubtasksParams(BaseModel):
    """读某条事务的子任务清单明细（v1.0 P4）。

    单独开一个读工具的理由：affair.query 里的 subtasks 只有 {total, done} 统计，
    前端要做"清单可编辑"必须拿到每条的 id —— 否则改一项就得凭空重建整个清单。
    """

    id: str = Field(min_length=26, max_length=26, description="事务 id")
    include_deleted: bool = Field(default=False, description="含已移除项（排查用）")


# ---------------------------------------------------------------- 响应视图
def affair_view(a: Any, tz: str, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """统一的单条事务视图；extra 附加聚合字段（tags/subtasks/note_count 由查询层补）。"""
    import core.timeutil as timeutil

    view: dict[str, Any] = {
        "id": a.id,
        "title": a.title,
        "level": a.level,
        "category": a.category,
        "status": a.status,
        "start_at": a.start_at,
        "end_at": a.end_at,
        "start_at_display": timeutil.to_display(timeutil.to_utc(a.start_at), tz),
        "end_at_display": timeutil.to_display(timeutil.to_utc(a.end_at), tz),
        "is_done": bool(a.is_done),
        "progress": a.progress,
        "remark": a.remark,
        "source": a.source,
        "pinned": bool(a.pinned),
        "sort_weight": a.sort_weight,
        "rank_score": a.rank_score,
        "archive_reason": a.archive_reason,
        "archived_at": a.archived_at,
        "reminders_enabled": bool(a.reminders_enabled),
        "created_at": a.created_at,
        "updated_at": a.updated_at,
        "deleted_at": a.deleted_at,
        "delete_reason": a.delete_reason,
    }
    if extra:
        view.update(extra)
    return view
