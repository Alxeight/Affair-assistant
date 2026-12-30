"""测试夹具：每个用例一个临时 SQLite 文件 + 独立 Container。"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app import Container, create_app
from core.config import Settings
from core.db import Base
from core import auth, timeutil
from gateway.schemas import Actor

FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS affairs_fts USING fts5("
    "affair_id UNINDEXED, title, remark, tags_text, "
    "tokenize='unicode61')"
)
NOTES_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
    "note_id UNINDEXED, title, content, tags_text, "
    "tokenize='unicode61')"
)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}",
        data_dir_override=str(tmp_path / "data"),   # 备份写到临时目录，别污染交付包
        log_dir=str(tmp_path / "logs"),
        log_format="json",
        log_level="WARN",
        skip_migration_check=True,
        event_flush_window_sec=0.05,
        tool_write_rate_limit=60,
        tool_read_rate_limit=300,
        # M3 补丁（C1）：不在测试里启动 60 秒一轮的提醒扫描。
        # 用例要验提醒就显式 await scan_once()——后台任务与断言抢同一张表，
        # 是全量跑偶发失败（test_scan_fires_once_and_merges）的来源。
        reminder_autostart=False,
        # M5：启动即备份会让每个用例多写一个 JSON 文件；备份逻辑由 test_ops_backup
        # 显式构造 Settings(backup_on_startup=True) 单独验证。
        backup_on_startup=False,
        # M3 补丁（云端排障）：显式清空云端三项。pydantic-settings 会读
        # 运行目录的 .env——交付包里用户经管理台填过 KEY 后，任何依赖
        # 「默认空配置」的用例（没电检测等）都会被污染而失败。
        ai_base_url="",
        ai_api_key="",
        ai_model_name="",
        # M6：交付包 .env 里配了 API_TOKEN（手机端要连），pydantic-settings 会读到它。
        # 不显式清空的话，所有走 REST 的用例都会 401 —— 这与代码无关，是环境泄漏。
        # 鉴权行为由 tests/test_auth.py 自己构造带 token 的 Settings 单独验证。
        api_token="",
        agent_token="",
        # v1.0：用户 API-KEY 的加密主密钥。测试显式给一个固定值，
        # 免得 startup 引导逻辑往交付包的 .env 里写东西。
        ai_key_secret="pytest-ai-key-master-secret-0123456789",
    )


@pytest_asyncio.fixture
async def container(settings: Settings) -> Container:
    settings.ensure_dirs()
    app = create_app(settings)
    c: Container = app.state.container

    async with c.database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(FTS_DDL))
        await conn.execute(text(NOTES_FTS_DDL))
    await c.startup()  # 与生产 lifespan 一致：迁移自检(跳过) + FTS 订阅 + 总线启动

    try:
        yield c
    finally:
        await c.shutdown()


@pytest_asyncio.fixture
async def fake_container(settings: Settings) -> Container:
    """假时钟容器：验证时间边界（双保险归档 / 提醒触发）必需。"""
    clock = timeutil.FakeClock("2026-11-05T12:00:00+08:00")
    settings.ensure_dirs()
    app = create_app(settings, clock=clock)
    c: Container = app.state.container

    async with c.database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(FTS_DDL))
        await conn.execute(text(NOTES_FTS_DDL))
    await c.startup()

    try:
        yield c
    finally:
        await c.shutdown()


@pytest_asyncio.fixture
async def client(container: Container) -> AsyncClient:
    app = create_app(container.settings)
    app.state.container = container
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def user(actor_id: str = "user") -> Actor:
    return Actor(type="user", id=actor_id)


def ai(model_id: str = "model_planner") -> Actor:
    return Actor(type="ai", id=model_id)


# v1.0 多租户：测试固定跑在这一个"测试用户"下。
# 为什么不放 autouse fixture：pytest-asyncio 的 fixture 与测试函数各自是独立 Task，
# 而 contextvar 是 task-local 的 —— fixture 里 set 的值在测试里读不到。
# 所以绑定必须发生在**真正调用网关的那个协程内**，也就是这里。
# 与 auth.LOCAL_OWNER_ID 保持一致：REST 测试走 ASGI 回环（client_host=testclient），
# 中间件解析出的是"本地身份"，如果两处 owner 不同，工具写入的数据在 REST 查询里
# 就会查不到 —— 那种失败会伪装成业务 bug，排查成本很高。
TEST_OWNER_ID = auth.LOCAL_OWNER_ID


def pytest_configure(config):  # noqa: ARG001
    """测试全局归属。

    单元测试里大量代码直接构造 Service（不经过 HTTP 中间件），拿不到请求
    上下文。这里设一个"默认租户"兜底，使隔离逻辑在测试中同样生效，
    而不是被绕过 —— 如果测试里不隔离，隔离代码就等于没被测过。
    """
    from core import tenant_ctx

    tenant_ctx.set_fallback_owner(TEST_OWNER_ID)


def bind_tenant(owner_id: str = TEST_OWNER_ID, kind: str = "human"):
    from core import tenant_ctx

    return tenant_ctx.bind(owner_id, kind)


async def invoke(container: Container, tool: str, params: dict, actor: Actor | None = None, *, request_id: str | None = None, owner_id: str = TEST_OWNER_ID):
    """直接走网关（五段流水线一样生效），比 HTTP 更适合单测。"""
    from core import tenant_ctx

    tokens = tenant_ctx.bind(owner_id, "human")
    try:
        return await container.gateway.invoke(tool, params, actor or user(), request_id=request_id)
    finally:
        tenant_ctx.reset(tokens)


def ok(env) -> dict:
    assert env.ok, f"期望成功：{env.error}"
    return env.data


def failed(env) -> str:
    assert not env.ok, f"期望失败，但成功了：{env.data}"
    return env.error.code if env.error else ""
