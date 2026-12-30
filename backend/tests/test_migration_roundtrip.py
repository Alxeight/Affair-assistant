"""迁移管理（FR-CORE-06）。

验收：空库 upgrade → 建全表；downgrade base → 无残留；再 upgrade → 恢复。
以及启动自检的三种判定：未初始化 / 落后 / 一致。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from core import config, migrations_hint

BACKEND = Path(__file__).resolve().parent.parent

CORE_TABLES = {
    "alembic_version",
    "schema_migrations",
    "event_logs",
    "tool_audit_logs",
    "idempotency_records",
    "backups",
}


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    return cfg


async def _tables(db_path: Path) -> set[str]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).all()
        return {r[0] for r in rows}
    finally:
        await engine.dispose()


async def test_upgrade_downgrade_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    config.reset_settings_cache()

    cfg = _alembic_config()
    command.upgrade(cfg, "head")
    tables = await _tables(db_path)
    assert CORE_TABLES.issubset(tables)
    assert "demo_records" in tables

    command.downgrade(cfg, "base")
    tables_after = await _tables(db_path)
    assert tables_after == {"alembic_version"}

    command.upgrade(cfg, "head")
    assert CORE_TABLES.issubset(await _tables(db_path))
    config.reset_settings_cache()


async def test_projection_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "projection.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    config.reset_settings_cache()

    command.upgrade(_alembic_config(), "head")

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.connect() as conn:
        version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()
        projection = (await conn.execute(text("SELECT version FROM schema_migrations"))).all()
    await engine.dispose()
    config.reset_settings_cache()

    assert version == migrations_hint.EXPECTED_HEAD
    assert [row[0] for row in projection] == [version]


class _DB:
    """最小 database 替身：只需要 .session()。"""

    def __init__(self, engine) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy.ext.asyncio import async_sessionmaker

        self.session = async_sessionmaker(engine, expire_on_commit=False)


async def test_startup_check_states(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    db = _DB(engine)

    # 1) 未初始化
    state = await migrations_hint.check(db)
    assert state.status == "uninitialized"

    # 2) 版本落后
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
        await conn.execute(text("INSERT INTO alembic_version VALUES ('20260101_01')"))
    state = await migrations_hint.check(db)
    assert state.status == "behind"
    assert "alembic upgrade head" in state.message

    # 3) 版本超前
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE alembic_version SET version_num='20990101_99'"))
    state = await migrations_hint.check(db)
    assert state.status == "ahead"

    # 4) 一致
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE alembic_version SET version_num=:v"), {"v": migrations_hint.EXPECTED_HEAD}
        )
    state = await migrations_hint.check(db)
    assert state.ok is True

    await engine.dispose()


async def test_assert_ready_raises(tmp_path: Path) -> None:
    db_path = tmp_path / "raise.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")

    with pytest.raises(migrations_hint.MigrationStateError):
        await migrations_hint.assert_ready(_DB(engine))
    await engine.dispose()
