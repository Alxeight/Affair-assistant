"""ToolGateway：统一工具网关（FR-CORE-04）。

    请求 → ①鉴权 → ②校验 → ③幂等 → ④限流 → ⑤执行 → 审计 → 响应
              ↓失败          ↓失败        ↓失败
        PERMISSION_DENIED  VALIDATION_FAILED  RATE_LIMITED

M0 的两条补充约束：
- 工具内的写操作与事件在同一事务边界内：commit 成功后才 flush 事件；
- AI 调用完成（无论成败）额外发 ai.tool_called 事件，供可观测与自检。
"""

from __future__ import annotations

import json
import time
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import event_names, events, ids, tenant_ctx, timeutil, trace
from core.db import Database
from core.logging import get_logger, scrub_text
from core.repository import RepositoryError

from .audit import AuditLog
from .errors import ToolException
from .idempotency import IdempotencyStore
from .ratelimit import SlidingWindowLimiter
from .registry import ToolContext, ToolSpec, get_tool
from .schemas import Actor, Envelope, ErrorCode, Meta


def _preview_params(params: Any, limit: int = 500) -> str | None:
    """AI 调用参数摘要：脱敏 + 截断。

    复用日志层的值级脱敏（Bearer / sk- / api_key= 等），
    保证「给运维台看」和「给日志看」用同一套红线。
    """
    if not params:
        return None
    try:
        text = json.dumps(params, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return None
    text = scrub_text(text)
    return text if len(text) <= limit else text[:limit] + "…"


class ToolGateway:
    def __init__(
        self,
        database: Database,
        bus: events.EventBus,
        *,
        write_rate_limit: int = 60,
        read_rate_limit: int = 300,
        settings: Any = None,
        clock: timeutil.Clock | None = None,
        limiter: SlidingWindowLimiter | None = None,
        idempotency: IdempotencyStore | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self.database = database
        self.session_factory: async_sessionmaker[AsyncSession] = database.session_factory
        self.bus = bus
        self.settings = settings
        self.clock = clock or timeutil.SystemClock()
        self.limiter = limiter or SlidingWindowLimiter(
            write_limit=write_rate_limit, read_limit=read_rate_limit
        )
        self.idempotency = idempotency or IdempotencyStore(self.session_factory, clock=self.clock)
        self.audit = audit or AuditLog(self.session_factory, clock=self.clock)
        self.log = get_logger("gateway.tool")

    # ------------------------------------------------------------------
    async def invoke(
        self,
        tool: str,
        params: dict[str, Any] | None = None,
        actor: Actor | None = None,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        _internal: bool = False,
    ) -> Envelope:
        """_internal=True：进程内模块间聚合取数通道（M4）。

        差异：跳过审计 / 幂等 / 限流 / ai.tool_called 事件——这些副作用属于
        **外层那次真实调用**（已完整记录），内部 join 式取数不应重复计数，
        更重要的是：内部读发生在外层事务持有未提交写锁时，审计自身的
        写库会在 SQLite WAL 单写者下互锁。鉴权与校验仍然全量执行。
        该旗标仅在进程内可设，REST / MCP 入口不透传。
        """
        started = time.perf_counter()
        request_id = request_id or ids.new_prefixed("req")
        actor = actor or Actor()
        params = params or {}
        internal = bool(_internal)

        with trace.bind(trace_id=trace_id, request_id=request_id) as tid:
            spec = get_tool(tool)

            # ② 之前先判存在性：未注册的工具没有 allowed_actors 可查
            if spec is None:
                return await self._reject(
                    request_id=request_id,
                    trace_id=tid,
                    actor=actor,
                    tool=tool,
                    params=params,
                    code=ErrorCode.NOT_FOUND,
                    message=f"未注册的工具：{tool}",
                    started=started,
                    internal=internal,
                )

            # ① 鉴权
            denial = self._authorize(spec, actor, params)
            if denial:
                return await self._reject(
                    request_id=request_id,
                    trace_id=tid,
                    actor=actor,
                    tool=tool,
                    params=params,
                    code=ErrorCode.PERMISSION_DENIED,
                    message=denial,
                    started=started,
                    internal=internal,
                )

            # ② 校验
            try:
                validated = spec.validate(params)
            except ValidationError as exc:
                fields = _field_names(exc)
                return await self._reject(
                    request_id=request_id,
                    trace_id=tid,
                    actor=actor,
                    tool=tool,
                    params=params,
                    code=ErrorCode.VALIDATION_FAILED,
                    message=_first_message(exc),
                    fields=fields,
                    started=started,
                    internal=internal,
                )

            # ③ 幂等（仅写工具；读缓存会返回陈旧数据，失败缓存会挡住重试；内部调用跳过）
            if spec.write and not internal:
                cached = await self.idempotency.get(request_id)
                if cached is not None:
                    envelope = Envelope(
                        ok=True,
                        data=cached.get("data"),
                        request_id=request_id,
                        trace_id=tid,
                        meta=Meta(
                            elapsed_ms=_ms(started),
                            idempotent_hit=True,
                            affected=int(cached.get("affected") or 0),
                        ),
                    )
                    await self._audit(
                        request_id=request_id,
                        actor=actor,
                        tool=tool,
                        params=params,
                        result_code="ok",
                        affected=envelope.meta.affected,
                        elapsed_ms=envelope.meta.elapsed_ms,
                    )
                    self.log.info(
                        "tool.idempotent_hit",
                        tool=tool,
                        actor=f"{actor.type}:{actor.id}",
                        duration_ms=envelope.meta.elapsed_ms,
                    )
                    return envelope

            # ④ 限流（内部聚合取数不占外层调用者的配额——它本来就是同一次用户动作）
            limit = (
                self.limiter.check(f"{actor.type}:{actor.id}", is_write=spec.write)
                if not internal
                else None
            )
            if limit is not None and not limit.allowed:
                message = (
                    f"已超出调用频率限制（{limit.limit} 次/分钟），"
                    f"请 {limit.retry_after_sec} 秒后重试"
                )
                return await self._reject(
                    request_id=request_id,
                    trace_id=tid,
                    actor=actor,
                    tool=tool,
                    params=params,
                    code=ErrorCode.RATE_LIMITED,
                    message=message,
                    started=started,
                    internal=internal,
                )

            # ⑤ 执行
            try:
                data, affected, warnings = await self._execute(spec, validated, actor, request_id, tid)
            except ToolException as exc:
                return await self._reject(
                    request_id=request_id,
                    trace_id=tid,
                    actor=actor,
                    tool=tool,
                    params=params,
                    code=exc.code,
                    message=exc.message,
                    fields=exc.fields,
                    started=started,
                    internal=internal,
                )
            except Exception as exc:  # noqa: BLE001 - 任何未预期异常都要返回结构化错误
                self.log.error("tool.internal_error", tool=tool, error=str(exc), exc_info=True)
                return await self._reject(
                    request_id=request_id,
                    trace_id=tid,
                    actor=actor,
                    tool=tool,
                    params=params,
                    code=ErrorCode.INTERNAL_ERROR,
                    message=str(exc) or "内部错误",
                    started=started,
                    internal=internal,
                )

            elapsed = _ms(started)
            envelope = Envelope(
                ok=True,
                data=data,
                request_id=request_id,
                trace_id=tid,
                meta=Meta(elapsed_ms=elapsed, affected=affected, warnings=warnings),
            )

            if spec.write and not internal:
                await self.idempotency.put(
                    request_id,
                    tool=tool,
                    actor_id=actor.id,
                    result={"data": data, "affected": affected},
                )

            if not internal:
                await self._audit(
                    request_id=request_id,
                    actor=actor,
                    tool=tool,
                    params=params,
                    result_code=ErrorCode.OK,
                    affected=affected,
                    elapsed_ms=elapsed,
                )
            self.log.info(
                "tool.invoked",
                tool=tool,
                actor=f"{actor.type}:{actor.id}",
                result_code=ErrorCode.OK,
                duration_ms=elapsed,
                affected=affected,
                internal=internal,
            )
            if not internal:
                self._emit_ai_call(actor, tool, ErrorCode.OK, elapsed)
            return envelope

    # ------------------------------------------------------------------
    def _authorize(self, spec: ToolSpec, actor: Actor, params: dict[str, Any]) -> str | None:
        if actor.type not in spec.allowed_actors:
            return f"actor 类型 {actor.type} 无权调用 {spec.name}（允许：{', '.join(sorted(spec.allowed_actors))}）"
        # AI 物理删除在鉴权段硬拦截，不依赖 handler 自觉
        if spec.forbid_ai_hard and actor.type == "ai" and bool(params.get("hard")):
            return "AI 不允许物理删除（仅可软删除）"
        return None

    async def _execute(
        self,
        spec: ToolSpec,
        validated: Any,
        actor: Actor,
        request_id: str,
        trace_id: str,
    ) -> tuple[Any, int]:
        async with self.session_factory() as session:
            ctx = ToolContext(
                request_id=request_id,
                actor_type=actor.type,
                actor_id=actor.id,
                trace_id=trace_id,
                session=session,
                bus=self.bus,
                clock=self.clock,
                settings=self.settings,
                # 租户边界取自请求上下文（中间件按访问码解析出来的用户）。
                # MCP / 脚本等没有 HTTP 请求的入口，由调用方显式 bind。
                owner_id=tenant_ctx.current_user_id(),
                user_kind=tenant_ctx.current_user_kind(),
                audit=self.audit,
                gateway=self,
            )
            # 一次 Tool 调用 = 一个 Session；事件先入 buffer，commit 成功后才放行
            with self.bus.buffer() as pending:
                try:
                    try:
                        data = await spec.handler(ctx, validated)
                    except RepositoryError as exc:
                        # 仓储层 NOT_FOUND 翻译为业务错误码，而非 INTERNAL_ERROR
                        raise ToolException(str(exc), code=exc.code) from exc
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
            await self.bus.flush(pending)
            return data, ctx.affected, ctx.warnings

    async def _reject(
        self,
        *,
        request_id: str,
        trace_id: str,
        actor: Actor,
        tool: str,
        params: dict[str, Any],
        code: str,
        message: str,
        started: float,
        fields: list[str] | None = None,
        internal: bool = False,
    ) -> Envelope:
        elapsed = _ms(started)
        if not internal:
            await self._audit(
                request_id=request_id,
                actor=actor,
                tool=tool,
                params=params,
                result_code=code,
                fields=fields,
                elapsed_ms=elapsed,
            )
        self.log.warn(
            "tool.rejected",
            tool=tool,
            actor=f"{actor.type}:{actor.id}",
            result_code=code,
            duration_ms=elapsed,
            reason=message,
            internal=internal,
        )
        if not internal:
            self._emit_ai_call(actor, tool, code, elapsed)
        return Envelope.failure(
            code,
            message,
            request_id=request_id,
            trace_id=trace_id,
            fields=fields,
            elapsed_ms=elapsed,
        )

    async def _audit(self, *, actor: Actor, **kwargs: Any) -> None:
        """写审计。v1.0 在这里统一补 user_id，避免每个调用点各写一遍。

        params_preview 只对 AI 身份记录：管理员需要知道智能体"建了什么"才能判断
        它是否在乱来；人类用户的参数仍然只留 hash，不把审计表变成第二份业务库。
        """
        kwargs.setdefault("user_id", tenant_ctx.current_user_id())
        if actor.type == "ai" and kwargs.get("params_preview") is None:
            kwargs["params_preview"] = _preview_params(kwargs.get("params"))
        await self.audit.record(actor_type=actor.type, actor_id=actor.id, **kwargs)

    def _emit_ai_call(self, actor: Actor, tool: str, result_code: str, elapsed_ms: int) -> None:
        if actor.type != "ai":
            return
        try:
            self.bus.publish(
                event_names.AI_TOOL_CALLED,
                {
                    "tool": tool,
                    "actor_id": actor.id,
                    "result_code": result_code,
                    "elapsed_ms": elapsed_ms,
                },
            )
        except Exception:  # noqa: silent-except —— 事件投递失败不能影响调用结果
            pass


def _ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


def _field_names(exc: ValidationError) -> list[str]:
    names: list[str] = []
    for err in exc.errors():
        loc = err.get("loc") or ()
        name = str(loc[0]) if loc else "params"
        if name not in names:
            names.append(name)
    return names


def _first_message(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "参数校验失败"
    first = errors[0]
    return str(first.get("msg") or "参数校验失败")
