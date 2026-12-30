"""清空业务数据，保留表结构与迁移版本（M3 补丁）。

为什么需要它：M0–M2 的交付库里累积了开发期验收残留（「写周报测试」「网页验收-…」），
而 M3 的第一条验收是「无数据时 AI 必须说未查询到」——库里有假事务，这条就验不出来。

行为：
  - 清空所有业务表（含 FTS 索引、审计、幂等、事件日志）；
  - FTS5 影子表（*_fts_data 等）不直接动，虚拟表本体走专用 delete-all 命令；
  - 保留 `alembic_version` / `schema_migrations`，所以清完仍是「已迁移的空库」；
  - 反射式枚举表，将来新增表不需要改本脚本。

用法（在 backend/ 下，**不可撤销**）：
    ./.venv/Scripts/python.exe scripts/reset_data.py --yes
    ./.venv/Scripts/python.exe scripts/reset_data.py --yes --keep-audit   # 保留审计与事件日志
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.config import Settings  # noqa: E402

KEEP_ALWAYS = {"alembic_version", "schema_migrations"}
KEEP_WITH_AUDIT = {"event_logs", "tool_audit_logs", "idempotency_records"}


def resolve_db_path() -> Path:
    url = Settings().database_url
    if not url.startswith("sqlite"):
        raise SystemExit(f"本脚本只处理 SQLite，当前 database_url={url}")
    raw = url.split("///", 1)[-1]
    path = Path(raw)
    if not path.is_absolute():
        path = (BASE_DIR / path).resolve()
    if not path.exists():
        raise SystemExit(f"数据库不存在：{path}（先执行 python -m alembic upgrade head）")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="清空业务数据，保留结构")
    parser.add_argument("--yes", action="store_true", help="确认执行（必须显式给出）")
    parser.add_argument("--keep-audit", action="store_true", help="保留事件日志/审计/幂等记录")
    parser.add_argument("--dry-run", action="store_true", help="只统计不删除")
    args = parser.parse_args()

    path = resolve_db_path()
    conn = sqlite3.connect(path)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "select name from sqlite_master where type='table' and name not like 'sqlite_%'"
            )
        ]
        counts = {t: conn.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}
        # FTS5 虚拟表（affairs_fts / notes_fts / 将来的 *_fts）：本体可用普通 DELETE，
        # 但其影子表（<fts>_data/_idx/_content/_docsize/_config）由 FTS5 内部维护，
        # 直接 DELETE 会把索引文件头清掉，之后任何访问都报
        # "invalid fts5 file format ... run 'rebuild'"（M4 交付清理时踩过）。
        fts_tables = [t for t in tables if t.endswith("_fts")]
        shadow_prefixes = tuple(f + "_" for f in fts_tables)
        business = [t for t in tables if not t.startswith(shadow_prefixes)]

        print(f"数据库：{path}")
        for t in sorted(business):
            if counts[t]:
                print(f"  {t:24s} {counts[t]}")

        if args.dry_run:
            print("（--dry-run，未做任何修改）")
            return 0
        if not args.yes:
            print("\n危险操作：将清空上表全部数据且不可撤销。确认请加 --yes")
            return 1

        conn.execute("PRAGMA foreign_keys=OFF")
        removed = 0
        for t in business:
            if t in KEEP_ALWAYS or (args.keep_audit and t in KEEP_WITH_AUDIT):
                continue
            removed += conn.execute(f'DELETE FROM "{t}"').rowcount
        # FTS5 虚拟表清空用专用命令（普通 DELETE 对外部内容表不同步索引）
        for f in fts_tables:
            try:
                conn.execute(f'INSERT INTO "{f}"("{f}") VALUES(\'delete-all\')')
            except sqlite3.OperationalError:
                pass
        conn.commit()
        conn.execute("VACUUM")
        print(f"\n已清空 {removed} 行；表结构与迁移版本保留")
        remaining = {
            t: conn.execute(f'select count(*) from "{t}"').fetchone()[0] for t in business
        }
        dirty = {t: n for t, n in remaining.items() if n and t not in KEEP_ALWAYS}
        print("复核：", "全部为空" if not dirty else f"仍有数据 {dirty}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
