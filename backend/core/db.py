"""数据库连接与会话（FR-CORE-01 / 3.1.3）。

一次 HTTP 请求 / 一次 Tool 调用 = 一个 Session；Service 执行完统一 commit，异常 rollback。
禁止在 Service 内部多次 commit 造成半成品状态。
"""

from __future__ import annotations

from typing import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """所有 ORM 模型的基类（贫血模型，不放行为方法）。"""


_stamp_installed = False


def install_owner_stamp() -> None:
    """给所有带 owner_id 的实体自动盖归属章（v1.0）。

    为什么用 flush 钩子而不是在每个构造函数里传：
        业务代码里有二十多处 `Affair(...)` / `Note(...)` / `Message(...)`。
        靠人逐个加参数，一定会有漏的；漏掉的那一行 owner_id 是空串，之后
        谁都查不到它（数据凭空消失），而且不会报错。与其相信记性，不如让
        "新建即归属"成为框架行为。

    只对 **当前有租户上下文** 的请求生效：迁移脚本、启动种子、运维脚本
    没有上下文，不盖章（内置人格卡、内置模板这类全局数据正需要这一点）。
    """

    global _stamp_installed
    if _stamp_installed:
        return
    _stamp_installed = True

    from sqlalchemy.orm import Session as SyncSession

    @event.listens_for(SyncSession, "before_flush")
    def _stamp_owner_id(session, flush_context, instances):  # pragma: no cover - 由 ORM 触发
        from . import tenant_ctx

        owner = tenant_ctx.current_user_id()
        if not owner:
            return
        for obj in session.new:
            if not hasattr(type(obj), "owner_id"):
                continue
            if getattr(obj, "owner_id", None):
                continue
            obj.owner_id = owner


class Database:
    def __init__(self, url: str, *, echo: bool = False, wal: bool = True) -> None:
        self.url = url
        self._wal = wal
        self.engine: AsyncEngine = create_async_engine(url, echo=echo, future=True)
        if url.startswith("sqlite"):
            self._install_sqlite_pragmas(self.engine)
        install_owner_stamp()
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
            autoflush=False,
        )

    @staticmethod
    def _install_sqlite_pragmas(engine: AsyncEngine) -> None:
        @event.listens_for(engine.sync_engine, "connect")
        def _set_pragmas(dbapi_connection, _record):  # pragma: no cover - 由驱动触发
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")       # 并发读
                cursor.execute("PRAGMA synchronous=NORMAL")     # 单机场景下性能/安全均衡
                cursor.execute("PRAGMA busy_timeout=5000")      # 锁等待 5s 而不是立刻报错
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

    def session(self) -> AsyncSession:
        return self.session_factory()

    async def dispose(self) -> None:
        await self.engine.dispose()

    @property
    def sync_url(self) -> str:
        """给 Alembic 用的同步连接串（迁移不需要异步）。"""
        return self.url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg")


async def session_scope(database: Database) -> AsyncIterator[AsyncSession]:
    """简单的作用域封装，供脚本/后台任务使用。"""
    async with database.session() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
