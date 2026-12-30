"""通用仓储基类（FR-CORE-05 §3.5.2）。

两条硬约束：
1. 所有查询默认排除 status='deleted'，除非显式 include_deleted=True；
2. 所有查询默认按 owner_id 隔离，且**没有 owner 上下文时直接报错**，
   而不是"忘了传就查全库"。

第 2 条为什么这么严：
    多租户最典型的线上事故不是"忘了加 where"，而是"加了 where 但有一处忘了"。
    二十个工具、几十个查询，靠人盯必然漏；漏掉的那一处不会报错，只会让 A 看到
    B 的数据，而且看起来一切正常。所以这里把默认值设成"报错"，把漏传变成一个
    立刻可见的 bug，而不是静默的数据泄漏。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Generic, Sequence, TypeVar

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import timeutil
from .db import Base
from .softdelete import STATUS_DELETED, SoftDeleteMixin

ModelT = TypeVar("ModelT", bound=Base)


class RepositoryError(Exception):
    code = "REPOSITORY_ERROR"


class NotFoundError(RepositoryError):
    code = "NOT_FOUND"


class TenantContextError(RepositoryError):
    """有主表缺少 owner 上下文。属于编码错误，不是业务错误。"""

    code = "TENANT_CONTEXT_MISSING"


class BaseRepository(Generic[ModelT]):
    model: type[ModelT]
    # False = 跨租户（迁移、运维台、全局字典）。业务模块永远不要改它。
    owner_scoped: bool = True

    def __init__(self, session: AsyncSession, owner_id: str = "") -> None:
        from . import tenant_ctx

        self.session = session
        # 未显式传入时取请求上下文：REST 路由由中间件 bind，工具通道由网关注入，
        # 这样两套入口共用一条隔离路径，不会有"某条路径忘了传"的缺口。
        self.owner_id = owner_id or tenant_ctx.current_user_id()

    # ---------- 租户隔离 ----------
    def _require_owner(self) -> str:
        """裸 SQL 构造（update/聚合）时用的归属值。缺失即编码错误。"""
        if not self.owner_id:
            raise TenantContextError(
                f"{self.model.__name__} 属于用户私有数据，缺少 owner_id 上下文。"
            )
        return self.owner_id

    def _scope(self, stmt: Select) -> Select:
        """给语句挂上归属条件。子类自定义 select 时必须调用。"""
        if not self.owner_scoped:
            return stmt
        column = getattr(self.model, "owner_id", None)
        if column is None:
            return stmt
        if not self.owner_id:
            raise TenantContextError(
                f"{self.model.__name__} 属于用户私有数据，查询时缺少 owner_id。"
                f"请从 ToolContext.owner_id 传入；确实需要跨用户时用 owner_scoped=False。"
            )
        return stmt.where(column == self.owner_id)

    # ---------- 查询 ----------
    def _select(self, include_deleted: bool = False) -> Select[tuple[ModelT]]:
        stmt = select(self.model)
        if not include_deleted and issubclass(self.model, SoftDeleteMixin):
            stmt = stmt.where(self.model.status != STATUS_DELETED)  # type: ignore[attr-defined]
        return self._scope(stmt)

    async def get(self, entity_id: str, *, include_deleted: bool = False) -> ModelT | None:
        stmt = self._select(include_deleted).where(self.model.id == entity_id)  # type: ignore[attr-defined]
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_404(self, entity_id: str, *, include_deleted: bool = False) -> ModelT:
        entity = await self.get(entity_id, include_deleted=include_deleted)
        if entity is None:
            # 越权访问与不存在返回同一个错误：不让攻击者用 403/404 的差异探测
            # 「这个 id 是否存在，只是不归我」。
            raise NotFoundError(f"{self.model.__name__} 不存在: {entity_id}")
        return entity

    async def list(
        self,
        *,
        include_deleted: bool = False,
        status: Sequence[str] | None = None,
        limit: int = 100,
        offset: int = 0,
        order_by: str | None = None,
        descending: bool = True,
        filters: dict[str, Any] | None = None,
    ) -> list[ModelT]:
        stmt = self._select(include_deleted)
        model = self.model
        if status and hasattr(model, "status"):
            stmt = stmt.where(model.status.in_(list(status)))  # type: ignore[attr-defined]
        for field, value in (filters or {}).items():
            if value is None:
                continue
            column = getattr(model, field, None)
            if column is not None:
                stmt = stmt.where(column == value)

        column = getattr(model, order_by or "id")
        stmt = stmt.order_by(column.desc() if descending else column.asc())
        stmt = stmt.limit(max(1, min(limit, 500))).offset(max(0, offset))
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count(
        self,
        *,
        include_deleted: bool = False,
        status: Sequence[str] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(self.model)
        model = self.model
        if not include_deleted and issubclass(model, SoftDeleteMixin):
            stmt = stmt.where(model.status != STATUS_DELETED)  # type: ignore[attr-defined]
        if status and hasattr(model, "status"):
            stmt = stmt.where(model.status.in_(list(status)))  # type: ignore[attr-defined]
        for field, value in (filters or {}).items():
            if value is None:
                continue
            column = getattr(model, field, None)
            if column is not None:
                stmt = stmt.where(column == value)
        stmt = self._scope(stmt)
        result = await self.session.execute(stmt)
        return int(result.scalar_one())

    # ---------- 写入（commit 由上层统一负责） ----------
    async def add(self, entity: ModelT) -> ModelT:
        self.session.add(entity)
        await self.session.flush()
        return entity

    async def delete(self, entity: ModelT) -> None:
        """物理删除。仅 user 权限可达，网关鉴权段负责拦截 AI。"""
        await self.session.delete(entity)
        await self.session.flush()

    # ---------- 软删除语义 ----------
    def soft_delete(self, entity: ModelT, *, actor: str, reason: str | None, now: datetime) -> ModelT:
        if not isinstance(entity, SoftDeleteMixin):
            raise RepositoryError(f"{self.model.__name__} 不支持软删除")
        entity.mark_deleted(actor, reason, now)
        return entity

    def restore(self, entity: ModelT, *, now: datetime) -> ModelT:
        if not isinstance(entity, SoftDeleteMixin):
            raise RepositoryError(f"{self.model.__name__} 不支持恢复")
        entity.mark_restored(now)
        return entity


def utc_now_iso(clock: Any) -> str:
    return timeutil.to_iso(clock.now_utc())
