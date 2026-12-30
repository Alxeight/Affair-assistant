"""四段式建议：生成（Mock 规则）/ 解析（云端 JSON）/ 一键落地（FR-AI-06）。

落地纪律：
- 逐条经 ToolGateway 执行（actor=ai → source='ai' 自动标记）；
- 部分失败不回滚已成功项，逐项回报状态；
- 已落地动作不可重复执行（applied_at 判重）；
- create_note 自 M4 起正式落地到笔记库（原 M3 占位的「已知未就绪」已移除），
  自动回填 source_room_id 与会议室绑定事务。
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from core import timeutil
from gateway.errors import NotFound, ToolException, ValidationFailed
from gateway.schemas import Actor, ErrorCode

from .mock_brain import AffairBrief
from .repository import MeetingRepository, dumps


# ================================================================ 生成
def mock_suggestion(
    topic: str, affairs: list[AffairBrief], history: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Mock 规则生成四段式。无事务时不生成（与「不编造」铁律一致）。"""
    if not affairs:
        return None
    live = [a for a in affairs if a.status in ("pending", "active")] or affairs
    live.sort(key=lambda a: a.urgency, reverse=True)
    top, second = live[0], (live[1] if len(live) > 1 else live[0])

    actions = [
        {
            "type": "create_affair",
            "payload": {
                "title": f"推进「{top.title}」：完成当前最关键的未竟步骤",
                "level": top.level,
                "category": top.category or "工作",
                "end_at_offset_hours": 24,
                "tags": ["AI建议"],
            },
        },
        {
            "type": "create_affair",
            "payload": {
                "title": f"复核「{second.title}」的依赖与验收口径",
                "level": "B",
                "category": second.category or "工作",
                "end_at_offset_hours": 72,
                "tags": ["AI建议"],
            },
        },
        {
            "type": "create_note",
            "payload": {
                "title": f"「{topic}」会议结论与行动项",
                "category": "工作",
                "content": f"## 结论\n\n围绕「{topic}」的讨论要点与待办跟踪。",
                "template": "meeting",
            },
        },
    ]
    return {
        "conclusion": f"先集中推进「{top.title}」（{top.level}级 · 剩余 {top.hours_left:.0f}h），再复核次要事项的依赖",
        "reasons": [
            f"「{top.title}」紧急度最高（{top.level}级且仅剩 {top.hours_left:.0f} 小时）",
            f"其进度目前 {top.progress}%，是本议题最主要的未决变量",
        ],
        "risks": [
            f"若「{top.title}」在剩余时间内投入不足，将直接逾期并连锁影响后续排期",
        ],
        "actions": actions,
    }


_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def parse_suggestion_json(text: str) -> dict[str, Any] | None:
    """云端输出后处理：优先整体 JSON，其次代码块；conclusion 缺失视为无效。"""
    candidates: list[str] = []
    text = text.strip()
    if text.startswith("{"):
        candidates.append(text)
    candidates.extend(m.group(1) for m in _JSON_BLOCK.finditer(text))
    m = re.search(r"\{[^{}]*\"conclusion\".*\}", text, re.DOTALL)
    if m:
        candidates.append(m.group(0))

    for raw in candidates:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict) or not str(data.get("conclusion", "")).strip():
            continue
        return {
            "conclusion": str(data["conclusion"]).strip(),
            "reasons": [str(x) for x in data.get("reasons") or []],
            "risks": [str(x) for x in data.get("risks") or []],
            "actions": _normalize_actions(data.get("actions")),
        }
    return None


def _normalize_actions(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict) or "type" not in item:
            continue
        out.append(
            {
                "type": str(item["type"]),
                "payload": item.get("payload") or {},
                "applied_at": None,
                "applied_target_id": None,
            }
        )
    return out


# ================================================================ 落地
async def apply_suggestion(
    suggestion_id: str,
    indexes: list[int],
    *,
    gateway,
    session,
    clock,
) -> dict[str, Any]:
    """勾选的动作逐条落地。返回 {results, applied_any}。不回滚已成功项。"""
    repo = MeetingRepository(session)
    sug = await repo.get_suggestion(suggestion_id)
    if sug is None:
        raise NotFound("建议不存在", fields=["suggestion_id"])

    room = await repo.get_room(sug.room_id)
    bind_affair_ids = json.loads(room.bind_affair_ids or "[]") if room else []

    actions = json.loads(sug.actions or "[]")
    results: list[dict[str, Any]] = []
    applied_any = False
    now = timeutil.to_iso(clock.now_utc())

    for idx in indexes:
        if idx < 0 or idx >= len(actions):
            results.append({"index": idx, "ok": False, "error": "下标越界"})
            continue
        action = actions[idx]
        if action.get("applied_at"):
            results.append(
                {"index": idx, "ok": False, "error": "该动作已落地，不可重复执行"}
            )
            continue

        try:
            target_id = await _run_action(
                action, gateway=gateway, clock=clock,
                room_id=sug.room_id, bind_affair_ids=bind_affair_ids,
            )
            action["applied_at"] = now
            action["applied_target_id"] = target_id
            applied_any = True
            results.append({"index": idx, "ok": True, "target_id": target_id})
        except _NotReady as exc:
            results.append({"index": idx, "ok": False, "error": str(exc)})
        except ToolException as exc:
            results.append({"index": idx, "ok": False, "error": exc.message})
        except Exception as exc:  # noqa: BLE001 —— 单项失败不阻断其余动作
            results.append({"index": idx, "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    if applied_any:
        sug.actions = dumps(actions)
        if not sug.applied_at:
            sug.applied_at = now
        await session.flush()
    return {"results": results, "applied_any": applied_any}


async def _run_action(
    action: dict[str, Any],
    *,
    gateway,
    clock,
    room_id: str | None = None,
    bind_affair_ids: list[str] | None = None,
) -> str:
    a_type = action.get("type")
    payload = dict(action.get("payload") or {})
    actor = Actor(type="ai", id="meeting_suggestion")

    if a_type == "create_affair":
        offset = payload.pop("end_at_offset_hours", None)
        if offset is not None:
            end = clock.now_utc() + timedelta(hours=float(offset))
            payload["end_at"] = timeutil.to_display(end, "Asia/Shanghai")
        payload.setdefault("title", "未命名事务")
        env = await gateway.invoke("affair.create", payload, actor)
        if not env.ok:
            raise ToolException(env.error.message if env.error else "创建失败")
        return str(env.data["id"])

    if a_type == "create_note":
        # M4：笔记模块已就绪——落地为 source='ai' 的笔记，
        # 自动回填来源会议室与绑定事务（会议室侧上下文，客户端 payload 不必带）
        payload.pop("template", None)  # 模板名非 note.create 入参，避免歧义
        payload.setdefault("title", "未命名笔记")
        payload["source_room_id"] = room_id
        if bind_affair_ids and not payload.get("related_affair_ids"):
            payload["related_affair_ids"] = bind_affair_ids
        env = await gateway.invoke("note.create", payload, actor)
        if not env.ok:
            raise ToolException(
                env.error.message if env.error else "创建笔记失败",
                code=(env.error.code if env.error else ErrorCode.INTERNAL_ERROR),
            )
        return str(env.data["id"])

    raise ValidationFailed(f"未知的动作类型：{a_type}")
