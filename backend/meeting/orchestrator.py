"""AI 发言编排器（FR-AI-04 四模式 / FR-AI-05 工具调用 / FR-AI-08 预算与降级）。

一次 run_turn = 用户一条消息之后的完整 AI 编排轮。
产出异步事件流（SSE 由 router 转换）：
  stage   —— 编排阶段推进（供前端显示"XX 正在思考…"）
  message —— 一条新消息落库（text / tool_call / tool_result / suggestion / system）
  budget  —— 预算状态（ratio ≥ 0.8 前端亮黄条）
  done    —— 本轮结束（含 room 视图）
  error   —— 不可恢复错误

降级链（含「智能体没电了」）：
  PowerlessError（无 KEY / 余额不足 / 鉴权失败）→ 直接本地模拟，不可重试；
  ProviderError（网络/5xx）→ 指数退避重试（0.5s/1s/2s）→ 耗尽后 failure_count+1
  → 连续 3 次失败（ai_degrade_failure_threshold）本会话降级 Mock + 系统消息。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator

from core import event_names, ids, timeutil
from gateway.schemas import Actor

from .context import build_context
from .mock_brain import AffairBrief
from .models import AiModel, Message, Room
from .personas import ROLE_LABELS
from .providers import (
    MockProvider,
    PowerlessError,
    ProviderError,
    build_provider,
)
from .repository import MeetingRepository, dumps
from .suggestions import mock_suggestion, parse_suggestion_json

# 模块级防抖：room_id → (last_user_msg_id, monotonic_ts)。进程内有效。
_DEDUP: dict[str, tuple[str, float]] = {}


@dataclass
class SpeakStep:
    participant_id: str
    role: str
    model_id: str
    position: str = ""


def _briefs(items: list[dict[str, Any]], *, now) -> list[AffairBrief]:
    out = []
    for it in items:
        try:
            hours = (timeutil.to_utc(it["end_at"]) - now).total_seconds() / 3600
        except (KeyError, ValueError, TypeError):
            hours = 0.0
        out.append(
            AffairBrief(
                id=it.get("id", ""),
                title=it.get("title", ""),
                level=it.get("level", "C"),
                status=it.get("status", "active"),
                progress=int(it.get("progress", 0)),
                hours_left=hours,
                category=it.get("category", ""),
                subtasks=it.get("subtasks"),
            )
        )
    return out


class Orchestrator:
    def __init__(
        self,
        session,
        *,
        bus,
        clock,
        settings,
        gateway,
        retry_backoff_base: float = 0.5,
    ) -> None:
        self.session = session
        self.bus = bus
        self.clock = clock
        self.settings = settings
        self.gateway = gateway
        self.repo = MeetingRepository(session)
        self.retry_backoff_base = retry_backoff_base
        # 会话级降级记录（Orchestrator 每请求新建，进程级缓存见 _DEGRADED）
        self.degraded: set[str] = set()

    # ================================================================ 主入口
    async def run_turn(
        self,
        room_id: str,
        *,
        mention: str | None = None,
        require_suggestion: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        room = await self.repo.get_room(room_id)
        if room is None or room.status != "active":
            yield {"event": "error", "data": {"message": "会议室不存在或已关闭"}}
            return

        # ---- 去重与最小间隔（FR-AI-08 §3.8.3）----
        last_user = await self.repo.last_user_message(room_id)
        if last_user is not None:
            key = last_user.id
            prev = _DEDUP.get(room_id)
            now_ts = time.monotonic()
            if prev and prev[0] == key and now_ts - prev[1] < self.settings.ai_dedup_window_sec:
                yield {
                    "event": "error",
                    "data": {"message": "请求过于频繁：同一发言 5 秒内只编排一次"},
                }
                return
            _DEDUP[room_id] = (key, now_ts)

        participants = await self.repo.participants_of(room_id)
        messages = await self.repo.list_messages(room_id)
        role_map = {p.id: p.role for p in participants}
        models = {m.id: m for m in await self.repo.all_models()}

        # 共享一次真实事务查询（首位发言者名义；每个 AI 的上下文都注入该结果）
        affairs, query_events = await self._query_affairs(room, messages, role_map)
        for ev in query_events:
            yield ev

        order = self._speak_order(room, participants, models, mention, affairs, messages)
        if not order:
            yield {"event": "error", "data": {"message": "没有可发言的 AI 参与者（可能都已静音）"}}
            return

        # ---- 轮次推进 ----
        if room.mode in ("round_robin", "debate"):
            limit = room.round_limit or (
                self.settings.debate_max_rounds if room.mode == "debate" else None
            )
            if limit is not None and room.current_round >= limit:
                sysmsg = await self._system_message(room_id, "已达轮次上限，本轮不再发言。可调整模式或上限后继续。")
                yield {"event": "message", "data": sysmsg}
                yield await self._done(room_id)
                return
            room.current_round += 1

        spoke_last: SpeakStep | None = None
        for step in order:
            async for ev in self._speak(room, step, messages, role_map, models, affairs):
                yield ev
            spoke_last = step
            messages = await self.repo.list_messages(room_id)

        # ---- 四段式建议 ----
        if require_suggestion:
            async for ev in self._emit_suggestion(room, spoke_last, affairs, messages, role_map, models):
                yield ev

        yield await self._done(room_id)

    # ================================================================ 发言顺序（四模式）
    def _speak_order(
        self,
        room: Room,
        participants,
        models: dict[str, AiModel],
        mention: str | None,
        affairs: list[AffairBrief],
        messages,
    ) -> list[SpeakStep]:
        ai = [p for p in participants if p.kind == "ai" and not p.is_muted]
        ai = [p for p in ai if models.get(p.ref_id) and models[p.ref_id].enabled]
        by_role = {p.role: p for p in ai}

        def step(p, position: str = "") -> SpeakStep:
            return SpeakStep(p.id, p.role, p.ref_id, position)

        if room.mode == "round_robin":
            return [step(p) for p in ai]

        if room.mode == "debate":
            pro = by_role.get("planner") or (ai[0] if ai else None)
            con = by_role.get("skeptic") or (ai[1] if len(ai) > 1 else None)
            rec = by_role.get("recorder")
            seq = []
            if pro:
                seq.append(step(pro, "辩论 · 正方立论"))
            if con:
                seq.append(step(con, "辩论 · 反方反驳"))
            if rec:
                seq.append(step(rec, "辩论 · 中立小结"))
            return seq

        if room.mode == "solve":
            plan = [
                ("planner", "求解 ① 规划师提案"),
                ("risk_officer", "求解 ② 风险官质询"),
                ("planner", "求解 ③ 规划师修订"),
                ("executor", "求解 ④ 执行者落地清单"),
                ("recorder", "求解 ⑤ 记录员纪要"),
            ]
            seq = []
            for role, position in plan:
                p = by_role.get(role)
                if p:
                    seq.append(step(p, position))
            return seq or [step(p) for p in ai]

        # ---- free：@指定 或 talk policy ----
        if mention:
            target = by_role.get(mention.strip().lstrip("@"))
            if target:
                return [step(target)]
        pick = self._talk_policy(affairs, messages, by_role)
        if pick:
            return [step(pick)]
        return [step(ai[0])] if ai else []

    def _talk_policy(self, affairs, messages, by_role) -> Any:
        """规则挑选：进度低→执行者；A级→风险官；未归纳多→记录员；默认规划师。"""
        if affairs:
            if any(a.progress < 50 for a in affairs) and "executor" in by_role:
                return by_role["executor"]
            if any(a.level == "A" for a in affairs) and "risk_officer" in by_role:
                return by_role["risk_officer"]
        unsummarized = [m for m in messages if m.kind == "text"]
        if len(unsummarized) >= 5 and "recorder" in by_role:
            return by_role["recorder"]
        return by_role.get("planner")

    # ================================================================ 事务查询（FR-AI-05）
    async def _query_affairs(self, room: Room, messages, role_map):
        """经 ToolGateway 调 affair.query（actor=ai），写 tool_call/tool_result 消息。

        顺序纪律：先 invoke 后写消息。网关内部用自己的 session 写审计表，
        若本方法先 flush 消息（持有 SQLite 写锁），审计写入会 busy 超时被吞
        ——表现为"查询成功但 tool_audit_logs 无记录"（开发日志 010 教训）。
        """
        bind_ids = json.loads(room.bind_affair_ids or "[]")
        params: dict[str, Any]
        if bind_ids:
            params = {"ids": bind_ids, "limit": max(len(bind_ids), 20)}
        else:
            topic = next(
                (m.content[:40] for m in reversed(messages) if role_map.get(m.sender_id) == "host"),
                room.title,
            )
            params = {"keyword": topic, "limit": 10}
        params["status"] = ["pending", "active", "archived"]   # 归档对 AI 只读可查

        first_ai = next(
            (m for m in await self.repo.participants_of(room.id) if m.kind == "ai"), None
        )
        if first_ai is None:
            return [], []
        model = await self.repo.get_model(first_ai.ref_id)
        actor = Actor(type="ai", id=model.id if model else "ai")

        # ① 网关调用（此刻本事务尚未持有写锁）
        env = await self.gateway.invoke("affair.query", params, actor)
        items = list(env.data.get("items", [])) if env.ok else []

        # ② 消息落库
        events: list[dict[str, Any]] = []
        tool_call_msg = await self._add_message(
            room.id, first_ai.id, "tool_call",
            dumps({"tool": "affair.query", "params": params}),
            model_id=actor.id,
        )
        events.append({"event": "message", "data": tool_call_msg})
        result_body = {
            "tool": "affair.query",
            "ok": env.ok,
            "count": len(items),
            "preview": [
                {"title": i.get("title"), "level": i.get("level"), "progress": i.get("progress")}
                for i in items[:5]
            ],
        }
        tool_result_msg = await self._add_message(
            room.id, first_ai.id, "tool_result", dumps(result_body), model_id=actor.id,
        )
        events.append({"event": "message", "data": tool_result_msg})
        now = self.clock.now_utc()
        return _briefs(items, now=now), events

    # ================================================================ 单个 AI 发言
    async def _speak(
        self,
        room: Room,
        step: SpeakStep,
        messages,
        role_map,
        models: dict[str, AiModel],
        affairs: list[AffairBrief],
    ) -> AsyncIterator[dict[str, Any]]:
        model = models.get(step.model_id)
        participant = next((p for p in await self.repo.participants_of(room.id) if p.id == step.participant_id), None)
        if model is None or participant is None:
            return

        yield {
            "event": "stage",
            "data": {"role": step.role, "label": ROLE_LABELS.get(step.role, step.role), "position": step.position},
        }

        # ---- 预算检查：打满强制本地模拟（规格：100% → 强制 Mock + 系统提示）----
        over_budget = room.token_used >= self.settings.ai_room_token_budget
        if over_budget:
            sysmsg = await self._system_message(room.id, "本次讨论已达 token 预算上限，后续发言切换为本地模拟模式（不产生云端费用）。")
            yield {"event": "message", "data": sysmsg}

        provider = build_provider(model, self.settings)
        if over_budget or model.id in self.degraded or model.provider_type == "mock":
            provider = MockProvider(model)

        ctx = build_context(
            room=room,
            participant=participant,
            persona=model.persona,
            messages=messages,
            role_map=role_map,
            affairs=affairs,
            mode_position=step.position,
            settings=self.settings,
        )

        # ---- 调用（含降级链）----
        fallback_used = False
        completion = None
        try:
            completion = await self._call_with_retry(provider, ctx)
        except PowerlessError as exc:
            powerless_msg = await self._system_message(
                room.id, f"{str(exc)} 已自动切换本地模拟模式继续讨论。"
            )
            yield {"event": "message", "data": powerless_msg}
            fallback_used = True
            completion = await MockProvider(model).completion(
                ctx.messages, affairs=ctx.affairs, history=ctx.history, topic=ctx.topic
            )
        except ProviderError as exc:
            model.failure_count += 1
            degraded_now = model.failure_count >= self.settings.ai_degrade_failure_threshold
            note = f"模型「{model.name}」响应异常（{exc}）。"
            if degraded_now:
                self.degraded.add(model.id)
                note += f"连续失败 {model.failure_count} 次，本会话已切换本地模拟模式。"
            sysmsg = await self._system_message(room.id, note)
            yield {"event": "message", "data": sysmsg}
            fallback_used = True
            completion = await MockProvider(model).completion(
                ctx.messages, affairs=ctx.affairs, history=ctx.history, topic=ctx.topic
            )

        # ---- 记账 + 落消息 ----
        cost = (
            completion.tokens_in / 1000 * (model.cost_per_1k_in or self.settings.ai_cost_per_1k_in)
            + completion.tokens_out / 1000 * (model.cost_per_1k_out or self.settings.ai_cost_per_1k_out)
        )
        await self._log_usage(model, room.id, completion, cost, fallback_used)
        room.token_used += completion.tokens_in + completion.tokens_out
        room.updated_at = timeutil.to_iso(self.clock.now_utc())

        text = completion.content.strip() or "（无输出）"
        msg = await self._add_message(
            room.id, step.participant_id, "text", text,
            tokens_in=completion.tokens_in, tokens_out=completion.tokens_out,
            model_id=model.id, round_no=room.current_round,
        )
        yield {"event": "message", "data": msg}
        yield {
            "event": "budget",
            "data": self._budget_state(room),
        }

    async def _call_with_retry(self, provider, ctx):
        """指数退避重试（0.5/1/2s）。PowerlessError 不重试直接抛。

        Mock 的认知来源（affairs/history/topic）随 ctx 一并传入——
        漏传会导致"查到了数据却答未查询到"（开发日志 010 的教训）。
        """
        last: ProviderError | None = None
        for attempt in range(3):
            try:
                return await provider.completion(
                    ctx.messages,
                    affairs=ctx.affairs,
                    history=ctx.history,
                    topic=ctx.topic,
                )
            except PowerlessError:
                raise
            except ProviderError as exc:
                last = exc
                if attempt < 2 and self.retry_backoff_base > 0:
                    await asyncio.sleep(self.retry_backoff_base * (2**attempt))
        raise last or ProviderError("未知云端故障")

    # ================================================================ 建议（FR-AI-06）
    async def _emit_suggestion(
        self, room, spoke_last, affairs, messages, role_map, models
    ) -> AsyncIterator[dict[str, Any]]:
        step = spoke_last
        if step is None:
            return
        model = models.get(step.model_id)
        if model is None:
            return

        if model.provider_type == "mock" or model.id in self.degraded:
            payload = mock_suggestion(
                _topic_of(room, messages, role_map), affairs,
                [m.__dict__ for m in messages if m.kind == "text"][-12:],
            )
            if payload is None:
                sysmsg = await self._system_message(room.id, "未查询到相关事务，无法生成结构化建议。")
                yield {"event": "message", "data": sysmsg}
                return
        else:
            provider = build_provider(model, self.settings)
            ctx = build_context(
                room=room,
                participant=next(
                    (p for p in await self.repo.participants_of(room.id) if p.id == step.participant_id), None
                ),
                persona=model.persona, messages=messages, role_map=role_map,
                affairs=affairs, settings=self.settings, require_suggestion=True,
            )
            try:
                comp = await self._call_with_retry(provider, ctx)
            except (PowerlessError, ProviderError):
                comp = None
            payload = parse_suggestion_json(comp.content) if comp else None
            if payload is None and comp is not None:      # 规格输出保障：重输出一次
                retry_ctx = build_context(
                    room=room,
                    participant=next(
                        (p for p in await self.repo.participants_of(room.id) if p.id == step.participant_id), None
                    ),
                    persona=model.persona + "\n请只输出 JSON，不要输出其他文字。",
                    messages=messages, role_map=role_map,
                    affairs=affairs, settings=self.settings, require_suggestion=True,
                )
                try:
                    comp2 = await provider.completion(retry_ctx.messages)
                    payload = parse_suggestion_json(comp2.content)
                except (PowerlessError, ProviderError):
                    payload = None
            if payload is None:
                sysmsg = await self._system_message(
                    room.id, "本次未能生成有效的结构化建议（模型输出无法解析为 JSON），讨论内容已保留为普通消息。"
                )
                yield {"event": "message", "data": sysmsg}
                return

        content = dict(payload)
        msg = await self._add_message(
            room.id, step.participant_id, "suggestion", dumps(content),
            model_id=model.id, round_no=room.current_round,
        )
        from .models import Suggestion

        sug = Suggestion(
            id=ids.new_id(),
            message_id=msg["id"],
            room_id=room.id,
            conclusion=content["conclusion"],
            reasons=dumps(content.get("reasons", [])),
            risks=dumps(content.get("risks", [])),
            actions=dumps(content.get("actions", [])),
            created_at=timeutil.to_iso(self.clock.now_utc()),
        )
        self.session.add(sug)
        await self.session.flush()
        yield {"event": "message", "data": msg}

    # ================================================================ 基础设施
    async def _add_message(
        self, room_id, sender_id, kind, content, *,
        tokens_in: int = 0, tokens_out: int = 0, model_id: str | None = None,
        round_no: int = 0,
    ) -> dict[str, Any]:
        from .schemas import message_view

        msg = Message(
            id=ids.new_id(),
            room_id=room_id,
            sender_id=sender_id,
            kind=kind,
            content=content,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model_id=model_id,
            round_no=round_no,
            created_at=timeutil.to_iso(self.clock.now_utc()),
        )
        self.session.add(msg)
        room = await self.repo.get_room(room_id)
        if room is not None:
            room.updated_at = msg.created_at
        await self.session.flush()
        self.bus.publish(
            event_names.ROOM_MESSAGE,
            {"room_id": room_id, "message_id": msg.id, "sender_kind": "ai"},
        )
        role_map = await self.repo.role_map(room_id)
        return message_view(msg, role_map=role_map)

    async def _system_message(self, room_id: str, text: str) -> dict[str, Any]:
        parts = await self.repo.participants_of(room_id)
        host = next((p for p in parts if p.kind == "user"), None)
        return await self._add_message(
            room_id, host.id if host else "system", "system", text
        )

    async def _log_usage(self, model, room_id, completion, cost: float, fallback: bool) -> None:
        from .models import AiUsageLog

        self.session.add(
            AiUsageLog(
                id=ids.new_id(),
                model_id=model.id,
                room_id=room_id,
                tokens_in=completion.tokens_in,
                tokens_out=completion.tokens_out,
                cost=round(cost, 8),
                elapsed_ms=completion.elapsed_ms,
                success=1,
                fallback_used=1 if fallback else 0,
                created_at=timeutil.to_iso(self.clock.now_utc()),
            )
        )
        await self.session.flush()
        self.bus.publish(
            event_names.AI_USAGE,
            {"model_id": model.id, "tokens_in": completion.tokens_in,
             "tokens_out": completion.tokens_out, "cost": round(cost, 6)},
        )

    def _budget_state(self, room: Room) -> dict[str, Any]:
        budget = self.settings.ai_room_token_budget
        return {
            "token_used": room.token_used,
            "budget": budget,
            "ratio": round(room.token_used / budget, 4) if budget else 0,
            "warning": room.token_used >= budget * 0.8,
        }

    async def _done(self, room_id: str) -> dict[str, Any]:
        from .schemas import room_view

        room = await self.repo.get_room(room_id)
        participants = await self.repo.participants_of(room_id)
        counts = await self.repo.message_counts([room_id])
        models_by_id = {m.id: m for m in await self.repo.all_models()}
        view = room_view(
            room, participants=participants, message_count=counts.get(room_id, 0),
            budget=self.settings.ai_room_token_budget, models=models_by_id,
        )
        return {"event": "done", "data": {"room": view, "budget": self._budget_state(room)}}


def _topic_of(room: Room, messages, role_map) -> str:
    for m in reversed(messages):
        if m.kind == "text" and role_map.get(m.sender_id) == "host":
            return m.content[:80]
    return room.title
