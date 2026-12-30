"""运维台「空间」视图（v1.0.1）。

守住的规则：
1. 它是运维台的一部分 —— 必须带 X-Ops-Token，用户访问码打不开；
2. 只报数，不给按钮 —— 返回体里只有命令字符串，没有任何执行入口；
3. 口径与 `scripts/cleanup.py` 一致：软删六表、超期天数取配置、孤儿五行；
4. 数字要真的会动：造几条软删行、造一条 FTS 幽灵，页面必须看见。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from core import tenant
from tests.conftest import invoke, ok

PASSWORD = "OPS-SPACE-TEST-0123456"


def _set_password(container) -> None:
    container.settings.ops_password_hash = tenant.hash_password(PASSWORD)


async def _token(client) -> str:
    r = await client.post("/api/v1/ops/login", json={"password": PASSWORD})
    body = r.json()
    assert body["ok"] is True, body
    return body["token"]


async def _space(client, token: str) -> dict:
    r = await client.get("/api/v1/ops/space", headers={"X-Ops-Token": token})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True, body
    return body


@pytest.mark.asyncio
async def test_space_needs_ops_token(container, client):
    _set_password(container)
    r = await client.get("/api/v1/ops/space")
    assert r.status_code == 401
    assert r.json()["code"] == "OPS_AUTH_REQUIRED"


@pytest.mark.asyncio
async def test_space_returns_all_blocks(container, client):
    _set_password(container)
    body = await _space(client, await _token(client))

    for key in ("db", "tables", "orphans", "logs", "backups", "summary", "commands"):
        assert key in body, f"缺少 {key}"

    assert body["db"]["page_size"] > 0
    assert body["summary"]["purge_days"] == int(container.settings.soft_delete_retention_days)
    assert body["logs"]["days"] == int(container.settings.log_retention_days)
    assert body["backups"]["keep"] == int(container.settings.backup_retention_count)

    # 只给命令，不给执行入口
    assert set(body["commands"]) >= {"check", "logs", "backups", "purge", "orphans", "vacuum", "all"}
    assert body["commands"]["all"].endswith("--yes")
    assert "--yes" not in body["commands"]["check"], "体检那条不该带 --yes"


@pytest.mark.asyncio
async def test_space_counts_stale_soft_deleted(container, client):
    """三条软删里两条超期：stale=2，deleted=3。"""
    _set_password(container)
    ids = []
    for i in range(3):
        data = ok(await invoke(container, "affair.create", {"title": f"空间用例 {i}"}))
        ids.append(data["id"])
        ok(await invoke(container, "affair.delete", {"ids": [data["id"]]}))

    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    fresh = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    async with container.database.session() as session:
        await session.execute(
            text("UPDATE affairs SET deleted_at = :ts WHERE id = :id"),
            {"ts": old, "id": ids[0]},
        )
        await session.execute(
            text("UPDATE affairs SET deleted_at = :ts WHERE id = :id"),
            {"ts": old, "id": ids[1]},
        )
        await session.execute(
            text("UPDATE affairs SET deleted_at = :ts WHERE id = :id"),
            {"ts": fresh, "id": ids[2]},
        )
        await session.commit()

    body = await _space(client, await _token(client))
    row = next(t for t in body["tables"] if t["table"] == "affairs")
    assert row["deleted"] == 3, row
    assert row["stale"] == 2, row
    assert body["summary"]["stale_deleted"] >= 2


@pytest.mark.asyncio
async def test_space_detects_orphan_fts_row(container, client):
    """FTS 里躺着一条指向不存在事务的行 —— 搜得到、点进去 404。"""
    _set_password(container)
    async with container.database.session() as session:
        await session.execute(
            text(
                "INSERT INTO affairs_fts (affair_id, title, remark, tags_text) "
                "VALUES ('NOT-EXIST-01', '幽灵', '', '')"
            )
        )
        await session.commit()

    body = await _space(client, await _token(client))
    assert body["orphans"].get("affairs_fts") == 1
    assert body["summary"]["orphans"] >= 1


@pytest.mark.asyncio
async def test_space_sees_log_files(container, client):
    """日志目录里有文件时，条数与字节数要对得上。"""
    _set_password(container)
    log_dir = container.settings.log_path
    log_dir.mkdir(parents=True, exist_ok=True)
    target = log_dir / "app-2026-11-01.jsonl"
    target.write_text('{"event":"http.request"}\n' * 100, encoding="utf-8")

    body = await _space(client, await _token(client))
    assert body["logs"]["count"] >= 1
    assert body["logs"]["bytes"] >= target.stat().st_size
