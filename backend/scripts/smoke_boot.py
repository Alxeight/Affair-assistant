"""启动自检（验收用，不进业务链路）。

在**临时数据库**上跑一遍真实启动序列 + 三个工具调用，验证：
    配置装配 → 建表 → EventBus → ToolGateway → 五段流水线 → 审计落库

为什么不用生产库：自检要能随时跑、跑完不留痕。它回答的是「这套代码还能不能起来」，
不是「你的数据好不好」。

用法：
    python scripts/smoke_boot.py
退出码：0 通过 / 1 失败
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


async def _run() -> tuple[bool, str]:
    from sqlalchemy import text

    from app import create_app
    from core.config import Settings
    from core.db import Base
    from gateway.schemas import Actor

    with tempfile.TemporaryDirectory(prefix="gate-smoke-") as tmp:
        settings = Settings(
            database_url=f"sqlite+aiosqlite:///{(Path(tmp) / 'smoke.db').as_posix()}",
            log_dir=str(Path(tmp) / "logs"),
            log_level="WARN",
            log_format="console",
            skip_migration_check=True,
            reminder_autostart=False,
            event_flush_window_sec=0.05,
        )
        app = create_app(settings)
        container = app.state.container
        try:
            async with container.database.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS affairs_fts USING fts5("
                    "affair_id UNINDEXED, title, remark, tags_text, tokenize='unicode61')"
                ))
                await conn.execute(text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
                    "note_id UNINDEXED, title, content, tags_text, tokenize='unicode61')"
                ))
            await container.startup()

            user = Actor(type="user", id="smoke")
            steps: list[str] = []

            echo = await container.gateway.invoke("system.echo", {"message": "pong"}, user)
            if not echo.ok:
                return False, f"system.echo 失败：{echo.error}"
            steps.append("system.echo")

            created = await container.gateway.invoke(
                "demo.create", {"title": "启动自检"}, user
            )
            if not created.ok:
                return False, f"demo.create 失败：{created.error}"
            steps.append("demo.create")

            queried = await container.gateway.invoke("demo.query", {"limit": 5}, user)
            if not queried.ok or not queried.data.get("items"):
                return False, "demo.query 未返回刚创建的数据"
            steps.append("demo.query")

            # 审计必须落库（否则「出问题能查」不成立）
            async with container.database.session() as session:
                n = (await session.execute(text("SELECT COUNT(*) FROM tool_audit_logs"))).scalar_one()
            if int(n) < 3:
                return False, f"审计条数异常：{n}"
            steps.append(f"audit={n}")

            return True, " → ".join(steps)
        finally:
            await container.shutdown()


def main() -> int:
    ok, detail = asyncio.run(_run())
    print(("自检通过：" if ok else "自检失败：") + detail)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
