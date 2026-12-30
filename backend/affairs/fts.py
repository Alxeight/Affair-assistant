"""全文检索索引维护（FR-T-08）。

覆盖：标题、备注、所挂标签名。
中文方案：写入前把文本按相邻双字切分（bigram），空格连接后交给 unicode61 分词器——
「季度报告」→「季度 度报 报告」，任意连续两字子串都可命中。

维护方式：订阅 affair.created / updated / deleted / restored 事件，
handler 只入队，flusher 按 FTS_UPDATE_WINDOW_SEC（默认 1s）批量落索引。
主写入流程不因索引失败而回滚：本组件自开 Session，异常仅记 WARN 并进重试队列。

表结构决策：规格原文的 content=''（contentless）会让 MATCH 结果所有列为 NULL，
无法回读 affair_id，故采用普通内容表（文本冗余一份，单机场景可接受）。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from sqlalchemy import select, text as sql_text

from core.logging import get_logger

from .models import Affair, AffairTag, Tag

_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")


def bigram(text: str) -> str:
    """中文相邻双字切分；英文/数字单词原样保留；两者混排各自处理。"""
    out: list[str] = []
    for chunk in _TOKEN_RE.findall(text or ""):
        if re.fullmatch(r"[A-Za-z0-9_]+", chunk):
            out.append(chunk.lower())
            continue
        cleaned = re.sub(r"[^\u4e00-\u9fff]", "", chunk)
        if len(cleaned) <= 2:
            out.append(cleaned)
            continue
        out.extend(cleaned[i : i + 2] for i in range(len(cleaned) - 1))
    return " ".join(out)


def expand_query(keyword: str) -> list[str]:
    """检索词同样 bigram 化；全部 token 以 AND 组合。"""
    tokens = bigram(keyword).split()
    return tokens


class FtsIndexer:
    """FTS5 维护器：订阅事件 → 入队 → 批量窗口落库。测试可 flush_now() 求确定性。"""

    def __init__(self, session_factory, *, settings: Any) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._queue: dict[str, str] = {}  # affair_id → action(index|remove)，后写覆盖先写
        self._retry: list[tuple[str, str]] = []
        self._flusher: asyncio.Task[Any] | None = None
        self._log = get_logger("affairs.fts")

    # ---------------- 事件入口（由 app 装配时订阅；总线回调只传 payload） ----------------
    def on_affair_event(self, payload: dict[str, Any]) -> None:
        affair_id = payload.get("affair_id")
        if affair_id:
            self._queue[str(affair_id)] = "index"

    def on_affair_deleted(self, payload: dict[str, Any]) -> None:
        affair_id = payload.get("affair_id")
        if affair_id:
            self._queue[str(affair_id)] = "remove"

    # ---------------- 索引写入 ----------------
    async def _index_one(self, session, affair_id: str) -> None:
        affair = (
            await session.execute(select(Affair).where(Affair.id == affair_id))
        ).scalar_one_or_none()
        await self._remove_raw(session, affair_id)
        if affair is None:
            return
        tag_names = (
            await session.execute(
                select(Tag.name)
                .join(AffairTag, AffairTag.tag_id == Tag.id)
                .where(AffairTag.affair_id == affair_id)
            )
        ).scalars().all()

        await session.execute(
            sql_text(
                "INSERT INTO affairs_fts(affair_id, title, remark, tags_text) "
                "VALUES (:aid, :title, :remark, :tags)"
            ),
            {
                "aid": affair_id,
                "title": bigram(affair.title or ""),
                "remark": bigram(affair.remark or ""),
                "tags": bigram(" ".join(tag_names)),
            },
        )

    @staticmethod
    async def _remove_raw(session, affair_id: str) -> None:
        await session.execute(
            sql_text("DELETE FROM affairs_fts WHERE affair_id = :aid"),
            {"aid": affair_id},
        )

    async def flush_now(self) -> int:
        """立即处理队列。返回处理条数；失败项进重试队列。"""
        if not self._queue:
            pending = self._retry
            self._retry = []
            for affair_id, action in pending:
                self._queue[affair_id] = action
            if not self._queue:
                return 0
        batch, self._queue = dict(self._queue), {}
        failures: list[tuple[str, str]] = []
        processed = 0
        async with self._session_factory() as session:
            for affair_id, action in batch.items():
                try:
                    if action == "remove":
                        await self._remove_raw(session, affair_id)
                    else:
                        await self._index_one(session, affair_id)
                    processed += 1
                except Exception as exc:  # noqa: BLE001 - 索引失败不回滚主流程
                    self._log.warn("fts.index_failed", affair_id=affair_id, error=str(exc))
                    failures.append((affair_id, action))
            try:
                await session.commit()
            except Exception as exc:  # noqa: BLE001
                self._log.error("fts.commit_failed", error=str(exc), count=len(batch))
                return 0
        self._retry.extend(failures)
        return processed

    async def search(self, keyword: str, *, limit: int = 200) -> list[str]:
        """返回命中的 affair_id 列表（含归档与回收站——检索是全库的，标注交给视图层）。"""
        tokens = expand_query(keyword)
        if not tokens:
            return []
        match_expr = " AND ".join(f'"{t}"' for t in tokens)
        async with self._session_factory() as session:
            try:
                rows = (
                    await session.execute(
                        sql_text(
                            "SELECT affair_id FROM affairs_fts "
                            "WHERE affairs_fts MATCH :m LIMIT :lim"
                        ),
                        {"m": match_expr, "lim": limit},
                    )
                ).all()
            except Exception as exc:  # noqa: BLE001
                self._log.error("fts.search_failed", error=str(exc))
                return []
        return [r[0] for r in rows]

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        if self._flusher is None:
            window = float(getattr(self._settings, "fts_update_window_sec", 1.0))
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
    """在调用方事务内做 FTS 检索（供 affair.query 复用同一 Session，保证快照一致）。

    全库检索：归档与回收站数据同样命中，状态标注交给视图层。
    """
    tokens = expand_query(keyword)
    if not tokens:
        return []
    match_expr = " AND ".join(f'"{t}"' for t in tokens)
    try:
        rows = (
            await session.execute(
                sql_text(
                    "SELECT affair_id FROM affairs_fts "
                    "WHERE affairs_fts MATCH :m LIMIT :lim"
                ),
                {"m": match_expr, "lim": limit},
            )
        ).all()
    except Exception as exc:  # noqa: BLE001 - FTS 表缺失（未迁移）时不能炸查询
        get_logger("affairs.fts").error("fts.search_failed", error=str(exc))
        return []
    return [r[0] for r in rows]
