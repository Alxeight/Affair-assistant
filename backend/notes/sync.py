"""affair.* 事件 → note_affair_links 快照同步（FR-N-04 §4.1 订阅事件表）。

规则（模块规格 05 §4.1）：
- affair.archived / archived.bulk → 快照置 archived；
- affair.deleted（软删）→ 快照置 deleted；（hard=True）→ 快照置 gone（已不存在）；
- affair.restored → 快照置 archived（core 契约：恢复回 archived，不直接回 active）；
- affair.updated 且标题变更 → 同步更新标题快照（默认同步）；
- 事件更新只是缓存维护；note.query 打开时会经 affair.query 实时校准，
  因此本组件失败仅记日志，不影响主流程（handler 异常由总线隔离）。

实现：每个 handler 自开 Session 独立提交（事件在主事务 commit 之后才投递，
不存在与主写入的锁竞争）。
"""

from __future__ import annotations

from typing import Any

from core.logging import get_logger

from .repository import AFFAIR_SNAPSHOT_GONE, LinkRepository

log = get_logger("notes.sync")


class AffairSnapshotSync:
    """由 app 装配订阅；一次进程一个实例（与 affairs FtsIndexer 同一挂法）。"""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    # ---- 每个事件独立事务 ----
    async def _apply_status(self, affair_ids: list[str], status: str, event: str) -> None:
        if not affair_ids:
            return
        try:
            async with self._session_factory() as session:
                repo = LinkRepository(session)
                n = await repo.update_status_snapshot(affair_ids, status)
                await session.commit()
            if n:
                log.info("note.snapshot_updated", event=event, status=status, links=n)
        except Exception as exc:  # noqa: BLE001 - 缓存维护失败不阻断
            log.warn("note.snapshot_update_failed", event=event, error=str(exc))

    async def _apply_title(self, affair_id: str, title: str) -> None:
        try:
            async with self._session_factory() as session:
                repo = LinkRepository(session)
                n = await repo.update_title_snapshot(affair_id, title)
                await session.commit()
            if n:
                log.info("note.snapshot_title_updated", affair_id=affair_id, links=n)
        except Exception as exc:  # noqa: BLE001
            log.warn("note.snapshot_title_update_failed", affair_id=affair_id, error=str(exc))

    # ---- 事件入口（总线回调只传 payload） ----
    async def on_archived(self, payload: dict[str, Any]) -> None:
        await self._apply_status([str(payload["affair_id"])], "archived", "affair.archived")

    async def on_archived_bulk(self, payload: dict[str, Any]) -> None:
        ids = [str(x) for x in payload.get("ids") or []]
        await self._apply_status(ids, "archived", "affair.archived.bulk")

    async def on_deleted(self, payload: dict[str, Any]) -> None:
        hard = bool(payload.get("hard"))
        status = AFFAIR_SNAPSHOT_GONE if hard else "deleted"
        await self._apply_status([str(payload["affair_id"])], status, "affair.deleted")

    async def on_restored(self, payload: dict[str, Any]) -> None:
        # core 契约：恢复回 archived（需用户显式重新激活）
        await self._apply_status([str(payload["affair_id"])], "archived", "affair.restored")

    async def on_updated(self, payload: dict[str, Any]) -> None:
        affair_id = str(payload.get("affair_id") or "")
        changed = payload.get("changed_fields") or []
        title = payload.get("title")
        if not affair_id:
            return
        # M4 补丁：affair.updated 在标题变更时携带 title（见 affairs/service.py），
        # 旧事件（无 title）则跳过标题同步——实时校准仍会在查询时纠偏。
        if "title" in changed and isinstance(title, str):
            await self._apply_title(affair_id, title)
        # 状态翻转（pending→active / archived→active）同步快照
        if "status" in changed and payload.get("from") in ("pending", "archived"):
            await self._apply_status([affair_id], "active", "affair.updated")
