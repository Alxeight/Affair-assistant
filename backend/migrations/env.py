"""Alembic 环境（FR-CORE-06）。

两个刻意的选择：
1. 迁移走**同步** engine，与应用的 async engine 指向同一个 SQLite 文件
   —— async 迁移的坑（greenlet 缺失、事件循环绑定）远多于它带来的收益；
2. 迁移完成后把版本写入 schema_migrations 投影表，
   真源始终是 alembic_version，本表只供人查看"何时上过哪版"。
"""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, inspect, pool, text

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.config import get_settings            # noqa: E402
from core.db import Base                        # noqa: E402
import core.models                              # noqa: F401,E402  确保表被注册
import selfcheck.models                         # noqa: F401,E402
import affairs.models                           # noqa: F401,E402

config = context.config
settings = get_settings()
target_metadata = Base.metadata


def _sync_url() -> str:
    return settings.database_url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg")


def _sync_projection(connection) -> None:
    """把 alembic_version 投影进 schema_migrations（失败静默，不影响迁移结果）。"""
    try:
        inspector = inspect(connection)
        tables = inspector.get_table_names()
        if "alembic_version" not in tables:
            return
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
        if not version or "schema_migrations" not in tables:
            return
        # 降级后清掉已经不存在的版本记录
        connection.execute(
            text("DELETE FROM schema_migrations WHERE version <> :v"), {"v": version}
        )
        exists = connection.execute(
            text("SELECT COUNT(*) FROM schema_migrations WHERE version = :v"), {"v": version}
        ).scalar()
        if not exists:
            connection.execute(
                text(
                    "INSERT INTO schema_migrations (version, description, applied_at) "
                    "VALUES (:v, :d, :t)"
                ),
                {
                    "v": version,
                    "d": "alembic upgrade",
                    "t": __import__("datetime").datetime.now(
                        __import__("datetime").timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00"),
                },
            )
        connection.commit()
    except Exception as exc:  # pragma: no cover
        print(f"[alembic] schema_migrations 投影跳过：{exc}", file=sys.stderr)


def run_migrations_offline() -> None:
    context.configure(
        url=_sync_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_sync_url(), poolclass=pool.NullPool, future=True)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
        _sync_projection(connection)
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
