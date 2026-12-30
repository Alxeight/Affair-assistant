"""备份 / 导出 / 导入测试（FR-OPS-01）。

核心用例是规格 15 条必测里的第 13 条：
    导出 → 清空 → 导入，条目数一致（含软删除数据）。

另外覆盖三件容易「看起来对、实际错」的事：
    · 篡改一个字节必须被 checksum 拦下；
    · dry-run 必须真的不落库；
    · 导入前必须自动留一份 pre_import 快照（搞砸了能退）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from ops.backup import ENTITY_TABLES, BackupError, BackupService, load_package
from tests.conftest import ai, failed, invoke, ok


async def _seed(container) -> tuple[str, str]:
    affair = ok(await invoke(container, "affair.create", {"title": "备份演练事务", "level": "A"}))
    note = ok(await invoke(container, "note.create", {"title": "备份演练笔记", "content": "正文"}))
    return affair["id"], note["id"]


async def _count(container, table: str) -> int:
    async with container.database.session() as session:
        return int((await session.execute(text(f'SELECT COUNT(*) FROM "{table}"'))).scalar_one())


async def _wipe(container) -> None:
    async with container.database.session() as session:
        for table in reversed(ENTITY_TABLES):
            await session.execute(text(f'DELETE FROM "{table}"'))
        await session.commit()


@pytest.mark.asyncio
async def test_backup_creates_file_and_ledger(container):
    await _seed(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings, bus=container.bus)
        info = await svc.create(kind="manual")

    assert info["counts"]["affairs"] == 1
    assert info["counts"]["notes"] == 1
    package = load_package(Path(info["path"]))
    assert package["format"] == "affairs-butler-backup"
    assert package["checksum"].startswith("sha256:")

    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        listed = await svc.list()
    assert listed and listed[0]["file_exists"] is True


@pytest.mark.asyncio
async def test_tampered_package_rejected(container):
    await _seed(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        info = await svc.create()

    path = Path(info["path"])
    package = json.loads(path.read_text(encoding="utf-8"))
    package["entities"]["affairs"][0]["title"] = "被篡改的标题"

    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        with pytest.raises(BackupError, match="校验失败"):
            svc.verify(package)


@pytest.mark.asyncio
async def test_full_drill_export_wipe_restore(container):
    """规格第 13 条：导出 → 清空 → 导入，条目数一致。"""
    await _seed(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings, bus=container.bus)
        info = await svc.create()

    before = {t: await _count(container, t) for t in ENTITY_TABLES}
    await _wipe(container)
    assert await _count(container, "affairs") == 0

    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings, bus=container.bus)
        result = await svc.import_package(load_package(Path(info["path"])), "overwrite")

    assert result["dry_run"] is False
    after = {t: await _count(container, t) for t in ENTITY_TABLES}
    assert after == before

    # 恢复后的数据要能被常规查询取到（不是「行在但坏了」）
    rows = ok(await invoke(container, "affair.query", {"limit": 10}))
    assert [a["title"] for a in rows["items"]] == ["备份演练事务"]


@pytest.mark.asyncio
async def test_dry_run_changes_nothing(container):
    await _seed(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        info = await svc.create()

    await _wipe(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        result = await svc.import_package(load_package(Path(info["path"])), "overwrite", dry_run=True)

    assert result["dry_run"] is True
    assert result["plan"]["total_add"] >= 2
    assert await _count(container, "affairs") == 0


@pytest.mark.asyncio
async def test_import_leaves_pre_import_snapshot(container):
    await _seed(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings, bus=container.bus)
        info = await svc.create()
        result = await svc.import_package(load_package(Path(info["path"])), "overwrite")

    assert result["pre_backup_id"]
    kinds = []
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        kinds = [i["kind"] for i in await svc.list()]
    assert "pre_import" in kinds


@pytest.mark.asyncio
async def test_rename_strategy_creates_copies(container):
    await _seed(container)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings, bus=container.bus)
        info = await svc.create()
        await svc.import_package(load_package(Path(info["path"])), "rename")

    rows = ok(await invoke(container, "affair.query", {"limit": 10}))
    titles = sorted(a["title"] for a in rows["items"])
    assert "备份演练事务" in titles
    assert any("（导入副本）" in t for t in titles)
    assert await _count(container, "affairs") == 2


@pytest.mark.asyncio
async def test_retention_keeps_only_n_auto_backups(container):
    container.settings.backup_retention_count = 3
    await _seed(container)
    for _ in range(5):
        async with container.database.session() as session:
            svc = BackupService(session, clock=container.clock, settings=container.settings)
            await svc.create(kind="auto")

    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        items = await svc.list(limit=50)
    autos = [i for i in items if i["kind"] == "auto"]
    assert len(autos) == 3


@pytest.mark.asyncio
async def test_newer_schema_rejected(container):
    package = {
        "format": "affairs-butler-backup",
        "format_version": 1,
        "schema_version": "20991231_99",
        "entities": {},
    }
    from ops.backup import compute_checksum

    package["checksum"] = compute_checksum(package)
    async with container.database.session() as session:
        svc = BackupService(session, clock=container.clock, settings=container.settings)
        with pytest.raises(BackupError, match="请先升级应用"):
            await svc.verify_schema(package)


@pytest.mark.asyncio
async def test_ai_cannot_touch_backup(container):
    env = await invoke(container, "ops.backup.create", {}, ai())
    assert failed(env) == "PERMISSION_DENIED"
    env = await invoke(container, "ops.import.execute", {"strategy": "overwrite", "dry_run": False}, ai())
    assert failed(env) == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_backup_tool_roundtrip(container):
    await _seed(container)
    created = ok(await invoke(container, "ops.backup.create", {"note": "pytest"}))
    assert created["counts"]["affairs"] == 1

    listed = ok(await invoke(container, "ops.backup.list", {}))
    assert listed["count"] >= 1
    assert listed["retention"] >= 1

    dry = ok(await invoke(container, "ops.import.execute", {"backup_id": created["id"], "strategy": "overwrite"}))
    assert dry["dry_run"] is True
