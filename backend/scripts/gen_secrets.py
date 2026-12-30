#!/usr/bin/env python3
"""一次性密钥生成（v1.0 部署第一步）。

做两件事：
    1. 生成运维台密码（20 位，人可手抄），把 scrypt 摘要写进 .env，明文只打印这一次
    2. 生成/补齐 AI_KEY_SECRET（用户 API-KEY 的加密主密钥）

用法：
    python3 -m scripts.gen_secrets              # 生成运维密码 + 补 AI 主密钥
    python3 -m scripts.gen_secrets --rotate-ops # 强制重置运维密码（旧的立即失效）
    python3 -m scripts.gen_secrets --only-ai    # 只补 AI_KEY_SECRET
    python3 -m scripts.gen_secrets --dry-run    # 只看会写什么，不动 .env

安全约定：
- 运维密码明文只出现在标准输出。写进 .env 的只有 scrypt 摘要。
- 想再要一次明文 = 重置一次。找不回来，这是有意的。
"""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RESET = "\033[0m"


def _c(text: str, code: str, enabled: bool) -> str:
    return f"{code}{text}{RESET}" if enabled else text


def _read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def _set_env(path: Path, updates: dict[str, str]) -> None:
    """就地改键值；文件不存在则创建。保持原有顺序与注释。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set[str] = set()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in updates:
            lines[i] = f"{key}={updates[key]}"
            seen.add(key)
    for key, value in updates.items():
        if key not in seen:
            lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="一次性生成运维台密码与 AI 加密主密钥")
    parser.add_argument("--rotate-ops", action="store_true", help="强制重置运维台密码")
    parser.add_argument("--only-ai", action="store_true", help="只补 AI_KEY_SECRET")
    parser.add_argument("--dry-run", action="store_true", help="只显示，不写文件")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument(
        "--emit-ops-password",
        action="store_true",
        help="给部署脚本用：写哈希进 .env，stdout 只输出一行明文密码",
    )
    args = parser.parse_args()
    color = not args.no_color

    from core import tenant

    env = _read_env(ENV_PATH)
    updates: dict[str, str] = {}
    ops_plain = ""
    ops_state = "keep"

    if not args.only_ai:
        if env.get("OPS_PASSWORD_HASH") and not args.rotate_ops:
            ops_state = "exists"
        else:
            ops_plain = tenant.new_ops_password()
            updates["OPS_PASSWORD_HASH"] = tenant.hash_password(ops_plain)
            ops_state = "rotated" if args.rotate_ops else "new"

    ai_state = "exists"
    if not env.get("AI_KEY_SECRET"):
        updates["AI_KEY_SECRET"] = secrets.token_urlsafe(32)
        ai_state = "new"

    if not updates:
        if args.emit_ops_password:
            print("__EXISTS__")
            return 0
        print(_c("无需改动：运维密码与 AI 主密钥都已存在。", DIM, color))
        print(_c("要重置运维密码请加 --rotate-ops", DIM, color))
        return 0

    if args.dry_run:
        print(_c("[dry-run] 将写入以下键：", YELLOW, color))
        for k, v in updates.items():
            shown = v if k == "AI_KEY_SECRET" else v[:24] + "…"
            print(f"  {k}={shown}")
        return 0

    _set_env(ENV_PATH, updates)

    if args.emit_ops_password:
        # 部署脚本模式：stdout 只留一行结果，排版留给 shell 去拼
        print(ops_plain or "__EXISTS__")
        return 0

    print()
    print(_c("═" * 62, DIM, color))
    if ops_plain:
        label = "运维台密码已重置" if ops_state == "rotated" else "运维台密码（部署第一步）"
        print(_c(f"  {label}", BOLD, color))
        print()
        print("    " + _c(ops_plain, BOLD + GREEN, color))
        print()
        print(_c("  只显示这一次。抄到安全的地方，丢了只能再跑一次 --rotate-ops。", YELLOW, color))
        print(_c(f"  访问：http://<服务器地址>:8000/ops", DIM, color))
    elif ops_state == "exists":
        print(_c("  运维台密码：已存在，保持不变（重置加 --rotate-ops）", DIM, color))

    if ai_state == "new":
        print()
        print(_c("  AI_KEY_SECRET 已生成并写入 .env", CYAN, color))
        print(_c("  这是用户 API-KEY 的加密主密钥：改它 = 所有人的 Key 失效；", DIM, color))
        print(_c("  备份数据库时必须连 .env 一起备份，否则 Key 全部解不开。", DIM, color))
    print(_c("═" * 62, DIM, color))
    print()
    print(_c(f"写入文件：{ENV_PATH}", DIM, color))
    print(_c("重启服务生效：systemctl restart affair-backend   （或 ./deploy.sh restart）", DIM, color))
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
