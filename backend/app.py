"""FastAPI 装配（FR-CORE-01）。

装配顺序即约束顺序：
配置 → 日志 → 数据库 → 事件总线 → 网关 → 路由。
所有业务能力都通过 ToolGateway 暴露，Router 不写业务逻辑、不碰 Session。
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Body, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from core import auth, config, ids, logging as applog, migrations_hint, secrets_boot, tenant_ctx, timeutil, trace
from core.db import Database
from core.events import EventBus
from gateway import registry
from gateway.schemas import Actor, Envelope, InvokeRequest
from gateway.tool_gateway import ToolGateway
from mcp_bridge import mapping as mcp_mapping
from mcp_bridge import protocol as mcp_protocol
from mcp_bridge.backend_client import GatewayBackendClient
from mcp_bridge.server import McpServer

import selfcheck  # noqa: F401  导入即注册自检工具（M0 回归保留）
import affairs    # noqa: F401  导入即注册 affair.* 工具（M1）
import meeting    # noqa: F401  导入即注册 meeting 六表 ORM（M3；不注册工具，规格 §4.3）
import notes      # noqa: F401  导入即注册 note.* 六工具（M4）
import ops        # noqa: F401  导入即注册 ops.* 七工具（M5）
from affairs import fts as affairs_fts
from affairs import reminders as affairs_reminders
from notes import fts as notes_fts
from notes import sync as notes_sync
from ops import backup as ops_backup
from ops import console as ops_console
from ops import dbapi as ops_db
from ops import metrics as ops_metrics
from ops import shortcuts as ops_shortcuts
from ops import space as ops_space
from ops import auth as ops_auth

APP_VERSION = "1.0.0"


class OpsLoginBody(BaseModel):
    password: str = ""


@dataclass
class Container:
    settings: config.Settings
    database: Database
    bus: EventBus
    gateway: ToolGateway
    clock: timeutil.Clock
    fts_indexer: affairs_fts.FtsIndexer
    reminder_scheduler: affairs_reminders.ReminderScheduler
    notes_fts_indexer: notes_fts.NotesFtsIndexer
    notes_snapshot_sync: notes_sync.AffairSnapshotSync
    mcp_server: McpServer

    async def startup(self) -> None:
        if not self.settings.skip_migration_check:
            await migrations_hint.assert_ready(self.database, migrations_hint.EXPECTED_HEAD)
        self._subscribe_fts()
        self._subscribe_notes()
        self._subscribe_ops()
        await self.bus.start()
        self.fts_indexer.start()
        self.notes_fts_indexer.start()
        if self.settings.reminder_autostart:
            self.reminder_scheduler.start()
        await self._maybe_startup_backup()

    async def shutdown(self) -> None:
        await self.reminder_scheduler.stop()
        await self.notes_fts_indexer.stop()
        await self.fts_indexer.stop()
        await self.bus.stop()
        await self.database.dispose()

    def _subscribe_fts(self) -> None:
        """FR-T-08：索引维护订阅四个事务事件；重复 start 时先退订防泄漏。"""
        from core import event_names

        bus = self.bus
        for name, fn in (
            (event_names.AFFAIR_CREATED, self.fts_indexer.on_affair_event),
            (event_names.AFFAIR_UPDATED, self.fts_indexer.on_affair_event),
            (event_names.AFFAIR_ARCHIVED, self.fts_indexer.on_affair_event),
            (event_names.AFFAIR_ARCHIVED_BULK, self.fts_indexer.on_affair_event),
            (event_names.AFFAIR_RESTORED, self.fts_indexer.on_affair_event),
            (event_names.AFFAIR_DELETED, self.fts_indexer.on_affair_deleted),
        ):
            bus.unsubscribe(name, "affairs.fts")
            bus.subscribe(name, fn, name="affairs.fts")

    def _subscribe_notes(self) -> None:
        """M4：笔记 FTS 订阅 note 事件；事务事件驱动关联快照同步。先退订防泄漏。"""
        from core import event_names

        bus = self.bus
        for name, fn in (
            (event_names.NOTE_CREATED, self.notes_fts_indexer.on_note_event),
            (event_names.NOTE_UPDATED, self.notes_fts_indexer.on_note_event),
            (event_names.NOTE_DELETED, self.notes_fts_indexer.on_note_deleted),
        ):
            bus.unsubscribe(name, "notes.fts")
            bus.subscribe(name, fn, name="notes.fts")

        sync = self.notes_snapshot_sync
        for name, fn in (
            (event_names.AFFAIR_ARCHIVED, sync.on_archived),
            (event_names.AFFAIR_ARCHIVED_BULK, sync.on_archived_bulk),
            (event_names.AFFAIR_DELETED, sync.on_deleted),
            (event_names.AFFAIR_RESTORED, sync.on_restored),
            (event_names.AFFAIR_UPDATED, sync.on_updated),
        ):
            bus.unsubscribe(name, "notes.sync")
            bus.subscribe(name, fn, name="notes.sync")

    def _subscribe_ops(self) -> None:
        """M5：任意业务事件都让指标缓存失效。

        FR-T-09 要求「新建一条事务后看板计数 1 秒内更新」。靠调小 TTL 是治标，
        事件驱动失效才是治本 —— 而且缓存只在真正读看板时才重建。
        """
        from core import event_names

        watched = (
            event_names.AFFAIR_CREATED, event_names.AFFAIR_UPDATED,
            event_names.AFFAIR_ARCHIVED, event_names.AFFAIR_ARCHIVED_BULK,
            event_names.AFFAIR_DELETED, event_names.AFFAIR_RESTORED,
            event_names.NOTE_CREATED, event_names.NOTE_UPDATED, event_names.NOTE_DELETED,
            event_names.AI_USAGE, event_names.OPS_IMPORT_DONE,
        )
        for name in watched:
            self.bus.unsubscribe(name, "ops.metrics")
            self.bus.subscribe(name, self._invalidate_metrics, name="ops.metrics")

    async def _invalidate_metrics(self, _event: object) -> None:
        ops_metrics.invalidate_cache()

    async def _maybe_startup_backup(self) -> None:
        """启动时补一份当日自动快照（当日已有则跳过）。

        失败只警告不阻断启动：备份是保险，不是前置条件 ——
        保险打不开的时候，人还是得能进门。
        """
        if not (self.settings.backup_enabled and self.settings.backup_on_startup):
            return
        try:
            async with self.database.session() as session:
                from sqlalchemy import text as sql_text

                row = await session.execute(
                    sql_text("SELECT MAX(created_at) FROM backups WHERE kind = 'auto'")
                )
                last = row.scalar_one_or_none()
                today = self.clock.now_utc().strftime("%Y-%m-%d")
                if last and str(last)[:10] >= today:
                    return
                service = ops_backup.BackupService(
                    session, clock=self.clock, settings=self.settings, bus=self.bus
                )
                info = await service.create(kind="auto")
            applog.get_logger("ops.backup").info(
                "ops.backup.done", backup_id=info["id"], kind="auto", size=info["size_bytes"]
            )
        except Exception as exc:  # noqa: silent-except —— 备份失败不得阻断启动
            applog.get_logger("ops.backup").warning("ops.backup.failed", error=str(exc))


def _db_file(settings: config.Settings) -> Path | None:
    """从 DATABASE_URL 反解出库文件路径；非 SQLite 返回 None。"""
    raw = str(settings.database_url)
    if "///" not in raw:
        return None
    path_str = raw.split("///", 1)[1]
    if path_str.startswith("/") and len(path_str) > 3 and path_str[2] == ":":
        path_str = path_str[1:]          # Windows: /C:/... → C:/...
    return Path(path_str)


def _db_size(settings: config.Settings) -> int:
    """SQLite 文件字节数；非 SQLite 或文件不存在时返回 0。"""
    path = _db_file(settings)
    if path is None:
        return 0
    try:
        return path.stat().st_size if path.exists() else 0
    except OSError:
        return 0


def build_container(
    settings: config.Settings | None = None,
    *,
    clock: timeutil.Clock | None = None,
) -> Container:
    settings = settings or config.get_settings()
    settings.ensure_dirs()

    applog.configure(
        level=settings.log_level,
        log_format=settings.log_format,
        log_dir=settings.log_dir,
        retention_days=settings.log_retention_days,
    )

    database = Database(settings.database_url, echo=settings.echo_sql, wal=settings.sqlite_wal)
    clock = clock or timeutil.SystemClock()
    bus = EventBus(
        database.session_factory,
        persist=settings.event_log_enabled,
        flush_window=settings.event_flush_window_sec,
    )
    gateway = ToolGateway(
        database,
        bus,
        write_rate_limit=settings.tool_write_rate_limit,
        read_rate_limit=settings.tool_read_rate_limit,
        settings=settings,
        clock=clock,
    )
    fts_indexer = affairs_fts.FtsIndexer(database.session_factory, settings=settings)
    reminder_scheduler = affairs_reminders.ReminderScheduler(
        database.session_factory, clock=clock, settings=settings, bus=bus
    )
    notes_fts_indexer = notes_fts.NotesFtsIndexer(database.session_factory, settings=settings)
    notes_snapshot_sync = notes_sync.AffairSnapshotSync(database.session_factory)
    # MCP 桥：进程内适配器直连同一网关（不新开 Session、不新开限流桶）
    mcp_server = McpServer(GatewayBackendClient(gateway), actor_id="ai:mcp-debug")
    return Container(
        settings=settings,
        database=database,
        bus=bus,
        gateway=gateway,
        clock=clock,
        fts_indexer=fts_indexer,
        reminder_scheduler=reminder_scheduler,
        notes_fts_indexer=notes_fts_indexer,
        notes_snapshot_sync=notes_snapshot_sync,
        mcp_server=mcp_server,
    )


def create_app(
    settings: config.Settings | None = None,
    *,
    clock: timeutil.Clock | None = None,
) -> FastAPI:
    container = build_container(settings, clock=clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # v1.0：用户 API-KEY 的加密主密钥。缺了就生成一条写进 .env，
        # 免得部署时还要人工 openssl。只在真正起动时做，测试不落盘。
        secrets_boot.ensure_ai_key_secret(container.settings)
        await container.startup()
        # M3：五张内置人格卡幂等种子（缺哪张补哪张，已存在则零动作）
        # M4：五套内置笔记模板幂等种子（同一模式）
        async with container.database.session() as session:
            from meeting.service import MeetingService
            from notes.templates import ensure_builtin_templates as ensure_note_templates

            seed_svc = MeetingService(
                session, bus=container.bus, clock=container.clock,
                settings=container.settings,
            )
            await seed_svc.ensure_builtin_models()
            await ensure_note_templates(session, container.clock)
            await session.commit()
        applog.get_logger("app").info("app.started", version=APP_VERSION, env=container.settings.env)
        try:
            yield
        finally:
            await container.shutdown()
            applog.get_logger("app").info("app.stopped")

    app = FastAPI(
        title="事务管家 · 内核层 + 事务引擎 + AI 接口层 + AI 会议室 + 笔记知识库",
        version=APP_VERSION,
        description=(
            "M0 内核 + M1 affairs + M2 AI 接口层 + M3 meeting + M4 notes："
            "REST 与 MCP 双通道共用同一 ToolGateway（鉴权 / 校验 / 幂等 / 限流 / 审计）；"
            "会议室 SSE 流式输出；笔记弱引用穿透归档与删除"
        ),
        lifespan=lifespan,
    )
    app.state.container = container

    # ---- trace 中间件：生成或透传 X-Trace-Id ----
    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        incoming = request.headers.get("X-Trace-Id") or ids.new_id()
        started = time.perf_counter()
        # 访问日志必须写在 bind 块**内部**：日志器从上下文取 trace_id，
        # 写到块外会拿到另一个 id，和 tool.invoked 对不上，运维台就无法把
        # 「一次请求」和「它调了哪个工具」拼成同一条记录。
        with trace.bind(trace_id=incoming):
            response = await call_next(request)
            elapsed_ms = int((time.perf_counter() - started) * 1000)

            # 运维台数据源（M6）：一次请求一行，带来源 IP 与设备标识。
            # 跳过健康检查与运维台自身的轮询 —— 否则页面每 3 秒刷一次，
            # 日志会被自己的心跳淹没，真正的手机操作反而被挤掉。
            path = request.url.path
            if (
                path != "/healthz"
                and path != "/favicon.ico"
                and not path.startswith("/ops")
                and not path.startswith("/api/v1/ops/console")
            ):
                principal = getattr(request.state, "principal", None)
                op = getattr(request.state, "op", None) or {}
                applog.get_logger("http.access").info(
                    "http.request",
                    method=request.method,
                    path=path,
                    status=response.status_code,
                    duration_ms=elapsed_ms,
                    client_ip=request.client.host if request.client else "",
                    client_app=request.headers.get("X-Client-App", ""),
                    user_agent=(request.headers.get("User-Agent") or "")[:180],
                    role=getattr(principal, "role", ""),
                    tool=op.get("tool", ""),
                    op_ok=op.get("ok"),
                    op_code=op.get("code", ""),
                )

        response.headers["X-Trace-Id"] = incoming
        response.headers["X-Elapsed-Ms"] = str(elapsed_ms)
        return response

    # ---- 鉴权中间件（M5 / 双 token）。必须在 CORS 之前添加，让 CORS 保持最外层：
    # 预检请求不带 Authorization，若被鉴权层先拦下，浏览器侧会看到 CORS 错误而不是 401。----
    OPEN_PATHS: tuple[str, ...] = (
        "/healthz",
        "/ops",
        "/favicon.ico",
        # 注册凭邀请码、登录自己校验凭证：此时客户端还没有访问码，
        # 若也要求 Bearer，"先有钥匙才能拿钥匙"就成了死锁。
        "/api/v1/auth/ping",
        "/api/v1/auth/register",
        "/api/v1/auth/login",
        # 运维台用自己的密码换会话令牌，与用户访问码是两套东西（见 ops/auth.py）。
        # 这些路径在端点内部校验 X-Ops-Token，所以放在免鉴权名单里。
        "/api/v1/ops/login",
        "/api/v1/ops/console/feed",
        "/api/v1/ops/console/summary",
        "/api/v1/ops/db/overview",
        "/api/v1/ops/db/tables",
        "/api/v1/ops/db/table",
        "/api/v1/ops/db/agents",
        "/api/v1/ops/db/agent-calls",
        "/api/v1/ops/space",
    )

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        path_now = request.url.path
        # 接口文档会把全部工具与参数结构摊开给扫描器看。默认关闭（404），
        # 排查接口时在 .env 里置 DOCS_PUBLIC=true 临时打开。
        if path_now.startswith(("/docs", "/redoc", "/openapi.json")) and not getattr(
            container.settings, "docs_public", False
        ):
            return JSONResponse(status_code=404, content={"ok": False, "error": "not found"})
        if path_now in OPEN_PATHS:
            return await call_next(request)
        try:
            async with container.database.session() as session:
                principal = await auth.resolve(
                    authorization=request.headers.get("Authorization"),
                    client_host=request.client.host if request.client else None,
                    session=session,
                    settings=container.settings,
                )
        except auth.AuthError as exc:
            # 鉴权失败也要记：手机连不上时，「是不是访问码填错了」只能从这里看出来
            applog.get_logger("http.access").warn(
                "http.denied",
                method=request.method,
                path=request.url.path,
                status=exc.status,
                reason=exc.message,
                client_ip=request.client.host if request.client else "",
                client_app=request.headers.get("X-Client-App", ""),
                user_agent=(request.headers.get("User-Agent") or "")[:180],
            )
            return JSONResponse(
                status_code=exc.status,
                content={"ok": False, "error": exc.message, "code": "UNAUTHORIZED"},
            )
        request.state.principal = principal

        # v1.0：把「这次请求属于谁」放进上下文，供仓储层与 ORM 钩子统一取用。
        # 注意 SSE：StreamingResponse 的 body 是在中间件返回之后才被迭代的，那时
        # 这里已经 reset。凡是流式端点必须在生成器内部自己 bind（见 meeting.send）。
        tenant_tokens = tenant_ctx.bind(principal.user_id, principal.user_kind)
        try:
            response = await call_next(request)
        finally:
            tenant_ctx.reset(tenant_tokens)
        response.headers["X-Auth-Role"] = principal.role
        return response

    # CORS 最后添加 = 最外层，先处理预检
    origins = [o.strip() for o in str(container.settings.cors_origins).split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o for o in origins if o != "*"] or ["http://127.0.0.1:8000"],
        # M5 收紧为「仅本机来源」：测试台可能由任意本地端口提供（IDE 预览、http.server），
        # 全部放行本机端口；远程来源一律不允，杜绝任意网页跨站调用。
        allow_origin_regex=r"^(https?://(127\.0\.0\.1|localhost)(:\d+)?|null)$",
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Trace-Id", "X-Elapsed-Ms", "X-Auth-Role"],
    )

    # ---- 路由：只有三件事：解析 HTTP、调网关、包响应 ----
    @app.get("/")
    async def index() -> dict[str, Any]:
        return {
            "name": "事务管家 · AI 接口层 M2",
            "version": APP_VERSION,
            "docs": "/docs",
            "invoke": "POST /api/v1/tools/invoke  （REST 通道）",
            "manifest": "GET /api/v1/tools",
            "mcp_rpc": "POST /api/v1/mcp/rpc  （MCP JSON-RPC 调试通道，与 stdio 同一 dispatcher）",
            "mcp_stdio": "python mcp_server.py  （真 MCP 客户端用这个）",
            "health": "GET /healthz",
        }

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        db_ok = True
        db_error = None
        try:
            async with container.database.session() as session:
                from sqlalchemy import text

                await session.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            db_ok, db_error = False, str(exc)

        state = await migrations_hint.check(container.database, migrations_hint.EXPECTED_HEAD)
        skipped = container.settings.skip_migration_check
        return {
            "ok": db_ok and (state.ok or skipped),
            "version": APP_VERSION,
            "schema_version": state.current,
            "schema_expected": state.expected,
            "schema_status": "skipped" if skipped else state.status,
            "schema_message": "已跳过迁移校验（测试模式）" if skipped else state.message,
            "database_ok": db_ok,
            "database_error": db_error,
            "now_utc": timeutil.to_iso(container.clock.now_utc()),
            "now_display": timeutil.to_display(
                container.clock.now_utc(), container.settings.display_timezone
            ),
            "timezone": container.settings.display_timezone,
            "tools": len(registry.all_tools()),
            "tools_visible": len(registry.manifest(include_debug=False)),
            "tools_debug": len(registry.all_tools(category=registry.CATEGORY_DEBUG)),
            "mcp": {
                "protocol": mcp_protocol.LATEST_PROTOCOL_VERSION,
                "supported": list(mcp_protocol.SUPPORTED_PROTOCOL_VERSIONS),
                "exposed_prefixes": list(container.mcp_server.exposed_prefixes),
                "ai_visible_tools": len(
                    mcp_mapping.list_tools(
                        registry.all_tools(), "ai", container.mcp_server.exposed_prefixes
                    )
                ),
                "rpc": "POST /api/v1/mcp/rpc",
            },
        }

    @app.get("/api/v1/tools")
    async def tools_manifest(
        include_debug: bool = False,
        category: str | None = None,
    ) -> dict[str, Any]:
        """工具清单。

        M3 补丁（B3）：默认只返回业务工具。调试工具（demo.* / system.*）需显式
        `?include_debug=true` 才出现 —— 交付界面与 AI 装配都不该看到它们。
        """
        items = registry.manifest(category=category, include_debug=include_debug)
        return {
            "count": len(items),
            "include_debug": include_debug,
            "category": category,
            "items": [item.model_dump() for item in items],
        }

    @app.get("/api/v1/ops/shortcuts")
    async def ops_shortcuts_endpoint() -> dict[str, Any]:
        """快捷键唯一真源（M5）。前端/测试台不得自建 keymap，一律读这里。"""
        return ops_shortcuts.keymap()

    @app.get("/api/v1/ops/status")
    async def ops_status() -> dict[str, Any]:
        """运维态概览：备份开关、保留份数、最近一次备份、日志目录。"""
        async with container.database.session() as session:
            from sqlalchemy import text as sql_text

            row = await session.execute(
                sql_text("SELECT COUNT(*), MAX(created_at) FROM backups")
            )
            count, latest = row.one()
        return {
            "backup_enabled": container.settings.backup_enabled,
            "backup_retention": container.settings.backup_retention_count,
            "backup_dir": str(container.settings.backup_dir),
            "backup_count": int(count or 0),
            "last_backup_at": latest,
            "log_dir": str(container.settings.log_path),
            "db_bytes": _db_size(container.settings),
        }

    # ---- 运维台（v1.0）：看请求流 / 数据库 / 智能体 ----------------------
    # 页面本身不含数据，只做展示。页面免鉴权，浏览器才能直接打开并输入密码；
    # 所有数据接口统一校验 X-Ops-Token —— 运维台是第二把钥匙，和用户访问码无关。
    def _ops_deny(request: Request) -> JSONResponse | None:
        """X-Ops-Token 校验。页面免鉴权，但每条数据都要过这一关。"""
        token = request.headers.get("X-Ops-Token") or request.query_params.get("ops_token") or ""
        if ops_auth.verify_token(container.settings, token):
            return None
        if not ops_auth.password_set(container.settings):
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "code": "OPS_NOT_CONFIGURED",
                    "error": "运维台密码还没生成。在服务器上执行 "
                             "python3 -m scripts.gen_secrets",
                },
            )
        return JSONResponse(
            status_code=401,
            content={"ok": False, "code": "OPS_AUTH_REQUIRED", "error": "请先用运维密码登录"},
        )

    @app.get("/ops", response_class=HTMLResponse)
    async def ops_console_page() -> Any:
        path = ops_console.page_path()
        if not path.exists():
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": f"运维台页面缺失：{path}"},
            )
        return HTMLResponse(path.read_text(encoding="utf-8"))

    @app.get("/api/v1/ops/console/feed")
    async def ops_console_feed(
        request: Request,
        kind: str = "all",
        q: str = "",
        limit: int = 200,
        only_error: bool = False,
        include_internal: bool = False,
    ) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        items = ops_console.build_feed(
            log_dir=container.settings.log_path,
            kind=kind,
            query=q,
            limit=limit,
            only_error=only_error,
            include_internal=include_internal,
        )
        return {
            "items": items,
            "count": len(items),
            "server_time": timeutil.to_display(
                container.clock.now_utc(), container.settings.display_timezone
            ),
        }

    @app.get("/api/v1/ops/console/summary")
    async def ops_console_summary(request: Request) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        return {
            "summary": ops_console.build_summary(
                log_dir=container.settings.log_path,
                db_bytes=_db_size(container.settings),
            ),
            "tools_total": len(registry.all_tools()),
            "version": APP_VERSION,
        }

    # ---- 运维台登录（v1.0）：独立密码，与用户访问码无关 -----------------
    @app.post("/api/v1/ops/login")
    async def ops_login(body: OpsLoginBody, request: Request) -> Any:
        ip = request.client.host if request.client else ""
        good, token, msg = ops_auth.login(container.settings, body.password, client_ip=ip)
        if not good:
            status = 503 if token == "OPS_NOT_CONFIGURED" else 401
            if token == "TOO_MANY_TRIES":
                status = 429
            applog.get_logger("ops.auth").warn(
                "ops.login.failed", client_ip=ip, code=token
            )
            return JSONResponse(
                status_code=status, content={"ok": False, "code": token, "error": msg}
            )
        applog.get_logger("ops.auth").info("ops.login.ok", client_ip=ip)
        return {
            "ok": True,
            "token": token,
            "ttl_minutes": int(getattr(container.settings, "ops_session_ttl_minutes", 120) or 120),
        }

    # ---- 数据库浏览器（v1.0）：只读，敏感列出口脱敏 ---------------------
    @app.get("/api/v1/ops/db/overview")
    async def ops_db_overview(request: Request) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        async with container.database.session() as session:
            data = await ops_db.db_overview(session, db_bytes=_db_size(container.settings))
        return {"ok": True, **data}

    @app.get("/api/v1/ops/db/tables")
    async def ops_db_tables(request: Request) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        async with container.database.session() as session:
            items = await ops_db.list_tables(session)
        return {"ok": True, "items": items, "total": len(items)}

    @app.get("/api/v1/ops/db/table")
    async def ops_db_table(
        request: Request,
        name: str,
        limit: int = 50,
        offset: int = 0,
        q: str = "",
        order_by: str = "",
        order: str = "desc",
    ) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        async with container.database.session() as session:
            try:
                data = await ops_db.read_table(
                    session, name, limit=limit, offset=offset, keyword=q,
                    order_by=order_by, order=order,
                )
            except ops_db.DbError as exc:
                return JSONResponse(
                    status_code=404, content={"ok": False, "code": exc.code, "error": exc.message}
                )
        return {"ok": True, **data}

    @app.get("/api/v1/ops/db/agents")
    async def ops_db_agents(request: Request, days: int = 30) -> Any:
        """注册码换出来的 agent 账号，各自用了多少、干了什么。"""
        deny = _ops_deny(request)
        if deny:
            return deny
        async with container.database.session() as session:
            data = await ops_db.agents_overview(session, days=days)
        return {"ok": True, **data}

    @app.get("/api/v1/ops/db/agent-calls")
    async def ops_db_agent_calls(request: Request, username: str = "", limit: int = 60) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        async with container.database.session() as session:
            data = await ops_db.recent_agent_calls(session, username=username, limit=limit)
        return {"ok": True, **data}

    # ---- 空间视图（v1.0.1）：只报数，清理动作留给命令行 ---------------
    @app.get("/api/v1/ops/space")
    async def ops_space_report(request: Request) -> Any:
        deny = _ops_deny(request)
        if deny:
            return deny
        settings = container.settings
        db_file = _db_file(settings) or Path(settings.data_dir) / "affairs.db"
        async with container.database.session() as session:
            data = await ops_space.report(
                session,
                db_path=db_file,
                db_bytes=_db_size(settings),
                log_dir=Path(settings.log_path),
                backup_dir=Path(settings.backup_dir),
                purge_days=int(settings.soft_delete_retention_days),
                log_days=int(settings.log_retention_days),
                backup_keep=int(settings.backup_retention_count),
            )
        return {"ok": True, **data}

    @app.post("/api/v1/tools/invoke", response_model=Envelope)
    async def invoke(payload: InvokeRequest, request: Request) -> Envelope:
        container_local = request.app.state.container
        principal = getattr(request.state, "principal", None)
        actor = payload.actor or Actor()
        # v1.0：带访问码时身份一律由码推导，请求体里的 actor 不再作数。
        # 唯一例外是"本地回环身份"（开发机直接 curl / 单元测试）：那里允许
        # 自报 actor 以便调试 AI 视角，但 owner 仍然被钉在 LOCAL_OWNER 上，
        # 且生产环境 allow_local_owner=false，这条路径根本不存在。
        if principal is not None and principal.role != auth.ROLE_LOCAL:
            actor = principal.to_actor()
        if principal is not None:
            auth.check_tool(principal, payload.tool)
        envelope = await container_local.gateway.invoke(
            payload.tool,
            payload.params,
            actor,
            request_id=payload.request_id,
            # 兜底用当前上下文的 trace_id（由 trace_middleware 从请求头或无头生成），
            # 否则网关会自己再造一个，导致 tool.invoked 与 http.request 同一次请求
            # 却是两个 id，运维台拼不出「谁调了什么」。
            trace_id=payload.trace_id or request.headers.get("X-Trace-Id") or trace.get_trace_id(),
        )
        # 交给访问日志：参数校验失败的调用，网关不会写 tool.invoked，
        # 只有把工具名与成败挂到 request.state 上，运维台才不会显示「未知操作·成功」。
        request.state.op = {
            "tool": payload.tool,
            "ok": bool(envelope.ok),
            "code": (envelope.error.code if envelope.error else ""),
        }
        return envelope

    # ---- MCP 通道（FR-IF-01）--------------------------------------------
    # 与 stdio 桥共用同一个 McpServer 分发器，只是传输换成 HTTP POST。
    # 它的存在有三个正当理由：① 浏览器测试台无法拉起子进程，需要一条可测入口；
    # ② 契约测试可以在一进程内对拍 REST 与 MCP；③ 排障时能直接手工发 JSON-RPC。
    # 它**不是**特权路径：走的仍是 gateway.invoke()，同限流桶、同幂等表、同审计。
    @app.post("/api/v1/mcp/rpc")
    async def mcp_rpc(request: Request, payload: dict[str, Any] = Body(...)) -> Any:
        container_local = request.app.state.container
        base_server: McpServer = container_local.mcp_server

        # 调试通道允许按请求指定身份（与 REST 的 body.actor 同权限，不构成新特权），
        # 用**临时实例**承接，避免污染共享 server 的 actor（并发下会串号）。
        # M5：配了 token 且角色是 agent 时，这个口子关闭 —— 否则「AI 不能自称人」形同虚设。
        principal = getattr(request.state, "principal", None)
        override = payload.pop("_actor", None) if isinstance(payload, dict) else None
        if principal is not None and principal.role == auth.ROLE_AGENT:
            override = None
        server = base_server
        if isinstance(override, dict) and override.get("type") in ("user", "ai", "system"):
            server = McpServer(
                base_server.backend,
                actor_type=str(override["type"]),
                actor_id=str(override.get("id") or base_server.actor_id)[:40],
                exposed_prefixes=base_server.exposed_prefixes,
                server_version=base_server.server_version,
            )

        try:
            rpc_request = mcp_protocol.parse_message(payload)
        except mcp_protocol.JsonRpcError as exc:
            incoming_id = payload.get("id") if isinstance(payload, dict) else None
            return exc.to_response(incoming_id)

        response = await server.handle(rpc_request)
        if response is None:
            return Response(status_code=204)
        return response

    @app.get("/api/v1/mcp/tools")
    async def mcp_tools(request: Request, actor: str = "ai") -> dict[str, Any]:
        """MCP `tools/list` 的只读预览（方便人看 AI 到底能看到哪些工具）。"""
        container_local = request.app.state.container
        actor_type = actor if actor in ("user", "ai", "system") else "ai"
        items = mcp_mapping.list_tools(
            registry.all_tools(), actor_type, container_local.mcp_server.exposed_prefixes
        )
        return {"count": len(items), "actor_type": actor_type, "items": items}

    @app.exception_handler(auth.AuthError)
    async def auth_error_handler(_: Request, exc: auth.AuthError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={
                "ok": False,
                "error": exc.message,
                "code": "FORBIDDEN" if exc.status == 403 else "UNAUTHORIZED",
            },
        )

    @app.exception_handler(migrations_hint.MigrationStateError)
    async def migration_error_handler(_: Request, exc: migrations_hint.MigrationStateError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"ok": False, "error": str(exc)})

    # ---- M4：REST 直连路由的业务异常结构化（此前 meeting/notes 直连路由抛
    # ToolException 会变成裸 500；网关通道不受影响——网关自己包 Envelope） ----
    from gateway.errors import ToolException as _ToolException
    from gateway.schemas import ErrorCode as _ErrorCode

    _HTTP_STATUS = {
        _ErrorCode.NOT_FOUND: 404,
        _ErrorCode.PERMISSION_DENIED: 403,
        _ErrorCode.VALIDATION_FAILED: 400,
        _ErrorCode.CONFLICT: 409,
    }

    @app.exception_handler(_ToolException)
    async def tool_exception_handler(_: Request, exc: _ToolException) -> JSONResponse:
        status = _HTTP_STATUS.get(getattr(exc, "code", ""), 500)
        return JSONResponse(
            status_code=status,
            content={"ok": False, "error": exc.message, "code": getattr(exc, "code", "")},
        )

    # ---- M3：AI 会议室路由（REST + SSE；meeting 不注册工具） ----
    from meeting.router import register_meeting_routes

    register_meeting_routes(app, container)

    # ---- M4：笔记知识库路由（模板管理 / 任务清单写回 / 统计） ----
    from notes.router import register_notes_routes

    register_notes_routes(app, container)
    from identity.router import register_identity_routes

    register_identity_routes(app, container)

    return app


def app_factory() -> FastAPI:
    """uvicorn app:app_factory --factory"""
    return create_app()
