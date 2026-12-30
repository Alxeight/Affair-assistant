"""出厂级重置（M5 / FR-OPS-01 配套运维工具）。

用途：把交付库恢复成「刚安装完」的状态 —— 业务数据、过程记录、运行日志全部清空，
但保留产品出厂自带的种子配置，使各模块开箱即可运行。

保留白名单（不可配）：
    alembic_version     迁移版本，清掉会导致首次启动判定为「未迁移」
    schema_migrations   迁移历史投影
    ai_models           5 张内置人格卡，AI 会议室依赖
    note_templates      5 套内置模板，笔记模板库依赖

用法：
    python scripts/factory_reset.py --yes                 # 正式执行
    python scripts/factory_reset.py --dry-run             # 只看清单不落手
    python scripts/factory_reset.py --yes --keep-logs     # 保留 logs/*.jsonl

安全约束：
    1. 默认 dry-run，必须显式 --yes 才落手；
    2. 落手前先做一次完整快照（data/backups/pre_reset_<ts>.db），可回滚；
    3. 快照使用 sqlite3 在线备份 API，WAL 未合并也不会漏数据；
    4. 全程单事务，失败整体回滚。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = BASE_DIR / "data" / "affairs.db"
BACKUP_DIR = BASE_DIR / "data" / "backups"
LOG_DIR = BASE_DIR / "logs"

# 出厂必须保留的表（其余一律清空）
KEEP_TABLES: frozenset[str] = frozenset({
    "alembic_version",
    "schema_migrations",
    "ai_models",
    "note_templates",
})

# FTS 虚拟表不需要重建 DDL，清空即可（重建由 affairs.fts / notes.fts 负责）
FTS_TABLES: tuple[str, ...] = ("affairs_fts", "notes_fts")


def _user_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _counts(conn: sqlite3.Connection, tables: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in tables:
        try:
            out[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])  # noqa: sql-string-format 表名来自 sqlite_master 白名单
        except sqlite3.Error:
            out[t] = -1
    return out


def _snapshot(conn: sqlite3.Connection, db_path: Path, tag: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"{tag}_{ts}.db"
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def _is_fts_shadow(name: str) -> bool:
    """FTS5 的影子表（*_data/_idx/_content/_docsize/_config）。

    必须靠 `DELETE FROM 虚拟表` 间接清理，直接 DELETE 影子表会把索引搞坏。
    """
    return any(name.startswith(f"{fts}_") for fts in FTS_TABLES)


def reset(db_path: Path, *, dry_run: bool, keep_logs: bool) -> int:
    if not db_path.exists():
        print(f"[factory-reset] 数据库不存在：{db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.isolation_level = None  # 手动控制事务
    try:
        all_tables = _user_tables(conn)
        wipe = [
            t for t in all_tables
            if t not in KEEP_TABLES and t not in FTS_TABLES and not _is_fts_shadow(t)
        ]
        fts_clear = [t for t in all_tables if t in FTS_TABLES]
        before = _counts(conn, all_tables)

        print(f"[factory-reset] 数据库：{db_path}")
        print(
            f"[factory-reset] 共 {len(all_tables)} 张表，"
            f"将清空 {len(wipe)} 张业务表 + {len(fts_clear)} 张 FTS 索引，"
            f"保留 {len(KEEP_TABLES)} 张"
        )
        for t in all_tables:
            if _is_fts_shadow(t):
                continue
            mark = "保留" if t in KEEP_TABLES else "清空"
            print(f"    {mark}  {t:26} {before[t]:>6} 行")

        if dry_run:
            print("[factory-reset] dry-run 结束，未做任何修改（加 --yes 才执行）")
            return 0

        snap = _snapshot(conn, db_path, "pre_reset")
        print(f"[factory-reset] 已生成前置快照：{snap}")

        conn.execute("BEGIN IMMEDIATE")
        try:
            for t in wipe:
                conn.execute(f'DELETE FROM "{t}"')  # noqa: sql-string-format 同上
            for fts in fts_clear:
                # 走虚拟表删除，FTS5 自己维护影子表
                conn.execute(f'DELETE FROM "{fts}"')  # noqa: sql-string-format 同上
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA optimize")

        after = _counts(conn, all_tables)
        dirty = {t: after[t] for t in wipe if after[t] != 0}
        if dirty:
            print(f"[factory-reset] 警告：仍有残留 {dirty}", file=sys.stderr)
            return 3

        # 清理运行日志与零字节空壳库
        removed_logs = 0
        if not keep_logs and LOG_DIR.exists():
            for p in LOG_DIR.glob("*"):
                if p.is_file() and p.suffix in (".jsonl", ".log"):
                    p.unlink()
                    removed_logs += 1
        stray = []
        for p in (BASE_DIR / "data").glob("*.db"):
            if p != db_path and p.stat().st_size == 0:
                p.unlink()
                stray.append(p.name)

        size = db_path.stat().st_size
        print(
            f"[factory-reset] 完成：清空 {len(wipe)} 张表，"
            f"删除日志 {removed_logs} 个，清理空壳库 {len(stray)} 个，"
            f"数据库体积 {size / 1024:.0f} KB"
        )
        print(f"[factory-reset] 保留：{sorted(KEEP_TABLES)}")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把数据库重置为出厂状态")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="数据库路径")
    ap.add_argument("--yes", action="store_true", help="确认执行（缺省为 dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="只打印清单")
    ap.add_argument("--keep-logs", action="store_true", help="保留 logs/ 下的运行日志")
    args = ap.parse_args(argv)

    dry = args.dry_run or not args.yes
    return reset(args.db, dry_run=dry, keep_logs=args.keep_logs)


if __name__ == "__main__":
    raise SystemExit(main())
