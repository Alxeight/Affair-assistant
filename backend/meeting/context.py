"""上下文组装器（FR-AI-04 §3.4.2 / FR-AI-08 §3.8.1）。

上下文隔离 ≠ 上下文贫瘠：
- free 模式：可见其他 AI 原文（用于互相反驳）；
- round_robin / debate / solve：其他 AI 发言压缩为脱敏摘要注入（每条 ≤40 字），
  完全屏蔽会让讨论退化成五个独白。

裁剪规则（FR-AI-08）：
- 保留首条用户发言（议题原点）+ 最近 N 条（默认 20）；
- 总 token 超硬上限（默认 8000）时从最旧处丢弃（首条用户发言除外）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.config import Settings

from .models import Message, Participant, Room
from .mock_brain import AffairBrief
from .personas import ROLE_LABELS
from .providers import ChatMessage, _est_tokens

SYSTEM_HEADER = "【输出格式】用中文、简明分点；只依据下方事务上下文发言，禁止编造不存在的事务；引用事务时使用其真实标题。"
SUMMARY_LIMIT = 40


@dataclass
class AssembledContext:
    messages: list[ChatMessage] = field(default_factory=list)
    affairs: list[AffairBrief] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)   # Mock recorder 用
    topic: str = ""


def affairs_block(affairs: list[AffairBrief]) -> str:
    if not affairs:
        return "【绑定事务上下文】未查询到相关事务。"
    lines = [f"【绑定事务上下文】共 {len(affairs)} 条（经 affair.query 查询的真实数据）："]
    lines.extend(f"- {a.brief_line()}" for a in affairs)
    return "\n".join(lines)


MODE_NOTES: dict[str, str] = {
    "free": "【当前讨论模式】自由讨论：你可以反驳其他参与者的观点。",
    "round_robin": "【当前讨论模式】依次轮流：按顺序发言，参考他人的摘要发言。",
    "debate": "【当前讨论模式】辩论：正反方交替发言，每轮末由记录员小结。",
    "solve": "【当前讨论模式】求解：五步流水线（规划→质询→修订→落地→纪要）。",
}


def summarize_others(other_texts: list[dict[str, Any]]) -> str:
    """脱敏摘要：其他 AI 的发言压缩为 ≤40 字/条。"""
    lines = ["【其他参与者发言摘要】（脱敏，非原文）"]
    for item in other_texts[-8:]:
        role = ROLE_LABELS.get(item.get("sender_role", ""), item.get("sender_role", "?"))
        text = str(item.get("content", "")).replace("\n", " ")[:SUMMARY_LIMIT]
        lines.append(f"- {role}：{text}")
    return "\n".join(lines)


def build_context(
    *,
    room: Room,
    participant: Participant,
    persona: str,
    messages: list[Message],
    role_map: dict[str, str],
    affairs: list[AffairBrief],
    mode_position: str = "",
    require_suggestion: bool = False,
    settings: Settings,
) -> AssembledContext:
    """为一个 AI 参与者组装独立上下文窗口。"""
    others: list[dict[str, Any]] = []
    visible: list[dict[str, Any]] = []

    for msg in messages:
        if msg.deleted_at is not None or msg.kind == "system":
            continue
        role = role_map.get(msg.sender_id, "?")
        entry: dict[str, Any] = {
            "sender_id": msg.sender_id,
            "sender_role": role,
            "kind": msg.kind,
            "content": msg.content if msg.kind == "text" else msg.content,
        }
        if role == "host" and msg.kind == "text":
            visible.append(entry)                       # 用户公开发言恒可见
        elif msg.sender_id == participant.id:
            visible.append(entry)                       # 自己的（含 tool 消息）
        elif role != "host" and msg.kind == "text":
            if room.mode == "free":
                visible.append(entry)                   # free：他人原文
            else:
                others.append(entry)                    # 其余模式：脱敏摘要

    # ---- 裁剪：首条用户发言 + 最近 N 条 ----
    first_user_idx = next(
        (i for i, e in enumerate(visible) if e["sender_role"] == "host"), None
    )
    head = [visible[first_user_idx]] if first_user_idx is not None else []
    tail = [e for i, e in enumerate(visible) if i != first_user_idx]
    tail = tail[-settings.max_context_messages :]
    ordered = head + tail

    # ---- token 硬上限：从最旧丢弃（保留首条用户发言） ----
    def total_tokens(items: list[dict[str, Any]]) -> int:
        return sum(_est_tokens(str(e["content"])) for e in items)

    while len(ordered) > 1 and total_tokens(ordered) > settings.max_context_tokens:
        ordered.pop(1 if ordered[0]["sender_role"] == "host" else 0)

    # ---- system 组装 ----
    topic = next(
        (str(e["content"])[:80] for e in ordered if e["sender_role"] == "host"),
        room.title,
    )
    system_parts = [persona.strip(), SYSTEM_HEADER, affairs_block(affairs), MODE_NOTES.get(room.mode, "")]
    if mode_position:
        system_parts.append(f"【流程位置】{mode_position}")
    if room.mode != "free" and others:
        system_parts.append(summarize_others(others))

    chat: list[ChatMessage] = [ChatMessage(role="system", content="\n\n".join(p for p in system_parts if p))]
    for e in ordered:
        chat.append(
            ChatMessage(
                role="user" if e["sender_role"] == "host" else "assistant",
                content=str(e["content"]),
            )
        )
    if require_suggestion:
        chat.append(
            ChatMessage(
                role="user",
                content=(
                    "请基于以上讨论输出结构化建议（JSON：conclusion/reasons/risks/actions，"
                    "actions 内时间用 end_at_offset_hours 相对时长）。"
                ),
            )
        )

    return AssembledContext(messages=chat, affairs=affairs, history=ordered, topic=topic)
