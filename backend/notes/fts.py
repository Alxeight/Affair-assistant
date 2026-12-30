"""notes FTS 索引维护（FR-N-05 全文检索）。

与 affairs/fts.py 同一模式（含同一踩坑决策）：
- 中文 bigram 预处理 + unicode61 分词（「季度报告」→「季度 度报 报告」）；
- 订阅 note.created / updated / deleted 事件，handler 只入队，
  flusher 按 note_fts_update_window_sec（默认 1s）批量落索引；
- 主写入流程不因索引失败而回滚：自开 Session，异常仅记 WARN 进重试队列；
- 采用普通内容表（非 contentless）：MATCH 结果需回读 note_id。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from sqlalchemy import select, text as sql_text

from core.logging import get_logger

from .models import Note

_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")
# 混排段切分：连续拉丁/数字段与连续中文段（「REST通道」→ REST + 通道）
_SEGMENT_RE = re.compile(r"([A-Za-z0-9_]+)|([\u4e00-\u9fff]+)")


def bigram(text: str) -> str:
    """中文相邻双字切分；英文/数字单词原样保留；混排段各自处理。

    与事务侧实现同源，但修正了混排缺陷：单一 chunk 内的拉丁段不再被丢弃
    （「REST通道」→「rest 通道」，否则英文前缀永远搜不到）。
    """
    out: list[str] = []
    for chunk in _TOKEN_RE.findall(text or ""):
        for latin, cjk in _SEGMENT_RE.findall(chunk):
            if latin:
                out.append(latin.lower())
                continue
            cleaned = cjk
            if len(cleaned) <= 2:
                out.append(cleaned)
            else:
                out.extend(cleaned[i : i + 2] for i in range(len(cleaned) - 1))
    return " ".join(out)


def expand_query(keyword: str) -> list[str]:
    return bigram(keyword).split()


class NotesFtsIndexer:
    """FTS5 维护器：订阅事件 → 入队 → 批量窗口落库。测试可 flush_now() 求确定性。"""

    def __init__(self, session_factory, *, settings: Any) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._queue: dict[str, str] = {}  # note_id → action(index|remove)，后写覆盖先写
        self._retry: list[tuple[str, str]] = []
        self._flusher: asyncio.Task[Any] | None = None
        self._log = get_logger("notes.fts")

    # ---------------- 事件入口（由 app 装配时订阅） ----------------
    def on_note_event(self, payload: dict[str, Any]) -> None:
        note_id = payload.get("note_id")
        if note_id:
            self._queue[str(note_id)] = "index"

    def on_note_deleted(self, payload: dict[str, Any]) -> None:
        note_id = payload.get("note_id")
        if note_id:
            self._queue[str(note_id)] = "remove"

    # ---------------- 索引写入 ----------------
    async def _index_one(self, session, note_id: str) -> None:
        note = (await session.execute(select(Note).where(Note.id == note_id))).scalar_one_or_none()
        await self._remove_raw(session, note_id)
        if note is None:
            return
        tag_names = (
            await session.execute(sql_text(
                "SELECT tags.name FROM note_tags JOIN tags ON tags.id = note_tags.tag_id "
                "WHERE note_tags.note_id = :nid"
            ), {"nid": note_id})
        ).scalars().all()

        await session.execute(
            sql_text(
                "INSERT INTO notes_fts(note_id, title, content, tags_text) "
                "VALUES (:nid, :title, :content, :tags)"
            ),
            {
                "nid": note_id,
                "title": bigram(note.title or ""),
                "content": bigram(note.content or ""),
                "tags": bigram(" ".join(tag_names)),
            },
        )

    @staticmethod
    async def _remove_raw(session, note_id: str) -> None:
        await session.execute(
            sql_text("DELETE FROM notes_fts WHERE note_id = :nid"), {"nid": note_id}
        )

    async def flush_now(self) -> int:
        if not self._queue:
            pending = self._retry
            self._retry = []
            for note_id, action in pending:
                self._queue[note_id] = action
            if not self._queue:
                return 0
        batch, self._queue = dict(self._queue), {}
        failures: list[tuple[str, str]] = []
        processed = 0
        async with self._session_factory() as session:
            for note_id, action in batch.items():
                try:
                    if action == "remove":
                        await self._remove_raw(session, note_id)
                    else:
                        await self._index_one(session, note_id)
                    processed += 1
                except Exception as exc:  # noqa: BLE001 - 索引失败不回滚主流程
                    self._log.warn("fts.index_failed", note_id=note_id, error=str(exc))
                    failures.append((note_id, action))
            try:
                await session.commit()
            except Exception as exc:  # noqa: BLE001
                self._log.error("fts.commit_failed", error=str(exc), count=len(batch))
                return 0
        self._retry.extend(failures)
        return processed

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        if self._flusher is None:
            window = float(getattr(self._settings, "note_fts_update_window_sec", 1.0))
            self._flusher = asyncio.create_task(self._loop(window))

    async def stop(self) -> None:
        if self._flusher:
            self._flusher.cancel()
            try:
                await self._flusher
            except asyncio.CancelledError:
                pass
            self._flusher = None
        await self.flush_now()

    async def _loop(self, window: float) -> None:
        try:
            while True:
                await asyncio.sleep(window)
                await self.flush_now()
        except asyncio.CancelledError:  # pragma: no cover - 优雅退出
            raise


async def search_ids_with_session(session, keyword: str, *, limit: int = 200) -> list[str]:
    """在调用方事务内做 FTS 检索（供 note.query 复用同一 Session）。

    全库检索（含归档）：命中后由 SQL 侧状态过滤决定可见性，
    软删除笔记默认不会出现在结果里（FR-N-05 验收）。
    """
    tokens = expand_query(keyword)
    if not tokens:
        return []
    match_expr = " AND ".join(f'"{t}"' for t in tokens)
    try:
        rows = (
            await session.execute(
                sql_text(
                    "SELECT note_id FROM notes_fts WHERE notes_fts MATCH :m LIMIT :lim"
                ),
                {"m": match_expr, "lim": limit},
            )
        ).all()
    except Exception as exc:  # noqa: BLE001 - FTS 表缺失（未迁移）时不能炸查询
        get_logger("notes.fts").error("fts.search_failed", error=str(exc))
        return []
    return [r[0] for r in rows]
