"""迁移版本自检（FR-CORE-06 §3.6.2）。

三条规则：
- 版本一致 → 正常启动
- 数据库落后 → 拒绝启动，提示执行 alembic upgrade head
- 数据库超前 → 拒绝启动，提示可能发生了版本回退

禁止静默自动迁移：本地单用户场景下，用户的 .db 文件就是全部资产，
自动迁移失败的风险远大于让用户手动敲一条命令的成本。

关于"双真源"：Alembic 自带的 alembic_version 是唯一权威；
schema_migrations 只是给人看的投影，由迁移钩子写入，应用启动不读它。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from .logging import get_logger

# 与 migrations/versions 下最新 revision 保持一致
EXPECTED_HEAD = "20261120_01"  # v1.0 多租户：users / invite_codes + 全表 owner_id

Status = Literal["ok", "uninitialized", "behind", "ahead"]


class MigrationStateError(RuntimeError):
    """启动自检失败。"""


@dataclass(slots=True)
class MigrationState:
    current: str | None
    expected: str
    status: Status
    message: str

    @property
    def ok(self) -> bool:
        return self.status == "ok"


async def read_current_version(database) -> str | None:
    """读 alembic_version；表不存在说明数据库还没初始化。"""
    async with database.session() as session:
        try:
            result = await session.execute(text("SELECT version_num FROM alembic_version"))
            row = result.first()
            return row[0] if row else None
        except OperationalError:
            return None


async def check(database, expected: str = EXPECTED_HEAD) -> MigrationState:
    current = await read_current_version(database)

    if current is None:
        return MigrationState(
            current=None,
            expected=expected,
            status="uninitialized",
            message="数据库未初始化，请执行：alembic upgrade head",
        )

    if current == expected:
        return MigrationState(current=current, expected=expected, status="ok", message="schema 版本一致")

    # 迁移文件名以 {YYYYMMDD}_{序号} 开头，字典序即版本序
    if current < expected:
        return MigrationState(
            current=current,
            expected=expected,
            status="behind",
            message=f"数据库版本 {current}，期望 {expected}，请执行 alembic upgrade head",
        )

    return MigrationState(
        current=current,
        expected=expected,
        status="ahead",
        message=f"数据库版本 {current} 超前于代码期望的 {expected}，可能存在版本回退，请人工确认",
    )


async def assert_ready(database, expected: str = EXPECTED_HEAD) -> MigrationState:
    state = await check(database, expected)
    if not state.ok:
        get_logger("core.migrations").error(
            "migration.state_invalid", status=state.status, current=state.current, expected=state.expected
        )
        raise MigrationStateError(state.message)
    get_logger("core.migrations").info("migration.state_ok", version=state.current)
    return state
