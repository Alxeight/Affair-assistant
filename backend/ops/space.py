"""运维台「空间」视图：只报数，不给按钮。

为什么不在这里放一键清理
------------------------
删除是单向操作。运维台是个浏览器入口，会话可能被同机的人接管、手指可能
点两下、页面可能被刷新重放 —— 任何一个失手都是数据永久消失。所以这页只
回答「谁占了多大、哪些能清」，真正动手的是命令行：

    python3 -m scripts.cleanup            # 体检（默认 dry-run）
    python3 -m scripts.cleanup --all --yes

命令行有前置快照、有 dry-run、有 --yes 二次确认，网页没有这些缓冲。

口径与 scripts/cleanup.py 一致
----------------------------
两边的表清单是同一份（软删六表 + 五处孤儿关系）。改一边必须改另一边，
否则「体检说 300 行、清理只删 200 行」，比不报数更糟。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import text

# 与 scripts/cleanup.py 保持一致
SOFT_TABLES = ("affairs", "notes", "rooms", "subtasks", "messages", "demo_records")
ORPHANS = (
    ("affairs_fts", "affair_id", "affairs", "id"),
    ("notes_fts", "note_id", "notes", "id"),
    ("affair_tags", "affair_id", "affairs", "id"),
    ("subtasks", "affair_id", "affairs", "id"),
    ("messages", "room_id", "rooms", "id"),
)

CMD = "python3 -m scripts.cleanup"


def _osize(path: Path) -> int:
    try:
        return path.stat().st_size if path.exists() else 0
    except OSError:
        return 0


async def _tables(session) -> set[str]:
    rows = (
        await session.execute(
            text("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
        )
    ).all()
    return {str(r[0]) for r in rows}


async def _has_column(session, table: str, column: str) -> bool:
    try:
        rows = (await session.execute(text(f'PRAGMA table_info("{table}")'))).all()
    except Exception:  # noqa: BLE001
        return False
    return any(str(r[1]) == column for r in rows)


async def _scalar(session, sql: str, **params: Any) -> int:
    try:
        value = (await session.execute(text(sql), params)).scalar()
    except Exception:  # noqa: BLE001 - 单条查询失败不该让整页 500
        return -1
    return int(value or 0)


async def report(
    session,
    *,
    db_path: Path,
    db_bytes: int,
    log_dir: Path,
    backup_dir: Path,
    purge_days: int,
    log_days: int,
    backup_keep: int,
) -> dict[str, Any]:
    page_size = await _scalar(session, "PRAGMA page_size") or 4096
    page_count = await _scalar(session, "PRAGMA page_count")
    free_pages = await _scalar(session, "PRAGMA freelist_count")
    free_bytes = max(0, free_pages) * page_size

    existing = await _tables(session)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=purge_days)).isoformat()

    tables: list[dict[str, Any]] = []
    for name in SOFT_TABLES:
        if name not in existing or not await _has_column(session, name, "deleted_at"):
            continue
        total = await _scalar(session, f'SELECT COUNT(*) FROM "{name}"')
        deleted = await _scalar(
            session, f'SELECT COUNT(*) FROM "{name}" WHERE deleted_at IS NOT NULL'
        )
        stale = await _scalar(
            session,
            f'SELECT COUNT(*) FROM "{name}" WHERE deleted_at IS NOT NULL AND deleted_at < :cut',
            cut=cutoff,
        )
        tables.append({"table": name, "total": total, "deleted": deleted, "stale": stale})

    orphans: dict[str, int] = {}
    for child, column, parent, key in ORPHANS:
        if child not in existing or parent not in existing:
            continue
        n = await _scalar(
            session,
            f'SELECT COUNT(*) FROM "{child}" AS c WHERE NOT EXISTS '
            f'(SELECT 1 FROM "{parent}" AS p WHERE p."{key}" = c."{column}")',
        )
        if n:
            orphans[child] = n

    # ---- 文件系统 ----
    log_files = sorted(log_dir.glob("app-*.jsonl")) if log_dir.exists() else []
    log_cut = datetime.now() - timedelta(days=log_days)
    log_stale = [
        p for p in log_files if datetime.fromtimestamp(p.stat().st_mtime) < log_cut
    ]

    backup_files = sorted(backup_dir.glob("affairs_*.json")) if backup_dir.exists() else []
    backup_total = sum(_osize(p) for p in backup_files)
    backup_rows = 0
    if "backups" in existing:
        backup_rows = await _scalar(session, "SELECT COUNT(*) FROM backups")

    wal_bytes = sum(
        _osize(db_path.with_name(db_path.name + suffix)) for suffix in ("-wal", "-shm")
    )

    stale_deleted = sum(t["stale"] for t in tables)
    reclaimable = sum(_osize(p) for p in log_stale) + free_bytes

    return {
        "db": {
            "bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "free_bytes": free_bytes,
            "page_size": page_size,
            "page_count": max(0, page_count),
        },
        "tables": tables,
        "orphans": orphans,
        "logs": {
            "count": len(log_files),
            "bytes": sum(_osize(p) for p in log_files),
            "stale": len(log_stale),
            "stale_bytes": sum(_osize(p) for p in log_stale),
            "days": log_days,
        },
        "backups": {
            "count": len(backup_files),
            "bytes": backup_total,
            "rows": backup_rows,
            "keep": backup_keep,
            "dir": str(backup_dir),
        },
        "summary": {
            "stale_deleted": stale_deleted,
            "purge_days": purge_days,
            "reclaimable": reclaimable,
            "orphans": sum(orphans.values()),
        },
        "commands": {
            "check": CMD,
            "logs": f"{CMD} --logs --yes",
            "backups": f"{CMD} --backups --yes",
            "purge": f"{CMD} --purge --days {purge_days} --yes",
            "orphans": f"{CMD} --orphans --yes",
            "vacuum": f"{CMD} --vacuum --yes",
            "all": f"{CMD} --all --days {purge_days} --yes",
        },
    }
