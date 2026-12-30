#!/usr/bin/env python3
"""空间清理：把服务器上「删了却还占着磁盘」的五类东西收掉。

为什么需要它（v1.0 的真实缺口，不是设想）：
    1. 软删除只打标记，`SOFT_DELETE_RETENTION_DAYS` 这个配置从来没被读过 ——
       实测开发库 187 条事务里 171 条是软删的，91% 的行全是垃圾。
    2. 备份保留策略只清 `auto/daily` 一种。`manual` / `pre_migration` /
       `pre_import` 永久累积 —— 在 App 或运维台点一次「备份」就多一份，永不回收。
    3. 日志 30 天滚动，但清理只在**写日志时**顺带触发；服务停着就一直不清。
    4. SQLite 删行只把页标成空闲，文件不会自己缩小，必须 VACUUM 才吐回磁盘。
    5. 父行物理消失后留下的子行 / FTS 残留（历史脏数据，搜得到点进去 404）。

用法（全部默认 dry-run，加 --yes 才落手）：
    python3 -m scripts.cleanup                          # 体检：五类各占多少
    python3 -m scripts.cleanup --logs --yes             # 删超过保留期的日志
    python3 -m scripts.cleanup --backups --yes          # 按份数滚动备份
    python3 -m scripts.cleanup --purge --days 30 --yes  # 物理删 30 天前的软删行
    python3 -m scripts.cleanup --orphans --yes          # 清父子失联的孤儿行
    python3 -m scripts.cleanup --vacuum --yes           # 压缩数据库文件
    python3 -m scripts.cleanup --all --yes              # 以上全做

安全约束：
    * 默认 dry-run，必须显式 --yes；
    * 动库之前先落一份二进制快照 data/backups/pre_cleanup_<ts>.db（sqlite 在线备份 API，
      WAL 未合并也不会漏数据），出问题可以直接覆盖回去；快照自身只留最近 3 份；
    * 日志只删 3 天前的文件 —— 当天的文件句柄还在写，删了空间也不会立刻释放；
    * 软删行物理删除时同步清 FTS 索引，否则搜索会返回「幽灵条目」；
    * VACUUM 失败（服务占着独占锁）不当错误处理，提示停服务重跑即可。
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"

# 软删除表 → 清理时连带要处理的子表 / FTS 表
# 顺序很重要：先删子表再删父表，避免留下孤儿行（SQLite 默认不开外键，不会自动级联）
SOFT_TABLES = ("affairs", "notes", "rooms", "subtasks", "messages", "demo_records")
FTS_OF = {"affairs": ("affairs_fts", "affair_id"), "notes": ("notes_fts", "note_id")}
CHILDREN = {
    "affairs": (("affair_tags", "affair_id"), ("subtasks", "affair_id")),
    "rooms": (("messages", "room_id"),),
}

# 备份分档：自动快照按份滚动，手动快照单独按份滚动（默认更宽松）
AUTO_KINDS = ("auto", "daily")

# 孤儿行：(子表, 外键列, 父表, 父主键)。父行已物理消失但子行还在 ——
# 在开发库里实测到 3 处历史脏数据，搜出来的东西点进去 404。
ORPHANS = (
    ("affairs_fts", "affair_id", "affairs", "id"),
    ("notes_fts", "note_id", "notes", "id"),
    ("affair_tags", "affair_id", "affairs", "id"),
    ("subtasks", "affair_id", "affairs", "id"),
    ("messages", "room_id", "rooms", "id"),
)


def _c(text: str, code: str, enabled: bool = True) -> str:
    return f"{code}{text}{RESET}" if enabled else text


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _load_settings() -> Any:
    """优先读项目配置；依赖缺失（比如在开发机上临时跑）时退回安装目录默认值。"""
    try:
        from core.config import get_settings

        return get_settings()
    except Exception as exc:  # noqa: BLE001 - 配置链任何一环缺失都不该让清理工具罢工
        from types import SimpleNamespace

        base = Path(__file__).resolve().parent.parent
        print(
            f"[cleanup] 读不到配置（{exc.__class__.__name__}），按安装目录默认值继续",
            file=sys.stderr,
        )
        return SimpleNamespace(
            database_url=f"sqlite+aiosqlite:///{(base / 'data' / 'affairs.db').as_posix()}",
            log_path=base / "logs",
            backup_dir=base / "data" / "backups",
            soft_delete_retention_days=30,
            log_retention_days=30,
            backup_retention_count=7,
        )


def _db_path(settings: Any) -> Path:
    """从 DATABASE_URL 反解出库文件路径（兼容相对路径与 Windows 盘符）。"""
    url = str(settings.database_url)
    for marker in ("sqlite+aiosqlite:///", "sqlite:///"):
        if marker in url:
            raw = url.split(marker, 1)[1]
            path = Path(raw)
            if not path.is_absolute():
                path = Path(__file__).resolve().parent.parent / path
            return path
    raise SystemExit(f"[cleanup] 无法从 DATABASE_URL 解析路径：{url}")


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _chunks(seq: list[str], size: int = 400) -> list[list[str]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
    ).fetchone()
    return row is not None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        return any(r[1] == column for r in conn.execute(f'PRAGMA table_info("{table}")'))
    except sqlite3.Error:
        return False


def _snapshot(conn: sqlite3.Connection, backup_dir: Path, tag: str) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"{tag}_{stamp}.db"
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def _prune_snapshots(backup_dir: Path, *, keep: int = 3) -> list[Path]:
    """清理工具自己落的 db 快照只留最近几份，否则每跑一次就多一份。"""
    snaps = sorted(backup_dir.glob("pre_cleanup_*.db"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    removed: list[Path] = []
    for path in snaps[keep:]:
        path.unlink(missing_ok=True)
        removed.append(path)
    return removed


# ---------------------------------------------------------------- 体检


def scan(conn: sqlite3.Connection, *, db_path: Path, log_dir: Path, backup_dir: Path,
         log_days: int, purge_days: int) -> dict[str, Any]:
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)

    soft: dict[str, dict[str, int]] = {}
    cutoff = datetime.now(timezone.utc) - timedelta(days=purge_days)
    for table in SOFT_TABLES:
        if not _table_exists(conn, table) or not _has_column(conn, table, "deleted_at"):
            continue
        rows = conn.execute(f'SELECT deleted_at FROM "{table}" WHERE deleted_at IS NOT NULL').fetchall()
        stale = sum(1 for (ts,) in rows if (dt := _parse_ts(ts)) and dt < cutoff)
        total = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        soft[table] = {"deleted": len(rows), "stale": stale, "total": total}

    logs = sorted(log_dir.glob("app-*.jsonl")) if log_dir.exists() else []
    log_cutoff = datetime.now() - timedelta(days=log_days)
    stale_logs = [p for p in logs if datetime.fromtimestamp(p.stat().st_mtime) < log_cutoff]

    backups = sorted(backup_dir.glob("affairs_*.json")) if backup_dir.exists() else []

    orphans: dict[str, int] = {}
    for child, column, parent, key in ORPHANS:
        if not (_table_exists(conn, child) and _table_exists(conn, parent)):
            continue
        n = int(conn.execute(
            f'SELECT COUNT(*) FROM "{child}" AS c WHERE NOT EXISTS '
            f'(SELECT 1 FROM "{parent}" AS p WHERE p."{key}" = c."{column}")'
        ).fetchone()[0])
        if n:
            orphans[child] = n

    return {
        "db_bytes": page_count * page_size,
        "free_bytes": free_pages * page_size,
        "wal_bytes": sum(
            (db_path.with_name(db_path.name + suffix).stat().st_size
             for suffix in ("-wal", "-shm")
             if db_path.with_name(db_path.name + suffix).exists()),
            0,
        ),
        "soft": soft,
        "orphans": orphans,
        "logs": {"count": len(logs), "bytes": sum(p.stat().st_size for p in logs),
                 "stale": len(stale_logs),
                 "stale_bytes": sum(p.stat().st_size for p in stale_logs)},
        "backups": {"count": len(backups), "bytes": sum(p.stat().st_size for p in backups),
                    "dir": str(backup_dir)},
    }


def print_scan(info: dict[str, Any], *, purge_days: int, log_days: int) -> None:
    print(_c("\n=== 1. 数据库 ===", BOLD))
    print(f"    文件     {human_bytes(info['db_bytes'])}  （WAL/SHM {human_bytes(info['wal_bytes'])}）")
    print(f"    空闲页   {human_bytes(info['free_bytes'])}   这是删行留下的空洞，VACUUM 才能吐回磁盘")

    print(_c(f"\n=== 2. 软删除残留（超过 {purge_days} 天可清） ===", BOLD))
    if not info["soft"]:
        print("    没有带 deleted_at 的表")
    else:
        print(f"    {'表':<16}{'总行':>8}{'已删':>8}{'超期可清':>10}")
        for table, stat in info["soft"].items():
            mark = YELLOW if stat["stale"] else DIM
            stale = _c(f"{stat['stale']:>10}", mark)
            print(f"    {table:<16}{stat['total']:>8}{stat['deleted']:>8}{stale}")

    logs = info["logs"]
    print(_c(f"\n=== 3. 日志（超过 {log_days} 天可清） ===", BOLD))
    print(f"    文件     {logs['count']} 个，{human_bytes(logs['bytes'])}")
    print(f"    超期     {logs['stale']} 个，{human_bytes(logs['stale_bytes'])}")

    b = info["backups"]
    print(_c("\n=== 4. 备份 ===", BOLD))
    print(f"    文件     {b['count']} 个，{human_bytes(b['bytes'])}")
    print(f"    目录     {b['dir']}")

    orphans = info.get("orphans") or {}
    print(_c("\n=== 5. 孤儿行（父行已不存在） ===", BOLD))
    if not orphans:
        print("    " + _c("没有", DIM))
    else:
        for table, n in orphans.items():
            print(f"    {table:<16}{n:>8} 行")
        print("    " + _c("搜得到但点进去 404，属于历史脏数据，--orphans 可清", DIM))
    print()


# ---------------------------------------------------------------- 日志


def clean_logs(log_dir: Path, *, days: int, dry_run: bool) -> tuple[int, int]:
    if not log_dir.exists():
        return 0, 0
    cutoff = datetime.now() - timedelta(days=days)
    keep_today = datetime.now().strftime("%Y-%m-%d")
    targets = []
    for path in sorted(log_dir.glob("app-*.jsonl")):
        if keep_today in path.name:          # 当天的文件句柄还在写，不动
            continue
        if datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
            targets.append(path)

    freed = sum(p.stat().st_size for p in targets)
    for path in targets:
        print(f"    - {path.name:<28} {human_bytes(path.stat().st_size):>10}")
        if not dry_run:
            path.unlink(missing_ok=True)
    return len(targets), freed


# ---------------------------------------------------------------- 备份


def clean_backups(conn: sqlite3.Connection, backup_dir: Path, *,
                  keep_auto: int, keep_manual: int, dry_run: bool) -> tuple[int, int]:
    if not _table_exists(conn, "backups"):
        return 0, 0
    rows = conn.execute(
        "SELECT id, path, kind, size_bytes FROM backups ORDER BY created_at DESC, id DESC"
    ).fetchall()

    seen: set[str] = set()
    drop: list[tuple[str, str, int]] = []      # (id, path, size)
    counters = {"auto": 0, "manual": 0}
    for backup_id, path, kind, size in rows:
        kind = (kind or "manual").lower()
        bucket = "auto" if kind in AUTO_KINDS else "manual"
        keep = keep_auto if bucket == "auto" else keep_manual
        p = Path(path)
        seen.add(p.name)
        if not p.exists():
            # 台账里登记了但文件没了：死记录，清掉但不占保留名额
            drop.append((backup_id, path, 0))
            continue
        counters[bucket] += 1
        if counters[bucket] > keep:
            drop.append((backup_id, path, int(size or p.stat().st_size)))

    # 台账里没有的孤儿文件：无法通过备份 id 恢复，属于垃圾
    orphans: list[Path] = []
    if backup_dir.exists():
        for p in sorted(backup_dir.glob("affairs_*.json")):
            if p.name not in seen:
                orphans.append(p)

    freed = sum(s for _, _, s in drop) + sum(p.stat().st_size for p in orphans)
    for _, path, size in drop:
        print(f"    - {Path(path).name:<62} {human_bytes(size):>10}")
    for p in orphans:
        print(f"    - {p.name:<62} {human_bytes(p.stat().st_size):>10}  （孤儿）")

    if not dry_run:
        for backup_id, path, _ in drop:
            Path(path).unlink(missing_ok=True)
            conn.execute("DELETE FROM backups WHERE id = ?", (backup_id,))
        for p in orphans:
            p.unlink(missing_ok=True)
        conn.commit()
    return len(drop) + len(orphans), freed


# ---------------------------------------------------------------- 软删除


def purge_soft_deleted(conn: sqlite3.Connection, *, days: int, dry_run: bool) -> tuple[int, int]:
    """物理删除超过 N 天的软删行，连带子表与 FTS 索引。"""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
    before_pages = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)

    def stale_ids(table: str) -> list[str]:
        if not _table_exists(conn, table) or not _has_column(conn, table, "deleted_at"):
            return []
        rows = conn.execute(f'SELECT id, deleted_at FROM "{table}" WHERE deleted_at IS NOT NULL').fetchall()
        return [str(i) for i, ts in rows if (dt := _parse_ts(ts)) and dt < cutoff]

    plan: list[tuple[str, list[str], dict[str, int]]] = []
    covered: dict[str, set[str]] = {}          # 已被父表连带带走的子行 id，避免重复计数
    for table in SOFT_TABLES:
        ids = stale_ids(table)
        if covered.get(table):
            ids = [i for i in ids if i not in covered[table]]
        extra: dict[str, int] = {}
        for child, column in CHILDREN.get(table, ()):
            if not _table_exists(conn, child) or not ids:
                continue
            if child in SOFT_TABLES:
                # 子表自己也带 deleted_at：收集 id，后续轮次跳过，避免「删两遍、数两遍」
                got: set[str] = set()
                for chunk in _chunks(ids):
                    marks = ",".join("?" * len(chunk))
                    got |= {str(r[0]) for r in conn.execute(
                        f'SELECT id FROM "{child}" WHERE "{column}" IN ({marks})', chunk)}
                fresh = got - covered.setdefault(child, set())
                covered[child] |= got
                if fresh:
                    extra[child] = len(fresh)
            else:
                n = 0
                for chunk in _chunks(ids):
                    marks = ",".join("?" * len(chunk))
                    n += int(conn.execute(
                        f'SELECT COUNT(*) FROM "{child}" WHERE "{column}" IN ({marks})', chunk
                    ).fetchone()[0])
                if n:
                    extra[child] = n
        if ids:
            plan.append((table, ids, extra))

    if not plan:
        return 0, 0

    total_rows = sum(len(ids) for _, ids, _ in plan) + sum(
        n for _, _, extra in plan for n in extra.values()
    )
    for table, ids, extra in plan:
        tail = "".join(f"，连带 {c} {n} 行" for c, n in extra.items())
        print(f"    - {table:<16} {len(ids):>6} 行{tail}")

    if dry_run:
        # 只估算，不落手：删行不会立刻缩小文件，必须配合 --vacuum
        return total_rows, 0

    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, ids, _ in plan:
            for chunk in _chunks(ids):
                marks = ",".join("?" * len(chunk))
                # 子表先走（含未打删除标记的孤儿行）
                for child, column in CHILDREN.get(table, ()):
                    if _table_exists(conn, child):
                        conn.execute(
                            f'DELETE FROM "{child}" WHERE "{column}" IN ({marks})', chunk
                        )
                if table in FTS_OF:
                    fts, column = FTS_OF[table]
                    if _table_exists(conn, fts):
                        conn.execute(f'DELETE FROM "{fts}" WHERE "{column}" IN ({marks})', chunk)
                conn.execute(f'DELETE FROM "{table}" WHERE id IN ({marks})', chunk)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    after_pages = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    # 删行后空间进了 freelist，真正回收发生在 VACUUM
    return total_rows, max(0, before_pages - after_pages) * page_size


def clean_orphans(conn: sqlite3.Connection, *, dry_run: bool) -> int:
    """删掉「父行已不存在」的子行。纯脏数据，不涉及任何正常业务行。"""
    total = 0
    for child, column, parent, key in ORPHANS:
        if not (_table_exists(conn, child) and _table_exists(conn, parent)):
            continue
        where = (f'NOT EXISTS (SELECT 1 FROM "{parent}" AS p '
                 f'WHERE p."{key}" = c."{column}")')
        n = int(conn.execute(f'SELECT COUNT(*) FROM "{child}" AS c WHERE {where}').fetchone()[0])
        if not n:
            continue
        print(f"    - {child:<16} {n:>6} 行")
        total += n
        if not dry_run:
            conn.execute(f'DELETE FROM "{child}" WHERE rowid IN '
                         f'(SELECT c.rowid FROM "{child}" AS c WHERE {where})')
    if not dry_run:
        conn.commit()
    return total


def vacuum(conn: sqlite3.Connection, *, dry_run: bool) -> int:
    if dry_run:
        return 0
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA optimize")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as exc:
        print(f"    {_c('跳过', YELLOW)}：VACUUM 需要独占，服务正在跑 —— {exc}", file=sys.stderr)
        print("    停服务后重跑：systemctl stop affair-manager && "
              "python3 -m scripts.cleanup --vacuum --yes && systemctl start affair-manager",
              file=sys.stderr)
        return -1
    return 0


# ---------------------------------------------------------------- 主流程


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="清理日志 / 备份 / 软删除残留 / 数据库空洞（默认 dry-run）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--logs", action="store_true", help="清理超期运行日志")
    ap.add_argument("--backups", action="store_true", help="按份数滚动备份文件")
    ap.add_argument("--purge", action="store_true", help="物理删除超期软删行")
    ap.add_argument("--orphans", action="store_true", help="清理父子失联的孤儿行")
    ap.add_argument("--vacuum", action="store_true", help="压缩数据库（回收空洞）")
    ap.add_argument("--all", action="store_true", help="以上全做")
    ap.add_argument("--days", type=int, default=None, help="软删除保留天数（默认取配置）")
    ap.add_argument("--log-days", type=int, default=None, help="日志保留天数（默认取配置）")
    ap.add_argument("--keep-auto", type=int, default=None, help="自动备份保留份数")
    ap.add_argument("--keep-manual", type=int, default=3, help="手动备份保留份数（默认 3）")
    ap.add_argument("--yes", action="store_true", help="确认执行")
    ap.add_argument("--json", action="store_true", help="只输出机器可读结果")
    args = ap.parse_args(argv)

    settings = _load_settings()
    db_path = _db_path(settings)
    log_dir = Path(settings.log_path)
    backup_dir = Path(settings.backup_dir)
    purge_days = args.days if args.days is not None else int(settings.soft_delete_retention_days)
    log_days = args.log_days if args.log_days is not None else int(settings.log_retention_days)
    keep_auto = args.keep_auto if args.keep_auto is not None else int(settings.backup_retention_count)

    do_logs = args.logs or args.all
    do_backups = args.backups or args.all
    do_purge = args.purge or args.all
    do_orphans = args.orphans or args.all
    do_vacuum = args.vacuum or args.all
    dry_run = not args.yes

    if not db_path.exists():
        print(f"[cleanup] 数据库不存在：{db_path}", file=sys.stderr)
        return 2

    if not (do_logs or do_backups or do_purge or do_orphans or do_vacuum):
        conn = sqlite3.connect(str(db_path), timeout=10)
        try:
            info = scan(conn, db_path=db_path, log_dir=log_dir, backup_dir=backup_dir,
                        log_days=log_days, purge_days=purge_days)
        finally:
            conn.close()
        if args.json:
            import json
            print(json.dumps({k: v for k, v in info.items() if k != "backups"}
                             | {"backups_dir": info["backups"]["dir"]},
                             ensure_ascii=False, indent=2))
            return 0
        print(_c(f"\n事务管家 · 空间体检", BOLD))
        print(f"    库      {db_path}")
        print(f"    日志    {log_dir}")
        print_scan(info, purge_days=purge_days, log_days=log_days)
        print(_c("只体检，没动任何文件。要清就加 "
                 "--logs / --backups / --purge / --orphans / --vacuum --yes。\n", DIM))
        return 0

    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.isolation_level = None
    try:
        info = scan(conn, db_path=db_path, log_dir=log_dir, backup_dir=backup_dir,
                    log_days=log_days, purge_days=purge_days)
        before_db = info["db_bytes"]
        before_logs = info["logs"]["bytes"]
        before_backups = info["backups"]["bytes"]

        if do_purge or do_vacuum:
            # 动库之前先落快照：purge 删下去就回不来了
            if dry_run:
                print(_c("\n[dry-run] 会先落一份快照，再改库（加 --yes 才执行）", DIM))
            else:
                snap = _snapshot(conn, backup_dir, "pre_cleanup")
                print(_c(f"\n已落前置快照：{snap}", GREEN))
                for old in _prune_snapshots(backup_dir):
                    print(f"    回收旧快照 {old.name}", DIM)

        total_files = 0
        total_rows = 0

        if do_logs:
            print(_c(f"\n=== 清理日志（保留 {log_days} 天） ===", BOLD))
            n, freed = clean_logs(log_dir, days=log_days, dry_run=dry_run)
            total_files += n
            print(f"    {n} 个文件，{human_bytes(freed)}" + ("（dry-run）" if dry_run else ""))
            if not n:
                print("    " + _c("没有超期日志", DIM))

        if do_backups:
            print(_c(f"\n=== 清理备份（自动留 {keep_auto} 份 / 手动留 {args.keep_manual} 份） ===", BOLD))
            n, freed = clean_backups(conn, backup_dir, keep_auto=keep_auto,
                                     keep_manual=args.keep_manual, dry_run=dry_run)
            total_files += n
            print(f"    {n} 个文件，{human_bytes(freed)}" + ("（dry-run）" if dry_run else ""))
            if not n:
                print("    " + _c("没有超期备份", DIM))

        if do_purge:
            print(_c(f"\n=== 物理删除软删行（超过 {purge_days} 天） ===", BOLD))
            n, _ = purge_soft_deleted(conn, days=purge_days, dry_run=dry_run)
            total_rows += n
            print(f"    {n} 行" + ("（dry-run）" if dry_run else ""))
            if not n:
                print("    " + _c("没有超期软删行", DIM))

        if do_orphans:
            print(_c("\n=== 清理孤儿行 ===", BOLD))
            n = clean_orphans(conn, dry_run=dry_run)
            total_rows += n
            print(f"    {n} 行" + ("（dry-run）" if dry_run else ""))
            if not n:
                print("    " + _c("没有孤儿行", DIM))

        if do_vacuum:
            print(_c("\n=== 压缩数据库 ===", BOLD))
            if dry_run:
                print(f"    预计可回收 {human_bytes(info['free_bytes'])}（dry-run）")
            else:
                rc = vacuum(conn, dry_run=False)
                if rc == 0:
                    print(f"    已 VACUUM" + ("，空洞回收完成" if info["free_bytes"] else ""))

        after_db = db_path.stat().st_size if db_path.exists() else 0
        print(_c("\n=== 结果 ===", BOLD))
        print(f"    数据库   {human_bytes(before_db)} → {human_bytes(after_db)}")
        print(f"    日志     {human_bytes(before_logs)} → "
              f"{human_bytes(sum(p.stat().st_size for p in log_dir.glob('app-*.jsonl')))}")
        print(f"    备份     {human_bytes(before_backups)} → "
              f"{human_bytes(sum(p.stat().st_size for p in backup_dir.glob('affairs_*.json')))}")
        print(f"    处理     {total_files} 个文件、{total_rows} 行"
              + (_c("（dry-run，什么都没动；加 --yes 执行）", YELLOW) if dry_run else ""))
        print()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
