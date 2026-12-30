"""内置五套笔记模板 + 占位符引擎（FR-N-03）。

模板内容为 Markdown；占位符四枚：{{title}} / {{date}} / {{datetime}} / {{author}}。
内置模板 builtin=1：不可删除、不可改内容，可停用（service 层强制）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core import ids, timeutil

from .models import NoteTemplate
from .repository import TemplateRepository

BUILTIN_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "name": "复盘模板",
        "category": "工作",
        "content": (
            "# {{title}} · 复盘\n\n"
            "> 完成于 {{date}} · 记录人：{{author}}\n\n"
            "## 目标\n\n- \n\n"
            "## 实际\n\n- \n\n"
            "## 差异\n\n- \n\n"
            "## 归因\n\n- \n\n"
            "## 改进动作\n\n"
            "- [ ] \n"
            "- [ ] \n"
        ),
    },
    {
        "name": "会议纪要",
        "category": "工作",
        "content": (
            "# {{title}}\n\n"
            "> {{datetime}} · 记录人：{{author}}\n\n"
            "## 议题\n\n- \n\n"
            "## 结论\n\n- \n\n"
            "## 待办\n\n"
            "- [ ] \n"
            "- [ ] \n\n"
            "## 责任人\n\n| 事项 | 责任人 | 截止 |\n| --- | --- | --- |\n"
            "|  |  |  |\n"
        ),
    },
    {
        "name": "问题排查",
        "category": "杂项",
        "content": (
            "# {{title}} · 问题排查\n\n"
            "> {{date}}\n\n"
            "## 现象\n\n- \n\n"
            "## 假设\n\n1. \n2. \n\n"
            "## 验证过程\n\n- \n\n"
            "## 根因\n\n- \n\n"
            "## 修复方案\n\n- \n"
        ),
    },
    {
        "name": "知识卡片",
        "category": None,
        "content": (
            "# {{title}}\n\n"
            "> 概念沉淀 · {{date}}\n\n"
            "## 概念\n\n一句话定义：\n\n"
            "## 要点\n\n- \n\n"
            "## 例子\n\n- \n\n"
            "## 关联\n\n- 相关事务：\n- 相关笔记：\n"
        ),
    },
    {
        "name": "项目启动",
        "category": "工作",
        "content": (
            "# {{title}} · 项目启动\n\n"
            "> {{date}} · 发起人：{{author}}\n\n"
            "## 背景\n\n- \n\n"
            "## 目标\n\n- \n\n"
            "## 范围\n\n**做：**\n- \n\n**不做：**\n- \n\n"
            "## 里程碑\n\n| 里程碑 | 时间 | 验收 |\n| --- | --- | --- |\n"
            "|  |  |  |\n\n"
            "## 风险\n\n- \n"
        ),
    },
)


async def ensure_builtin_templates(session: AsyncSession, clock) -> int:
    """幂等插入内置五套模板（缺哪套补哪套）。返回本次新增数。"""
    repo = TemplateRepository(session)
    now = timeutil.to_iso(clock.now_utc())
    added = 0
    for spec in BUILTIN_TEMPLATES:
        if await repo.by_name(str(spec["name"])) is not None:
            continue
        session.add(
            NoteTemplate(
                id=ids.new_id(),
                name=str(spec["name"]),
                category=spec.get("category"),
                content=str(spec["content"]),
                builtin=1,
                enabled=1,
                usage_count=0,
                created_at=now,
                updated_at=now,
            )
        )
        added += 1
    if added:
        await session.flush()
    return added


_PLACEHOLDER_DEFAULTS = {"author": "我"}


def render_template(content: str, *, title: str, now: datetime, tz: str, author: str | None = None) -> str:
    """占位符替换引擎（FR-N-03 §3.3.1）。

    {{title}}     → 笔记标题（或关联事务标题）
    {{date}}      → YYYY-MM-DD（展示时区）
    {{datetime}}  → YYYY-MM-DD HH:MM
    {{author}}    → 用户名（默认「我」）
    """
    local: datetime
    if now.tzinfo is None:
        # 宽容处理 naive 输入：视作目标展示时区（调用方多为测试/脚本）
        local = now.replace(tzinfo=timeutil._zone(tz))
    else:
        local = timeutil.to_utc(timeutil.to_iso(now)).astimezone(timeutil._zone(tz))
    mapping = {
        "title": title or "",
        "date": local.strftime("%Y-%m-%d"),
        "datetime": local.strftime("%Y-%m-%d %H:%M"),
        "author": (author or "").strip() or _PLACEHOLDER_DEFAULTS["author"],
    }
    out = content or ""
    for key, value in mapping.items():
        out = out.replace("{{" + key + "}}", value)
    return out
