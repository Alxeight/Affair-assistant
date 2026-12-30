#!/usr/bin/env python3
"""重置某个用户的访问码（服务器上没有图形界面时的救命命令）。

用法：
    python3 -m scripts.reset_token 张三          # 重置并打印新访问码
    python3 -m scripts.reset_token --list        # 先看看都有谁
    python3 -m scripts.reset_token 张三 --disable # 顺手停用

为什么要有这条命令：
    访问码服务端只存 sha256，找不回来。用户丢了码只有两条路 —— 管理员重置，
    或者重新注册（会丢掉原有数据）。这条命令就是那条"不丢数据"的路。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RESET = "\033[0m"


def _c(text: str, code: str, enabled: bool) -> str:
    return f"{code}{text}{RESET}" if enabled else text


async def _run(args: argparse.Namespace) -> int:
    from core import tenant
    from core.config import get_settings
    from core.db import Database
    from core.timeutil import SystemClock
    from identity.service import IdentityService

    settings = get_settings()
    settings.ensure_dirs()
    db = Database(settings.database_url, echo=False, wal=settings.sqlite_wal)

    async with db.session() as session:
        svc = IdentityService(session, clock=SystemClock(), settings=settings)

        if args.list:
            users = await svc.list_users()
            if not users:
                print("还没有任何用户。先用 scripts.gen_invite 生成邀请码并注册。")
                return 0
            print(f"{'用户名':<16}{'类型':<8}{'角色':<10}{'状态':<8}最近活跃")
            for u in users:
                flag = "停用" if u.disabled else "正常"
                print(
                    f"{u.username:<16}{u.kind:<8}{u.role:<10}{flag:<8}"
                    f"{u.last_seen_at or '—'}"
                )
            return 0

        name = (args.username or "").strip()
        if not name:
            print("请给出用户名，或加 --list 查看已有用户。")
            return 2

        from sqlalchemy import func, select

        user = (
            await session.execute(
                select(tenant.User).where(func.lower(tenant.User.username) == name.lower())
            )
        ).scalars().first()
        if user is None:
            print(f"没有找到用户：{name}（加 --list 看看都有谁）")
            return 1

        token = await svc.rotate_token(user)
        if args.disable:
            await svc.set_disabled(user.id, True)

        color = not args.no_color
        print()
        print(_c("═" * 62, DIM, color))
        print(_c(f"  {user.username} 的新访问码", BOLD, color))
        print()
        print("    " + _c(token, BOLD + GREEN, color))
        print()
        print(_c("  旧访问码已立即失效。这串只显示这一次。", DIM, color))
        if args.disable:
            print(_c("  该账号已同时停用。", DIM, color))
        print(_c("═" * 62, DIM, color))
        print()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="重置用户访问码")
    parser.add_argument("username", nargs="?", help="要重置的用户名")
    parser.add_argument("--list", action="store_true", help="列出所有用户")
    parser.add_argument("--disable", action="store_true", help="顺便停用该账号")
    parser.add_argument("--no-color", action="store_true")
    return asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
