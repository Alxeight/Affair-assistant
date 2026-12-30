#!/usr/bin/env python3
"""邀请码命令行（v1.0）。

在没有图形界面的服务器上，这是唯一的注册入口来源。

用法：
    python3 -m scripts.gen_invite                    # 生成 5 条用户码（默认）
    python3 -m scripts.gen_invite --count 3          # 生成 3 条
    python3 -m scripts.gen_invite --kind ai          # 生成 AI（智能体）注册码
    python3 -m scripts.gen_invite --kind ai -n 2     # 2 条智能体码
    python3 -m scripts.gen_invite --note "给老王"     # 备注，便于分辨给谁
    python3 -m scripts.gen_invite --ttl 30           # 有效期 30 天（默认 7）
    python3 -m scripts.gen_invite --list             # 查看未使用的码
    python3 -m scripts.gen_invite --list --all       # 含已使用的码

约定：
- 一次性：注册成功即作废，无法回收。
- 打印就是唯一一次完整展示。丢了自己重新生成一条，旧的仍在有效期内可用。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
RESET = "\033[0m"


def _color(text: str, code: str, enabled: bool) -> str:
    return f"{code}{text}{RESET}" if enabled else text


async def _run(args: argparse.Namespace) -> int:
    from core import tenant
    from core.config import get_settings
    from core.db import Database
    from core.timeutil import SystemClock
    from identity.service import IdentityError, IdentityService

    settings = get_settings()
    db = Database(settings.database_url, wal=settings.sqlite_wal)
    colors = sys.stdout.isatty()

    try:
        async with db.session() as session:
            svc = IdentityService(session, clock=SystemClock(), settings=settings)

            if args.list:
                rows = await svc.list_invites(only_unused=not args.all, limit=args.count or 50)
                if not rows:
                    print("（没有可显示的邀请码）")
                    return 0
                print(_color(f"{'邀请码':<24}{'类型':<8}{'有效期至':<26}备注", BOLD, colors))
                for r in rows:
                    used = f"  已用于 {r.used_by}" if r.used_by else ""
                    print(
                        f"{tenant.format_invite_code(r.code):<24}"
                        f"{r.kind:<8}{r.expires_at:<26}{r.note}{used}"
                    )
                return 0

            try:
                rows = await svc.create_invites(
                    kind=args.kind, count=args.count, note=args.note, ttl_days=args.ttl
                )
            except IdentityError as exc:
                print(f"[X] {exc.message}", file=sys.stderr)
                return 2

            kind_label = "用户注册码" if args.kind == "user" else "AI / 智能体注册码"
            print()
            print(_color(f"===== {kind_label}（共 {len(rows)} 条，只显示这一次）=====", BOLD, colors))
            print()
            for r in rows:
                print(
                    "  "
                    + _color(tenant.format_invite_code(r.code), GREEN, colors)
                    + _color(f"   有效期至 {r.expires_at[:10]}", DIM, colors)
                )
            print()
            print(_color("怎么用：", BOLD, colors))
            if args.kind == "user":
                print("  App 首次打开 → 填服务器地址 + 邀请码 + 想用的用户名 → 点注册")
                print("  注册成功后 App 会显示访问码，那串要保存好（服务器只存哈希，找不回）")
            else:
                print("  给智能体 / 脚本用：POST /api/v1/auth/register")
                print('  body: {"username":"agent-xxx","invite_code":"上面任一条"}')
                print("  返回的 access_token 就是该智能体的长期访问码")
            print()
            print(
                _color(
                    "注意：一条只能用一次；未使用的码 7 天后自动失效。"
                    f"现在池子里还有多少未用：{len(await svc.list_invites(only_unused=True, limit=200))} 条",
                    DIM,
                    colors,
                )
            )
            print()
            return 0
    finally:
        await db.dispose()


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 / 查看邀请码")
    ap.add_argument("--kind", choices=["user", "ai"], default="user", help="注册码类型")
    ap.add_argument("-n", "--count", type=int, default=5, help="生成数量（默认 5）")
    ap.add_argument("--note", default="", help="备注，例如给谁用")
    ap.add_argument("--ttl", type=int, default=7, help="有效天数（默认 7）")
    ap.add_argument("--list", action="store_true", help="只列出邀请码，不生成")
    ap.add_argument("--all", action="store_true", help="配合 --list：含已使用的")
    args = ap.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
