"""运维命令行（FR-OPS-01 §5 交付物「备份/恢复/迁移的命令行工具入口」）。

    python -m ops.cli backup                 # 立刻备份一次
    python -m ops.cli list                   # 看台账
    python -m ops.cli restore --id <备份ID>   # 覆盖式恢复（需 --yes）
    python -m ops.cli export                 # 导出包（同格式）
    python -m ops.cli import --path x.json --strategy merge
    python -m ops.cli drill                  # 演练：在临时库上跑完整闭环

为什么要有 drill：
    「备份能跑通」和「备份能恢复」是两件事。drill 每次都在临时库里做一遍
    「造数据 → 备份 → 清空 → 恢复 → 比对」，跑通才敢说备份是有效的。
    它对真实库只读，不会碰你的数据。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from sqlalchemy import text as sql_text

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def _boot(settings=None):
    from app import create_app
    from core.config import get_settings

    return create_app(settings or get_settings())


async def _run(fn, args):
    app = _boot()
    container = app.state.container
    await container.startup()
    try:
        return await fn(container, args)
    finally:
        await container.shutdown()


def _service(container, session):
    from ops.backup import BackupService

    return BackupService(
        session, clock=container.clock, settings=container.settings, bus=container.bus
    )


async def cmd_backup(container, args) -> int:
    async with container.database.session() as session:
        info = await _service(container, session).create(kind=args.kind, note=args.note)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    print(f"\n备份完成：{info['path']}（{info['size_bytes'] / 1024:.1f} KB）")
    return 0


async def cmd_list(container, args) -> int:
    async with container.database.session() as session:
        items = await _service(container, session).list(limit=args.limit)
    if not items:
        print("暂无备份记录")
        return 0
    print(f"{'ID':<28} {'类型':<14} {'大小':>9}  创建时间           文件")
    for item in items:
        size = f"{item['size_bytes'] / 1024:.0f}KB"
        flag = "" if item["file_exists"] else "  (文件已丢失)"
        print(f"{item['id']:<28} {item['kind']:<14} {size:>9}  {item['created_at'][:19]}  {item['path']}{flag}")
    return 0


async def cmd_export(container, args) -> int:
    async with container.database.session() as session:
        info = await _service(container, session).create(kind="manual", note=args.note or "export")
    print(f"导出完成：{info['path']}")
    return 0


async def cmd_import(container, args) -> int:
    from ops.backup import BackupError, load_package

    path = Path(args.path)
    try:
        package = load_package(path)
        async with container.database.session() as session:
            result = await _service(container, session).import_package(
                package, strategy=args.strategy, dry_run=not args.yes
            )
    except BackupError as exc:
        print(f"导入失败：{exc}", file=sys.stderr)
        return 1

    if result["dry_run"]:
        print("演练结果（未落库）：")
        print(json.dumps(result["plan"], ensure_ascii=False, indent=2))
        print("\n确认无误后加 --yes 执行。")
        return 0
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


async def cmd_restore(container, args) -> int:
    from ops.backup import BackupError, load_package

    async with container.database.session() as session:
        svc = _service(container, session)
        if args.id:
            items = await svc.list(limit=100)
            match = next((i for i in items if i["id"] == args.id), None)
            if not match:
                print(f"未找到备份：{args.id}", file=sys.stderr)
                return 1
            path = Path(match["path"])
        elif args.path:
            path = Path(args.path)
        else:
            print("必须指定 --id 或 --path", file=sys.stderr)
            return 1

        if not args.yes:
            try:
                package = load_package(path)
                plan = await svc.plan_import(package, "overwrite")
            except BackupError as exc:
                print(f"无法恢复：{exc}", file=sys.stderr)
                return 1
            print(f"将以 {path} 覆盖当前库，预计恢复 {plan.to_dict()['total_add']} 行。")
            print("确认后加 --yes 执行（执行前会自动备份当前库）。")
            return 0

        try:
            package = load_package(path)
            result = await svc.import_package(package, "overwrite")
        except BackupError as exc:
            print(f"恢复失败：{exc}", file=sys.stderr)
            return 1
    print(f"恢复完成。恢复前快照：{result['pre_backup_path']}")
    return 0


async def cmd_drill(_container, args) -> int:
    """在临时库上做「造数据 → 备份 → 清空 → 恢复 → 比对」。"""
    from core.config import Settings
    from core.db import Base
    from gateway.schemas import Actor
    from ops.backup import BackupService

    with tempfile.TemporaryDirectory(prefix="ops-drill-") as tmp:
        settings = Settings(
            database_url=f"sqlite+aiosqlite:///{(Path(tmp) / 'drill.db').as_posix()}",
            data_dir_override=str(Path(tmp) / "data"),
            log_dir=str(Path(tmp) / "logs"),
            log_level="WARN",
            log_format="console",
            skip_migration_check=True,
            reminder_autostart=False,
            backup_on_startup=False,
            event_flush_window_sec=0.05,
        )
        app = _boot(settings)
        c = app.state.container
        async with c.database.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(sql_text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS affairs_fts USING fts5("
                "affair_id UNINDEXED, title, remark, tags_text, tokenize='unicode61')"
            ))
            await conn.execute(sql_text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
                "note_id UNINDEXED, title, content, tags_text, tokenize='unicode61')"
            ))
        await c.startup()
        try:
            user = Actor(type="user", id="drill")
            for i in range(5):
                env = await c.gateway.invoke("affair.create", {"title": f"演练事务{i}"}, user)
                if not env.ok:
                    print(f"造数据失败：{env.error}", file=sys.stderr)
                    return 1
            await c.gateway.invoke("note.create", {"title": "演练笔记", "content": "x"}, user)

            async with c.database.session() as session:
                svc = BackupService(session, clock=c.clock, settings=c.settings, bus=c.bus)
                info = await svc.create(kind="manual", note="drill")

            from ops.backup import ENTITY_TABLES

            async def counts() -> dict[str, int]:
                out: dict[str, int] = {}
                async with c.database.session() as session:
                    for table in ENTITY_TABLES:
                        out[table] = int(
                            (await session.execute(
                                sql_text(f'SELECT COUNT(*) FROM "{table}"')
                            )).scalar_one()
                        )
                return out

            before = await counts()
            async with c.database.session() as session:
                for table in reversed(ENTITY_TABLES):
                    await session.execute(
                        sql_text(f'DELETE FROM "{table}"')
                    )
                await session.commit()

            from ops.backup import load_package

            async with c.database.session() as session:
                svc = BackupService(session, clock=c.clock, settings=c.settings, bus=c.bus)
                await svc.import_package(load_package(Path(info["path"])), "overwrite")
            after = await counts()

            diff = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
            if diff:
                print(f"演练失败，条数不一致：{diff}", file=sys.stderr)
                return 1
            print("演练通过：造数据 → 备份 → 清空 → 恢复，各表条数完全一致")
            print(json.dumps(before, ensure_ascii=False, indent=2))
            return 0
        finally:
            await c.shutdown()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ops.cli", description="事务管家运维命令")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("backup", help="立刻备份")
    p.add_argument("--kind", default="manual", choices=["manual", "auto", "pre_migration"])
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("list", help="查看备份台账")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("export", help="导出包")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("import", help="导入包（默认演练）")
    p.add_argument("--path", required=True)
    p.add_argument("--strategy", default="merge", choices=["merge", "overwrite", "rename"])
    p.add_argument("--yes", action="store_true", help="确认落库")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("restore", help="覆盖式恢复")
    p.add_argument("--id", default="")
    p.add_argument("--path", default="")
    p.add_argument("--yes", action="store_true", help="确认覆盖当前库")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("drill", help="在临时库上演练备份恢复闭环")
    p.set_defaults(func=cmd_drill)

    args = ap.parse_args(argv)
    if args.command == "drill":
        return asyncio.run(args.func(None, args))
    return asyncio.run(_run(args.func, args))


if __name__ == "__main__":
    raise SystemExit(main())
