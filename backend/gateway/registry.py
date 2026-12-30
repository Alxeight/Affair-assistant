"""工具注册表（FR-CORE-04 §3.4.2）。

启动时扫描全部 @register_tool，生成：
- REST 路由（POST /api/v1/tools/invoke）
- OpenAPI Schema（/api/v1/tools 返回 manifest）
- MCP 工具清单（M2：由 manifest 做字段映射，不改业务代码）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core import events, ids, timeutil

from .errors import ToolException
from .schemas import ToolManifestItem

# ---------------------------------------------------------------------------
# 工具分类（M3 补丁 B2/B3）
#
# 背景：M0 把 11 个自检/调试工具和 7 个业务工具混在同一张注册表里，
#       /api/v1/tools 与 AI 装配都拿到全量 18 个，一半是噪音。
# 约定：category 只有两种，未被显式标注的一律视为 business（向后兼容老代码）。
#       —— 默认 business 而不是 debug，是为了「新写的业务工具不会因为忘标而消失」。
# ---------------------------------------------------------------------------
CATEGORY_BUSINESS = "business"
CATEGORY_DEBUG = "debug"
CATEGORIES: tuple[str, ...] = (CATEGORY_BUSINESS, CATEGORY_DEBUG)

# 对外暴露策略：哪些命名空间值得给外部消费方（MCP 客户端 / M3 的 LLM）看。
# 以前这份策略只写在 mcp_bridge/mapping.py，M3 若另写一份必然漂移；此处上提为唯一事实。
# M4：note.* 加入开放命名空间（笔记读写对 AI 开放，恢复与物理删除仍受工具级权限约束）。
DEFAULT_EXPOSED_PREFIXES: tuple[str, ...] = ("affair.", "note.")


@dataclass
class ToolContext:
    """一次工具调用的上下文。

    规格 §3.4.3 只列了 4 个字段；M0 额外挂 session / bus / clock，
    是为了让 Service 通过构造注入拿到依赖，而不是在类内部 new 全局单例。
    """

    request_id: str
    actor_type: str
    actor_id: str
    trace_id: str
    session: AsyncSession
    bus: events.EventBus
    clock: timeutil.Clock
    settings: Any
    # v1.0 租户边界：owner_id 决定这条调用能看到谁的数据。
    # 与 actor_id 的区别：actor_id 是"谁在操作"（审计用，agent 与人的 id 不同域），
    # owner_id 是"这些数据归谁"（隔离用）。一个 agent 可能有自己的数据空间。
    owner_id: str = ""
    user_kind: str = ""      # human | ai —— 决定是否记录参数摘要等细节
    audit: Any = None
    # M4：工具内嵌套调用其他工具（如 note.* 经 affair.query 取事务实时状态）
    # 必须走网关而不是直连数据表——保持模块隔离。由 ToolGateway._execute 注入。
    gateway: Any = None
    idempotent_hit: bool = False
    affected: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def actor_key(self) -> str:
        return f"{self.actor_type}:{self.actor_id}"

    @property
    def is_ai(self) -> bool:
        return self.actor_type == "ai"


ToolHandler = Callable[[ToolContext, Any], Awaitable[Any]]


@dataclass
class ToolSpec:
    name: str
    summary: str
    handler: ToolHandler
    params_model: type[BaseModel] | None = None
    allowed_actors: frozenset[str] = frozenset({"user"})
    write: bool = False
    forbid_ai_hard: bool = False
    category: str = CATEGORY_BUSINESS

    @property
    def is_debug(self) -> bool:
        return self.category == CATEGORY_DEBUG

    def validate(self, params: dict[str, Any]) -> BaseModel | dict[str, Any]:
        if self.params_model is None:
            return params
        return self.params_model.model_validate(params)

    def to_manifest(self) -> ToolManifestItem:
        schema = self.params_model.model_json_schema() if self.params_model else {"type": "object"}
        return ToolManifestItem(
            name=self.name,
            summary=self.summary,
            write=self.write,
            allowed_actors=sorted(self.allowed_actors),
            params_schema=schema,
            category=self.category,
        )


_REGISTRY: dict[str, ToolSpec] = {}


def register_tool(
    name: str,
    summary: str,
    *,
    params_model: type[BaseModel] | None = None,
    allowed_actors: Iterable[str] = ("user",),
    write: bool = False,
    forbid_ai_hard: bool = False,
    category: str = CATEGORY_BUSINESS,
) -> Callable[[ToolHandler], ToolHandler]:
    if category not in CATEGORIES:
        raise ValueError(f"未知工具分类：{category}（只允许 {CATEGORIES}）")

    def decorator(handler: ToolHandler) -> ToolHandler:
        if name in _REGISTRY:
            raise RuntimeError(f"工具重复注册：{name}")
        _REGISTRY[name] = ToolSpec(
            name=name,
            summary=summary,
            handler=handler,
            params_model=params_model,
            allowed_actors=frozenset(allowed_actors),
            write=write,
            forbid_ai_hard=forbid_ai_hard,
            category=category,
        )
        return handler

    return decorator


def get_tool(name: str) -> ToolSpec | None:
    return _REGISTRY.get(name)


def all_tools(
    *,
    category: str | None = None,
    include_debug: bool = True,
) -> list[ToolSpec]:
    """列出已注册工具。

    - `all_tools()`              全量（网关执行、审计、自检用，保持旧行为）
    - `all_tools(include_debug=False)`  只给外部消费方看的业务工具
    - `all_tools(category="debug")`     只看调试工具（测试台/自检页用）
    """
    specs = sorted(_REGISTRY.values(), key=lambda t: t.name)
    if category is not None:
        return [s for s in specs if s.category == category]
    if not include_debug:
        return [s for s in specs if s.category != CATEGORY_DEBUG]
    return specs


def manifest(
    *,
    category: str | None = None,
    include_debug: bool = False,
) -> list[ToolManifestItem]:
    """对外展示用的工具清单。

    注意默认值与 `all_tools()` 相反：`all_tools()` 是**执行视角**（必须能拿到全量，
    否则调不到工具），`manifest()` 是**展示视角**（默认只给业务工具，调试工具要显式索取）。
    """
    return [
        tool.to_manifest()
        for tool in all_tools(category=category, include_debug=include_debug)
    ]


def is_exposed(spec: ToolSpec, prefixes: Iterable[str] = DEFAULT_EXPOSED_PREFIXES) -> bool:
    """暴露策略：属于开放命名空间，且不是调试工具。

    「调试工具一律不对外」写死在这里，而不是靠调用方传对前缀——
    M3 装配 LLM 工具清单时会直接复用本函数，少一个能写错的参数。
    """
    if getattr(spec, "category", CATEGORY_BUSINESS) == CATEGORY_DEBUG:
        return False
    return any(spec.name.startswith(p) for p in prefixes)


def exposed_tools(
    *,
    actor_type: str | None = None,
    prefixes: Iterable[str] = DEFAULT_EXPOSED_PREFIXES,
) -> list[ToolSpec]:
    """对外可见的工具清单（MCP tools/list 与 M3 的 LLM 装配共用同一份判断）。"""
    return [
        spec
        for spec in all_tools()
        if is_exposed(spec, prefixes)
        and (actor_type is None or actor_type in spec.allowed_actors)
    ]


def clear_registry() -> None:
    """仅测试使用：清空注册表，避免模块级装饰器重复执行时报重复注册。"""
    _REGISTRY.clear()


def new_request_id() -> str:
    return ids.new_prefixed("req")


__all__ = [
    "CATEGORY_BUSINESS",
    "CATEGORY_DEBUG",
    "CATEGORIES",
    "DEFAULT_EXPOSED_PREFIXES",
    "ToolContext",
    "ToolSpec",
    "register_tool",
    "get_tool",
    "all_tools",
    "manifest",
    "is_exposed",
    "exposed_tools",
    "clear_registry",
    "new_request_id",
    "ToolException",
]
