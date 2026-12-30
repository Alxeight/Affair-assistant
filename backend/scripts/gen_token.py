"""生成双 token 并写入 .env（M5 / D4）。

用法：
    python scripts/gen_token.py            # 生成并打印，不落盘
    python scripts/gen_token.py --write    # 写入 .env（已存在则提示覆盖）

为什么要两个 token：
    API_TOKEN   人类钥匙：全权，含硬删除、备份恢复、system.*
    AGENT_TOKEN AI 钥匙：只能读写事务/笔记；拿它冒充人无效，因为 actor 由 token 推导
"""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

KEYS = ("API_TOKEN", "AGENT_TOKEN")


def _generate() -> dict[str, str]:
    return {k: secrets.token_hex(32) for k in KEYS}


def _upsert(text: str, values: dict[str, str]) -> str:
    lines = text.splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in values:
            out.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in values.items():
        if key not in seen:
            out.append(f"{key}={value}")
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 M5 双 token")
    ap.add_argument("--write", action="store_true", help="写入 backend/.env")
    ap.add_argument("--force", action="store_true", help="已存在 token 时也覆盖")
    args = ap.parse_args(argv)

    values = _generate()

    print("生成结果（请妥善保存，不要提交到任何仓库）：")
    for k, v in values.items():
        print(f"  {k}={v}")

    if not args.write:
        print("\n未写入。加 --write 可写入 .env。")
        return 0

    existing = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""
    if not args.force and any(
        line.split("=", 1)[0].strip() == k and line.split("=", 1)[1].strip()
        for line in existing.splitlines() if "=" in line
        for k in KEYS
    ):
        print("\n.env 里已有非空 token，未覆盖（需要覆盖请加 --force）。", file=sys.stderr)
        return 1

    ENV_FILE.write_text(_upsert(existing, values), encoding="utf-8")
    print(f"\n已写入 {ENV_FILE}")
    print("重启服务后生效。人类客户端用 API_TOKEN，MCP 桥用 AGENT_TOKEN。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
