"""启动期密钥引导：让「部署完就能用」不需要手工 openssl。

目前只管一件事：`AI_KEY_SECRET`（用户级 API Key 的加密主密钥）。
- 已经在 .env 里 → 什么都不做
- 没有 → 用 `secrets.token_urlsafe(32)` 生成，追加写进 .env，进程内热生效

为什么必须落 .env 而不是每次启动随机：
    换了主密钥，之前加密存库的用户 Key 就全解不开了（表现为"Key 已失效"）。
    主密钥要和数据库一起备份、一起搬走。
"""

from __future__ import annotations

import secrets
from pathlib import Path

from .config import BASE_DIR

ENV_PATH = BASE_DIR / ".env"
KEY_NAME = "AI_KEY_SECRET"


def _append_env(path: Path, name: str, value: str, comment: str = "") -> None:
    lines: list[str] = []
    if path.exists():
        lines.append("\n")
    if comment:
        lines.append(f"# {comment}\n")
    lines.append(f"{name}={value}\n")
    with path.open("a", encoding="utf-8") as fh:
        fh.writelines(lines)


def ensure_ai_key_secret(settings, *, env_path: Path | None = None) -> str:
    """返回当前可用的主密钥；缺失则生成并落盘。"""
    current = (getattr(settings, "ai_key_secret", "") or "").strip()
    if current:
        return current
    value = secrets.token_urlsafe(32)
    path = env_path or ENV_PATH
    try:
        _append_env(
            path,
            KEY_NAME,
            value,
            comment="v1.0 自动生成：用户 API-KEY 的加密主密钥。改动会让已存的 Key 全部失效",
        )
    except OSError:
        # 只读文件系统（容器里挂了一份只读 .env）：本次进程内用临时密钥，
        # 用户 Key 会在重启后解不开 —— 但至少不会因为这一条起不来服务。
        pass
    settings.ai_key_secret = value
    return value
