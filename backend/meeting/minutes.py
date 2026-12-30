"""会议纪要草稿生成（FR-AI-07 / FR-N-06 承接，M4 联调）。

职责边界：meeting 侧只负责「把会议室里的真实数据组织成 Markdown 草稿」；
落库动作由 notes 侧的 note.create 承接（source='meeting' + source_room_id +
自动关联绑定事务）。草稿**永不自动落库**（FR-N-02 §3.2.3 铁律）——
必须进编辑器供人工修订、显式保存。

内容来源全部是已持久化的真实数据（消息流 + 结构化建议），
不含任何编造成分——与 MockProvider「空数据必须承认」同一纪律。
"""

from __future__ import annotations

import json
from typing import Any

from core import timeutil

from .models import Room
from .repository import MeetingRepository

ROLE_LABELS = {
    "host": "主持人",
    "planner": "规划师",
    "executor": "执行者",
    "risk_officer": "风险官",
    "recorder": "记录员",
    "skeptic": "质疑者",
    "guest": "来宾",
}

MODE_LABELS = {
    "free": "自由讨论",
    "round_robin": "依次轮流",
    "debate": "辩论",
    "solve": "求解（五步流水线）",
}


async def build_minutes_draft(session, room: Room, *, clock, tz: str = "Asia/Shanghai") -> dict[str, Any]:
    """生成纪要草稿（不落库）。返回前端编辑器可直接预填的结构。"""
    repo = MeetingRepository(session)
    now = clock.now_utc()
    local = timeutil.to_utc(timeutil.to_iso(now)).astimezone(timeutil._zone(tz))
    date_str = local.strftime("%Y-%m-%d")

    messages = await repo.list_messages(room.id)  # 未删除消息
    suggestions = await repo.suggestions_of_room(room.id)
    participants = await repo.participants_of(room.id)
    role_map = {p.id: p.role for p in participants}

    bind_affair_ids = json.loads(room.bind_affair_ids or "[]")

    # ---- 记录员发言优先作为纪要主体（recorder 人格卡的归纳输出） ----
    recorder_lines: list[str] = []
    for msg in messages:
        role = role_map.get(msg.sender_id, "")
        if role == "recorder" and msg.kind == "text":
            recorder_lines.append(str(msg.content))

    # ---- 建议结论与行动项 ----
    conclusions: list[str] = []
    action_items: list[str] = []
    for sug in suggestions:
        conclusions.append(str(sug.conclusion))
        try:
            actions = json.loads(sug.actions or "[]")
        except (ValueError, TypeError):
            actions = []
        for act in actions:
            payload = act.get("payload") or {}
            label = {
                "create_affair": "创建事务",
                "create_note": "创建笔记",
            }.get(str(act.get("type")), str(act.get("type")))
            title = str(payload.get("title") or "")
            state = "已落地" if act.get("applied_at") else "待执行"
            action_items.append(f"- [ ] {label}：{title}（{state}）")

    # ---- 各角色发言统计与关键发言（前 3 条非 host 短发言） ----
    by_role_count: dict[str, int] = {}
    key_quotes: list[str] = []
    for msg in messages:
        if msg.kind != "text":
            continue
        role = role_map.get(msg.sender_id, "unknown")
        by_role_count[role] = by_role_count.get(role, 0) + 1
        if role not in ("host", "recorder") and len(key_quotes) < 3:
            content = str(msg.content).strip().replace("\n", " ")
            if 8 <= len(content) <= 120:
                key_quotes.append(f"> **{ROLE_LABELS.get(role, role)}**：{content}")

    # ---- 组装 Markdown ----
    parts: list[str] = []
    parts.append(f"# {room.title} · 纪要\n")
    parts.append(f"> {date_str} · 模式：{MODE_LABELS.get(room.mode, room.mode)} · "
                 f"共 {len(messages)} 条消息\n")
    parts.append("\n## 议题\n\n- " + (room.title or "") + "\n")

    parts.append("## 结论\n")
    if conclusions:
        parts.extend(f"- {c}" for c in conclusions[:5])
    elif recorder_lines:
        parts.append(recorder_lines[-1])
    else:
        parts.append("- （本会议未产生结构化结论）")
    parts.append("")

    if key_quotes:
        parts.append("## 关键发言\n")
        parts.extend(key_quotes)
        parts.append("")

    if recorder_lines and len(recorder_lines) > 1:
        parts.append("## 讨论过程\n")
        parts.extend(f"{i+1}. {line}" for i, line in enumerate(recorder_lines[:-1]))
        parts.append("")

    parts.append("## 待办\n")
    if action_items:
        parts.extend(action_items)
    else:
        parts.append("- [ ] （无待办——可在编辑器中补充）")
    parts.append("")

    if by_role_count:
        stats = "、".join(
            f"{ROLE_LABELS.get(r, r)} {n} 条" for r, n in sorted(by_role_count.items())
        )
        parts.append(f"## 参与与发言\n\n{stats}\n")

    title = f"{room.title} · 纪要 · {date_str}"
    return {
        "room_id": room.id,
        "room_title": room.title,
        "title": title,
        "content": "\n".join(parts),
        "related_affair_ids": bind_affair_ids,
        "message_count": len(messages),
        "suggestion_count": len(suggestions),
        "generated_at": timeutil.to_iso(now),
    }
