"""note.* 工具入参模型（模块规格 05 §4.3 契约）。

长度/枚举基础校验交给 pydantic；跨字段规则（关联上限、来源推断）在 Service 做。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Category = Literal["工作", "生活", "杂项"]
NoteSource = Literal["manual", "ai", "meeting", "template"]
NoteStatusFilter = Literal["active", "archived", "deleted"]

# 正文长度上限与配置 NOTE_MAX_CONTENT_LENGTH 一致（默认 200000）；
# pydantic 侧给静态上限 200000，动态配置在 Service 再校验一次。
MAX_CONTENT_LENGTH = 200_000


class NoteCreateParams(BaseModel):
    title: str = Field(min_length=1, max_length=200, description="笔记标题")
    content: str = Field(default="", max_length=MAX_CONTENT_LENGTH, description="Markdown 正文")
    category: Category = "杂项"
    tags: list[str] = Field(default_factory=list, max_length=20, description="标签名列表")
    related_affair_ids: list[str] = Field(
        default_factory=list, max_length=20,
        description="关联事务 ID 列表（弱引用，快照在建立时保存）",
    )
    source_room_id: str | None = Field(
        default=None, min_length=26, max_length=26,
        description="来源会议室 ID（纪要归档回填；设置后 source 默认推断为 meeting）",
    )
    template_id: str | None = Field(
        default=None, min_length=26, max_length=26,
        description="使用的模板 ID（设置后 source 默认推断为 template，usage_count+1）",
    )
    pinned: bool = False


class NoteUpdateParams(BaseModel):
    id: str = Field(min_length=26, max_length=26)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    content: str | None = Field(default=None, max_length=MAX_CONTENT_LENGTH)
    category: Category | None = None
    tags: list[str] | None = Field(default=None, max_length=20, description="替换式设置")
    related_affair_ids: list[str] | None = Field(
        default=None, max_length=20, description="替换式设置关联事务（增/删链接、保留快照）"
    )
    pinned: bool | None = None
    status: Literal["active", "archived"] | None = Field(
        default=None, description="手动归档 / 取消归档（回收站状态不可经此路径设置）"
    )


class NoteQueryParams(BaseModel):
    keyword: str | None = Field(default=None, max_length=100, description="FTS 全文检索（标题+正文+标签）")
    ids: list[str] | None = Field(
        default=None, max_length=100, description="按 ID 精确取（编辑器加载单条笔记用）"
    )
    categories: list[Category] | None = None
    tags: list[str] | None = None
    status: list[NoteStatusFilter] | None = None
    pinned: bool | None = None
    source: list[NoteSource] | None = None
    source_room_id: str | None = Field(
        default=None, min_length=26, max_length=26,
        description="按来源会议室过滤（FR-AI-07 已纪要角标用）",
    )
    related_affair_id: str | None = Field(
        default=None, min_length=26, max_length=26, description="某事务的关联笔记（正向视图）"
    )
    order_by: Literal["updated_at", "created_at", "title", "word_count"] = "updated_at"
    order: Literal["asc", "desc"] = "desc"
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0)
    include_deleted: bool = Field(default=False, description="回收站视图用（软删除默认隔离）")
    resolve_affairs: bool = Field(
        default=True,
        description=(
            "是否解析关联事务实时状态（经 affair.query，返回 exists 字段）。"
            "内部聚合调用（如事务视图的 note_count）可置 false 省一次嵌套查询"
        ),
    )


class NoteDeleteParams(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100, description="批量删除")
    hard: bool = Field(default=False, description="物理删除；AI 一律被鉴权段拦截")
    reason: str | None = Field(default=None, max_length=200)


class NoteRestoreParams(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100)


class NoteTemplateListParams(BaseModel):
    category: str | None = Field(default=None, max_length=16, description="按适用分类过滤（null=通用+全部）")
    include_disabled: bool = Field(default=False, description="是否包含已停用模板")


class NoteTaskToggleParams(BaseModel):
    """REST 通道用（非网关工具）：任务清单勾选写回 Markdown 源码。"""

    task_index: int = Field(ge=0, le=9999, description="第几个任务项（从 0 起）")
    done: bool | None = Field(default=None, description="目标勾选状态；省略则翻转")


# ---------------------------------------------------------------- 响应视图
def note_view(n: Any, tz: str, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """统一单条笔记视图；extra 附加聚合字段（tags/related_affairs/excerpt 由查询层补）。"""
    import core.timeutil as timeutil

    view: dict[str, Any] = {
        "id": n.id,
        "title": n.title,
        "content": n.content,
        "category": n.category,
        "source": n.source,
        "source_room_id": n.source_room_id,
        "template_id": n.template_id,
        "word_count": n.word_count,
        "pinned": bool(n.pinned),
        "status": n.status,
        "created_at": n.created_at,
        "created_at_display": timeutil.to_display(timeutil.to_utc(n.created_at), tz),
        "updated_at": n.updated_at,
        "updated_at_display": timeutil.to_display(timeutil.to_utc(n.updated_at), tz),
        "deleted_at": n.deleted_at,
        "delete_reason": n.delete_reason,
    }
    if extra:
        view.update(extra)
    return view


def template_view(t: Any) -> dict[str, Any]:
    return {
        "id": t.id,
        "name": t.name,
        "category": t.category,
        "content": t.content,
        "builtin": bool(t.builtin),
        "enabled": bool(t.enabled),
        "usage_count": t.usage_count,
        "created_at": t.created_at,
        "updated_at": t.updated_at,
    }
