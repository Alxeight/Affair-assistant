"""notes REST 路由（模板管理 / 任务清单写回 / 统计）。

挂载：app.py 的 create_app() 调用 register_notes_routes(app, container)。

分工边界（与 meeting.router 同一模式）：
- 笔记 CRUD 一律走 ToolGateway（note.* 六工具，REST 通道为 /api/v1/tools/invoke），
  本文件不重复业务入口；
- 这里只放「编辑器配套的 UI 编排」：模板库管理（FR-N-03 管理面）、
  任务清单勾选写回（FR-N-01 验收）、笔记侧统计。
Router 不写业务规则、不碰事务边界以外的逻辑，Service 内 commit 由本层负责。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from .schemas import NoteTaskToggleParams, template_view
from .service import NoteService
from .templates import ensure_builtin_templates


# ---------------------------------------------------------------- 请求体
class TemplateCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: str | None = Field(default=None, max_length=16)
    content: str = Field(min_length=1)


class TemplateUpdateBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: str | None = Field(default=None, max_length=16)
    content: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None


class TemplateRenderBody(BaseModel):
    title: str | None = Field(default=None, max_length=200)


def _svc(session, container) -> NoteService:
    from gateway.schemas import Actor

    return NoteService(
        session,
        bus=container.bus, clock=container.clock, settings=container.settings,
        gateway=container.gateway,
        actor=Actor(type="user", id="notes-ui"),
    )


def register_notes_routes(app: FastAPI, container) -> None:
    # ================================================================ 模板库（FR-N-03）
    @app.get("/api/v1/notes/templates")
    async def notes_templates(category: str | None = None, include_disabled: bool = False) -> dict[str, Any]:
        async with container.database.session() as session:
            await ensure_builtin_templates(session, container.clock)
            await session.commit()
        async with container.database.session() as session:
            svc = _svc(session, container)
            items = await svc.list_templates(category=category, include_disabled=include_disabled)
            await session.commit()
        return {"ok": True, "total": len(items), "items": items}

    @app.post("/api/v1/notes/templates", status_code=201)
    async def notes_template_create(body: TemplateCreateBody) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            template = await svc.create_template(
                name=body.name, category=body.category, content=body.content
            )
            await session.commit()
        return {"ok": True, "template": template_view(template)}

    @app.patch("/api/v1/notes/templates/{template_id}")
    async def notes_template_update(template_id: str, body: TemplateUpdateBody) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            template = await svc.update_template(
                template_id,
                name=body.name, category=body.category,
                content=body.content, enabled=body.enabled,
            )
            await session.commit()
        return {"ok": True, "template": template_view(template)}

    @app.delete("/api/v1/notes/templates/{template_id}")
    async def notes_template_delete(template_id: str) -> dict[str, Any]:
        async with container.database.session() as session:
            svc = _svc(session, container)
            await svc.delete_template(template_id)
            await session.commit()
        return {"ok": True}

    @app.post("/api/v1/notes/templates/{template_id}/render")
    async def notes_template_render(template_id: str, body: TemplateRenderBody) -> dict[str, Any]:
        """选模板 → 占位符替换 → 载入编辑器（不落库、不加 usage_count）。"""
        async with container.database.session() as session:
            svc = _svc(session, container)
            data = await svc.render_template(template_id, title=body.title or "")
            await session.commit()
        return {"ok": True, "template": data}

    # ================================================================ 任务清单写回（FR-N-01）
    @app.post("/api/v1/notes/{note_id}/task-toggle")
    async def notes_task_toggle(note_id: str, body: NoteTaskToggleParams) -> dict[str, Any]:
        """勾选状态写回 Markdown 源码（服务端同一套规则，供 API/移动端复用）。"""
        async with container.database.session() as session:
            svc = _svc(session, container)
            note = await svc.toggle_task(note_id, body.task_index, done=body.done)
            await session.commit()
            views = await svc.build_views([note], resolve_affairs=False)
        return {"ok": True, "note": views[0]}

    # ================================================================ 笔记侧统计（测试台头部）
    @app.get("/api/v1/notes/stats")
    async def notes_stats() -> dict[str, Any]:
        from sqlalchemy import func, select

        from .models import Note

        async with container.database.session() as session:
            rows = (
                await session.execute(
                    select(Note.status, func.count()).group_by(Note.status)
                )
            ).all()
            by_status = {r[0]: int(r[1]) for r in rows}
            rows = (
                await session.execute(
                    select(Note.source, func.count())
                    .where(Note.status != "deleted")
                    .group_by(Note.source)
                )
            ).all()
            by_source = {r[0]: int(r[1]) for r in rows}
            svc = _svc(session, container)
            tags = await svc.note_tags.tag_cloud(30)
            await session.commit()
        return {
            "ok": True,
            "by_status": by_status,
            "by_source": by_source,
            "tags": tags,
        }
