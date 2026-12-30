"""notes 服务层（FR-N-02 创建 / FR-N-04 穿透 / FR-N-05 管理检索 / FR-N-06 纪要归档）。

铁律：
1. AI 生成的内容不自动落库——草稿由前端编辑器持有，只有显式 note.create/update 才写库
   （本层是唯一写入口，M3 建议落地 create_note 也必须经这里的工具链）；
2. 关联事务是弱引用：建立链接时存快照，事务删除后链接与快照原样保留；
3. 事务实时状态一律经 ToolGateway 的 affair.query 获取（构造注入 gateway），
   本模块不 import affairs、不 JOIN affairs 表；
4. 读写顺序约束：涉及关联快照的嵌套读（affair.query）发生在本 Session 的
   首次 flush 之前，避免 SQLite WAL 单写者下嵌套写与外层未提交写互锁。
"""

from __future__ import annotations

from typing import Any

from core import event_names, ids, tenant_ctx, timeutil
from gateway.errors import Conflict, ValidationFailed
from gateway.schemas import Actor

from . import markdown as md
from . import templates as template_mod
from .fts import search_ids_with_session
from .models import AFFAIR_SNAPSHOT_GONE, Note, NoteTemplate
from .repository import (
    LinkRepository,
    NoteRepository,
    NoteTagRepository,
    TemplateRepository,
)
from .schemas import note_view, template_view

_ALL_AFFAIR_STATUS = ["pending", "active", "archived", "deleted"]


def _iso(dt) -> str:
    return timeutil.to_iso(dt)


class NoteService:
    """一次工具调用一个实例（由 tools.py / router.py 组装）；commit 由调用方负责。"""

    def __init__(
        self,
        session,
        *,
        bus,
        clock,
        settings,
        gateway: Any = None,
        actor: Actor | None = None,
        owner_id: str = "",
    ) -> None:
        self.session = session
        self.bus = bus
        self.clock = clock
        self.settings = settings
        self.gateway = gateway
        self.actor = actor
        owner_id = owner_id or tenant_ctx.current_user_id()
        self.owner_id = owner_id
        self.repo = NoteRepository(session, owner_id)
        self.links = LinkRepository(session, owner_id)
        self.note_tags = NoteTagRepository(session, owner_id)
        self.templates = TemplateRepository(session, owner_id)
        self.warnings: list[str] = []

    # ================================================================ 关联事务实时状态（经网关）
    async def _live_affair_map(self, affair_ids: list[str]) -> dict[str, dict[str, Any]]:
        """经 affair.query 批量取实际状态（FR-N-04 §3.4.2 状态推断流程）。"""
        if not self.gateway or not affair_ids:
            return {}
        unique = list(dict.fromkeys(affair_ids))
        # _internal=True：进程内聚合取数（不重复审计/限流，规避 WAL 单写者互锁），
        # 鉴权与校验仍全量执行
        env = await self.gateway.invoke(
            "affair.query",
            {"ids": unique, "status": _ALL_AFFAIR_STATUS, "limit": max(20, len(unique))},
            self.actor or Actor(),
            _internal=True,
        )
        if not env.ok:
            # 实时校准失败：退回快照（缓存兜底），不炸查询
            self.warnings.append("关联事务实时状态校准失败，本次展示快照状态")
            return {}
        return {str(item["id"]): item for item in env.data.get("items", [])}

    async def _snapshots_for(self, affair_ids: list[str]) -> dict[str, dict[str, str]]:
        """新链接的快照来源：实时查询；查不到 → title=""、status=gone。"""
        live = await self._live_affair_map(affair_ids)
        out: dict[str, dict[str, str]] = {}
        for affair_id in dict.fromkeys(affair_ids):
            item = live.get(affair_id)
            if item is not None:
                out[affair_id] = {
                    "title": str(item.get("title") or ""),
                    "status": str(item.get("status") or "active"),
                }
            else:
                out[affair_id] = {"title": "", "status": AFFAIR_SNAPSHOT_GONE}
                self.warnings.append(f"关联事务 {affair_id} 不存在（已删除或从未存在），链接仍会保留快照")
        return out

    # ================================================================ 创建（FR-N-02 四入口）
    async def create(
        self,
        *,
        title: str,
        content: str,
        category: str,
        tag_names: list[str],
        related_affair_ids: list[str],
        source_room_id: str | None,
        template_id: str | None,
        pinned: bool,
    ) -> Note:
        now = self.clock.now_utc()
        title = (title or "").strip()
        if not title:
            raise ValidationFailed("标题不能为空", fields=["title"])

        max_content = int(getattr(self.settings, "note_max_content_length", 200_000))
        if len(content or "") > max_content:
            raise ValidationFailed(f"正文超过上限 {max_content} 字", fields=["content"])

        max_related = int(getattr(self.settings, "note_max_related_affairs", 20))
        unique_affairs = list(dict.fromkeys(related_affair_ids or []))
        if len(unique_affairs) > max_related:
            raise ValidationFailed(
                f"单条笔记最多关联 {max_related} 条事务（FR-N-02 §3.2.4）", fields=["related_affair_ids"]
            )

        # 来源推断（§3.2.1 四入口）：ai actor → ai；带会议室 → meeting；
        # 带模板 → template；其余 manual。客户端不能直接伪造 source。
        if self.actor is not None and getattr(self.actor, "type", "") == "ai":
            source = "ai"
        elif source_room_id:
            source = "meeting"
        elif template_id:
            source = "template"
        else:
            source = "manual"

        template: NoteTemplate | None = None
        if template_id:
            template = await self.templates.get(template_id)
            if template is None or not template.enabled:
                raise ValidationFailed("模板不存在或已停用", fields=["template_id"])
            if not (content or "").strip():
                content = template_mod.render_template(
                    template.content, title=title, now=now,
                    tz=self.settings.display_timezone,
                )

        # 嵌套读（affair.query）先于本 Session 任何写（见模块头注释第 4 条）
        snapshots = await self._snapshots_for(unique_affairs)

        note = Note(
            id=ids.new_id(),
            title=title,
            content=content or "",
            category=category,
            source=source,
            source_room_id=source_room_id,
            template_id=template_id,
            word_count=md.word_count(content or ""),
            pinned=1 if pinned else 0,
            status="active",
            created_at=_iso(now),
            updated_at=_iso(now),
        )
        await self.repo.add(note)

        if tag_names:
            await self.note_tags.sync_note_tags(note.id, tag_names, now=now)
        for affair_id in unique_affairs:
            snap = snapshots[affair_id]
            await self.links.add(
                note.id, affair_id,
                title_snapshot=snap["title"], status_snapshot=snap["status"], now=now,
            )
            self.bus.publish(
                event_names.NOTE_LINKED,
                {"note_id": note.id, "affair_id": affair_id, "action": "link"},
            )
        if template is not None:
            await self.templates.bump_usage(template.id, now=now)

        self.bus.publish(
            event_names.NOTE_CREATED,
            {"note_id": note.id, "related_affair_ids": unique_affairs},
        )
        return note

    # ================================================================ 更新（FR-N-05 管理 + 归档）
    async def update(
        self,
        *,
        note_id: str,
        fields: dict[str, Any],
        tag_names: list[str] | None,
        related_affair_ids: list[str] | None,
    ) -> Note:
        note = await self.repo.get_or_404(note_id, include_deleted=True)
        if note.is_deleted:
            raise Conflict("回收站中的笔记不能编辑，请先恢复")
        now = self.clock.now_utc()

        changed: list[str] = []
        if fields.get("title") is not None:
            note.title = str(fields["title"]).strip()
            changed.append("title")
        if fields.get("content") is not None:
            content = str(fields["content"])
            max_content = int(getattr(self.settings, "note_max_content_length", 200_000))
            if len(content) > max_content:
                raise ValidationFailed(f"正文超过上限 {max_content} 字", fields=["content"])
            note.content = content
            note.word_count = md.word_count(content)
            changed.extend(["content", "word_count"])
        if fields.get("category") is not None:
            note.category = fields["category"]
            changed.append("category")
        if fields.get("pinned") is not None:
            note.pinned = 1 if fields["pinned"] else 0
            changed.append("pinned")
        if fields.get("status") is not None:
            target = fields["status"]
            if target not in ("active", "archived"):
                raise ValidationFailed("仅支持 active / archived 手动切换", fields=["status"])
            if note.status == "deleted":
                raise Conflict("回收站状态需经恢复操作，不能直接改状态")
            note.status = target
            changed.append("status")

        # 嵌套读先于写：新增链接的快照在本 Session 首次 flush 前取
        new_links: list[tuple[str, dict[str, str]]] = []
        if related_affair_ids is not None:
            max_related = int(getattr(self.settings, "note_max_related_affairs", 20))
            unique_affairs = list(dict.fromkeys(related_affair_ids))
            if len(unique_affairs) > max_related:
                raise ValidationFailed(
                    f"单条笔记最多关联 {max_related} 条事务", fields=["related_affair_ids"]
                )
            existing = {link.affair_id for link in await self.links.links_of(note.id)}
            to_add = [aid for aid in unique_affairs if aid not in existing]
            if to_add:
                snapshots = await self._snapshots_for(to_add)
                new_links = [(aid, snapshots[aid]) for aid in to_add]

        note.updated_at = _iso(self.clock.now_utc())

        if tag_names is not None:
            await self.note_tags.sync_note_tags(note.id, tag_names, now=now)
            changed.append("tags")

        if related_affair_ids is not None:
            existing = {link.affair_id for link in await self.links.links_of(note.id)}
            for affair_id, snap in new_links:
                await self.links.add(
                    note.id, affair_id,
                    title_snapshot=snap["title"], status_snapshot=snap["status"],
                    now=self.clock.now_utc(),
                )
                self.bus.publish(
                    event_names.NOTE_LINKED,
                    {"note_id": note.id, "affair_id": affair_id, "action": "link"},
                )
            for affair_id in existing - set(unique_affairs):
                await self.links.remove(note.id, affair_id)
                self.bus.publish(
                    event_names.NOTE_LINKED,
                    {"note_id": note.id, "affair_id": affair_id, "action": "unlink"},
                )
            changed.append("related_affairs")

        await self.session.flush()
        self.bus.publish(
            event_names.NOTE_UPDATED,
            {"note_id": note.id, "word_count": note.word_count, "changed_fields": sorted(set(changed))},
        )
        return note

    # ================================================================ 任务清单勾选写回（FR-N-01 验收）
    async def toggle_task(self, note_id: str, task_index: int, *, done: bool | None) -> Note:
        note = await self.repo.get_or_404(note_id, include_deleted=True)
        if note.is_deleted:
            raise Conflict("回收站中的笔记不能编辑，请先恢复")
        new_content, changed = md.toggle_task(note.content or "", task_index, done=done)
        if not changed:
            raise ValidationFailed(
                f"第 {task_index} 个任务项不存在或状态未变化", fields=["task_index"]
            )
        note.content = new_content
        note.word_count = md.word_count(new_content)
        note.updated_at = _iso(self.clock.now_utc())
        await self.session.flush()
        self.bus.publish(
            event_names.NOTE_UPDATED,
            {"note_id": note.id, "word_count": note.word_count, "changed_fields": ["content"]},
        )
        return note

    # ================================================================ 删除 / 恢复（FR-N-05）
    async def delete(
        self, ids: list[str], *, hard: bool, reason: str | None, actor: str
    ) -> dict[str, Any]:
        now = self.clock.now_utc()
        deleted, missing = [], []
        for note_id in ids:
            note = await self.repo.get(note_id, include_deleted=True)
            if note is None:
                missing.append(note_id)
                continue
            if hard:
                # 物理删除：清理链接 / 标签关联 / FTS 行，但绝不触碰任何事务
                await self.links.remove_all_for_note(note_id)
                await self.note_tags.remove_all_for_note(note_id)
                await self.repo.delete(note)
            else:
                if note.is_deleted:
                    continue  # 已在回收站，幂等
                self.repo.soft_delete(note, actor=actor, reason=reason, now=now)
                note.updated_at = _iso(now)
            deleted.append(note_id)
            self.bus.publish(
                event_names.NOTE_DELETED, {"note_id": note_id, "hard": hard}
            )
        return {"deleted": deleted, "missing": missing, "hard": hard}

    async def restore(self, ids: list[str]) -> dict[str, Any]:
        """回收站恢复（仅 user）。core 契约：恢复回 archived。"""
        now = self.clock.now_utc()
        restored, missing, skipped = [], [], []
        for note_id in ids:
            note = await self.repo.get(note_id, include_deleted=True)
            if note is None:
                missing.append(note_id)
                continue
            if not note.is_deleted:
                skipped.append(note_id)
                continue
            self.repo.restore(note, now=now)
            note.updated_at = _iso(now)
            restored.append(note_id)
            self.bus.publish(
                event_names.NOTE_UPDATED,
                {"note_id": note_id, "changed_fields": ["status"], "from": "deleted"},
            )
        return {"restored": restored, "missing": missing, "skipped": skipped}

    # ================================================================ 查询与视图（FR-N-05 / FR-N-04）
    async def query(self, p: dict[str, Any]) -> dict[str, Any]:
        if p.get("keyword"):
            p = {**p, "keyword_ids": await search_ids_with_session(self.session, p["keyword"])}
        else:
            p = {**p, "keyword_ids": None}

        status = p.get("status") or []
        if not status and p.get("ids"):
            status = ["active", "archived"]  # 编辑器按 ID 取：默认放宽到含归档，回收站仍隔离
        elif not status:
            status = ["active"]              # 主列表只含未归档；归档区/回收站显式索取
        p = {**p, "status": status}

        total, items = await self.repo.query(p)
        views = await self.build_views(items, resolve_affairs=bool(p.get("resolve_affairs", True)))
        return {"total": total, "count": len(views), "items": views}

    async def build_views(self, notes: list[Note], *, resolve_affairs: bool = True) -> list[dict[str, Any]]:
        tz = self.settings.display_timezone
        excerpt_len = int(getattr(self.settings, "note_excerpt_length", 80))
        ids_list = [n.id for n in notes]
        tags_map = await self.note_tags.tag_names_for(ids_list)
        links_map = await self.links.links_of_many(ids_list)

        # 实时状态校准：一次嵌套调用覆盖本页全部关联事务
        live_map: dict[str, dict[str, Any]] = {}
        if resolve_affairs:
            all_affair_ids = sorted(
                {link.affair_id for links in links_map.values() for link in links}
            )
            live_map = await self._live_affair_map(all_affair_ids)

        views: list[dict[str, Any]] = []
        for note in notes:
            related: list[dict[str, Any]] = []
            for link in links_map.get(note.id, []):
                live = live_map.get(link.affair_id)
                if live is not None:
                    status = str(live.get("status") or link.affair_status_snapshot)
                    title = str(live.get("title") or "") or link.affair_title_snapshot
                    exists = True
                elif resolve_affairs:
                    status = link.affair_status_snapshot
                    title = link.affair_title_snapshot
                    exists = False
                else:
                    status = link.affair_status_snapshot
                    title = link.affair_title_snapshot
                    exists = None
                related.append(
                    {
                        "affair_id": link.affair_id,
                        "title_snapshot": link.affair_title_snapshot,
                        "status": status,
                        "title": title,
                        "exists": exists,
                    }
                )
            views.append(
                note_view(
                    note,
                    tz,
                    extra={
                        "tags": tags_map.get(note.id, []),
                        "excerpt": md.excerpt(note.content or "", excerpt_len),
                        "related_affairs": related,
                        "related_count": len(related),
                    },
                )
            )
        return views

    # ================================================================ 模板（FR-N-03）
    async def list_templates(
        self, *, category: str | None = None, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        items = await self.templates.list_templates(
            category=category, include_disabled=include_disabled
        )
        return [template_view(t) for t in items]

    async def render_template(self, template_id: str, *, title: str) -> dict[str, Any]:
        template = await self.templates.get_or_404(template_id)
        if not template.enabled:
            raise Conflict("模板已停用")
        rendered = template_mod.render_template(
            template.content, title=title or "未命名笔记",
            now=self.clock.now_utc(), tz=self.settings.display_timezone,
        )
        view = template_view(template)
        view["rendered_content"] = rendered
        return view

    async def create_template(
        self, *, name: str, category: str | None, content: str
    ) -> NoteTemplate:
        name = (name or "").strip()
        if not name:
            raise ValidationFailed("模板名不能为空", fields=["name"])
        if not (content or "").strip():
            raise ValidationFailed("模板内容不能为空", fields=["content"])
        if await self.templates.by_name(name) is not None:
            raise Conflict(f"模板名「{name}」已存在")
        now = _iso(self.clock.now_utc())
        template = NoteTemplate(
            id=ids.new_id(), name=name, category=category, content=content,
            builtin=0, enabled=1, usage_count=0, created_at=now, updated_at=now,
        )
        await self.templates.add(template)
        return template

    async def update_template(
        self, template_id: str, *, name: str | None, category: str | None,
        content: str | None, enabled: bool | None,
    ) -> NoteTemplate:
        template = await self.templates.get_or_404(template_id)
        now = _iso(self.clock.now_utc())
        if name is not None:
            if not name.strip():
                raise ValidationFailed("模板名不能为空", fields=["name"])
            other = await self.templates.by_name(name.strip())
            if other is not None and other.id != template.id:
                raise Conflict(f"模板名「{name.strip()}」已存在")
            template.name = name.strip()
        if template.builtin:
            # 内置模板：不可改内容/名称/分类，只能停启用（FR-N-03 §3.3.2）
            if content is not None and content != template.content:
                raise Conflict("内置模板不可修改内容，仅可停用")
            if name is not None and template.name != name.strip():
                raise Conflict("内置模板不可改名")
            if category is not None and template.category != category:
                raise Conflict("内置模板不可修改分类")
        else:
            if category is not None:
                template.category = category
            if content is not None:
                if not content.strip():
                    raise ValidationFailed("模板内容不能为空", fields=["content"])
                template.content = content
        if enabled is not None:
            template.enabled = 1 if enabled else 0
        template.updated_at = now
        await self.session.flush()
        return template

    async def delete_template(self, template_id: str) -> None:
        template = await self.templates.get_or_404(template_id)
        if template.builtin:
            raise Conflict("内置模板不可删除（可停用）")
        await self.templates.delete(template)
