"""FR-T-05 子事务 / FR-T-06 标签 / FR-T-07 提醒 / FR-T-08 FTS 四个子系统。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, text

from core import timeutil
from tests.conftest import ai, failed, invoke, ok, user

from affairs import fts as fts_mod
from affairs.models import Reminder


async def create_affair(container, *, actor=None, **overrides) -> dict:
    params: dict = {"title": "示例事务"}
    params.update(overrides)
    return ok(await invoke(container, "affair.create", params, actor))


async def reminder_rows(container, affair_id: str) -> list[Reminder]:
    async with container.database.session() as session:
        rows = (
            await session.execute(
                select(Reminder)
                .where(Reminder.affair_id == affair_id)
                .order_by(Reminder.trigger_at.asc())
            )
        ).scalars().all()
        return list(rows)


# ================================================================ FR-T-05 子事务
@pytest.mark.asyncio
class TestSubtasks:
    async def test_progress_derivation_and_hint(self, fake_container):
        data = await create_affair(
            fake_container,
            subtasks=[{"title": "a"}, {"title": "b", "is_done": True}, {"title": "c"}],
        )
        assert data["progress"] == 33  # round(1/3*100)

        # 勾完最后一个 → 100% + 非阻断提示
        env = await invoke(            fake_container,
            "affair.update",
            {
                "id": data["id"],
                "set_subtasks": [
                    {"id": sid, "title": title, "is_done": True}
                    for sid, title in await _sub_ids(fake_container, data["id"])
                ],
            },
            user("checker"),
        )
        assert env.ok
        assert env.data["progress"] == 100
        assert any("标记本体完成" in w for w in env.meta.warnings)

        # 取消一个勾选 → 进度回落
        env2 = await invoke(
            fake_container,
            "affair.update",
            {"id": data["id"], "set_subtasks": [{"title": "重建清单", "is_done": False}]},
            user("checker"),
        )
        assert env2.data["progress"] == 0

    async def test_replace_semantics_and_cascade(self, fake_container):
        data = await create_affair(
            fake_container, subtasks=[{"title": "原始1"}, {"title": "原始2"}]
        )
        # 无 id 的替换语义：清单整体替换（旧 2 项软删，新 2 项落地）
        env = await invoke(
            fake_container,
            "affair.update",
            {"id": data["id"], "set_subtasks": [{"title": "原始1", "is_done": True}, {"title": "新增3"}]},
            user("replacer"),
        )
        async with fake_container.database.session() as session:
            rows = (
                await session.execute(
                    text("SELECT title, is_done, status FROM subtasks WHERE affair_id=:a"),
                    {"a": data["id"]},
                )
            ).all()
        alive = {(r[0], r[1]) for r in rows if r[2] != "deleted"}
        dead = {r[0] for r in rows if r[2] == "deleted"}
        assert alive == {("原始1", 1), ("新增3", 0)}
        assert dead == {"原始1", "原始2"}

        # 父删除 → 级联；父恢复 → 子事务一并恢复
        await invoke(fake_container, "affair.delete", {"ids": [data["id"]]}, user("replacer"))
        await invoke(fake_container, "affair.restore", {"ids": [data["id"]]}, user("replacer"))
        async with fake_container.database.session() as session:
            statuses = (
                await session.execute(
                    text("SELECT status FROM subtasks WHERE affair_id=:a"), {"a": data["id"]}
                )
            ).scalars().all()
        assert all(s != "deleted" for s in statuses)

    async def test_over_50_rejected(self, fake_container):
        env = await invoke(
            fake_container,
            "affair.create",
            {"title": "清单超限", "subtasks": [{"title": f"项{i}"} for i in range(51)]},
            user("overflow"),
        )
        assert failed(env) == "VALIDATION_FAILED"


async def _sub_ids(container, affair_id: str) -> list[tuple[str, str]]:
    """读子事务 (id, title)，按 sort_order。"""
    async with container.database.session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, title FROM subtasks "
                    "WHERE affair_id=:a AND status!='deleted' ORDER BY sort_order"
                ),
                {"a": affair_id},
            )
        ).all()
    return [(r[0], r[1]) for r in rows]


# ================================================================ FR-T-06 标签
@pytest.mark.asyncio
class TestTags:
    async def test_dictionary_shared_and_usage_count(self, fake_container):
        await create_affair(fake_container, tags=["安全", "季度"])
        await create_affair(fake_container, tags=["安全"], actor=user("tag-creator-2"))
        async with fake_container.database.session() as session:
            rows = dict(
                (await session.execute(text("SELECT name, usage_count FROM tags"))).all()
            )
        assert rows["安全"] == 2
        assert rows["季度"] == 1

    async def test_remove_link_keeps_dictionary(self, fake_container):
        d1 = await create_affair(fake_container, tags=["安全"])
        await invoke(
            fake_container, "affair.update", {"id": d1["id"], "tags": []}, user("creator-1")
        )
        async with fake_container.database.session() as session:
            row = (
                await session.execute(text("SELECT name, usage_count FROM tags WHERE name='安全'"))
            ).one_or_none()
        assert row is not None, "删除引用不删字典项（FR-T-06 验收）"
        assert row[1] == 0

    async def test_and_semantics_filter(self, fake_container):
        await create_affair(fake_container, title="双标签事务", tags=["安全", "季度"])
        await create_affair(fake_container, title="单标签事务", tags=["安全"], actor=user("creator-1"))

        both = ok(await invoke(fake_container, "affair.query", {"tags": ["安全", "季度"]}, user("tag-reader")))
        assert both["total"] == 1 and both["items"][0]["title"] == "双标签事务"

        single = ok(await invoke(fake_container, "affair.query", {"tags": ["安全"]}, user("tag-reader")))
        assert single["total"] == 2


# ================================================================ FR-T-07 提醒
@pytest.mark.asyncio
class TestReminders:
    async def test_default_rules_created(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            title="带提醒的事务",
            start_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=2)),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=48)),
        )
        rows = await reminder_rows(fake_container, data["id"])
        pending = [r for r in rows if r.status == "pending"]
        types = sorted(r.type for r in pending)
        # start_due(2h) + end-24h(24h) + end-1h(47h) + overdue(48h) = 4 条
        assert types == ["end_due", "end_due", "overdue", "start_due"]

    async def test_time_change_rebuilds(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            start_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=2)),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=48)),
        )
        before = [r for r in await reminder_rows(fake_container, data["id"]) if r.status == "pending"]

        ok(
            await invoke(
                fake_container,
                "affair.update",
                {"id": data["id"], "end_at": timeutil.to_iso(clock.now_utc() + timedelta(hours=72))},
                user("time-editor"),
            )
        )
        rows = await reminder_rows(fake_container, data["id"])
        pending = [r for r in rows if r.status == "pending"]
        cancelled = [r for r in rows if r.status == "cancelled"]
        assert len(cancelled) >= len(before)  # 旧的未发送提醒全部取消
        assert pending, "新提醒按新时间重建"
        latest = max(r.trigger_at for r in pending)
        assert latest == timeutil.to_iso(clock.now_utc() + timedelta(hours=72))

    async def test_scan_fires_once_and_merges(self, fake_container):
        """start_due 与 overdue 同时到期：同批次只发 1 条，5 分钟窗口外补发剩余，永不重复。"""
        clock = fake_container.clock
        await create_affair(
            fake_container,
            title="40 分钟后到期",
            start_at=timeutil.to_iso(clock.now_utc() + timedelta(minutes=30)),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(minutes=40)),
        )
        clock.advance(minutes=41)  # start_due(+30) 与 overdue(+40) 双双到期
        assert await fake_container.reminder_scheduler.scan_once() == 1, "同批次合并"

        clock.advance(minutes=6)  # 超出 5 分钟合并窗口
        assert await fake_container.reminder_scheduler.scan_once() == 1, "剩余条目补发"

        clock.advance(minutes=1)
        assert await fake_container.reminder_scheduler.scan_once() == 0, "同一 reminder 永不重复触发"

        await fake_container.bus.flush_pending()
        events = await fake_container.bus.recent(limit=10, event="reminder.due")
        assert len(events) == 2
        types = sorted(e["payload"]["type"] for e in events)
        assert types == ["overdue", "start_due"]

    async def test_archived_affair_reminders_cancelled(self, fake_container):
        data = await create_affair(fake_container)
        ok(await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True}, user("archiver")))
        rows = await reminder_rows(fake_container, data["id"])
        assert all(r.status != "pending" for r in rows)

    async def test_disable_per_affair(self, fake_container):
        data = await create_affair(fake_container, reminders_enabled=False)
        rows = await reminder_rows(fake_container, data["id"])
        assert rows == []


# ================================================================ FR-T-08 FTS
@pytest.mark.asyncio
class TestFts:
    async def test_bigram_unit(self):
        assert fts_mod.bigram("季度报告") == "季度 度报 报告"
        assert fts_mod.bigram("报告") == "报告"
        assert fts_mod.expand_query("季度") == ["季度"]

    async def test_chinese_search_hits_title_and_remark(self, fake_container):
        await create_affair(fake_container, title="提交季度安全审计报告", remark="内含报告二字")
        await create_affair(fake_container, title="无关事务", actor=user("creator-1"))
        await fake_container.bus.drain()
        await fake_container.fts_indexer.flush_now()

        hit_title = ok(
            await invoke(fake_container, "affair.query", {"keyword": "季度"}, user("fts-reader"))
        )
        assert hit_title["total"] == 1
        assert hit_title["items"][0]["title"] == "提交季度安全审计报告"

        # bigram 保证任意连续两字可命中
        hit_sub = ok(
            await invoke(fake_container, "affair.query", {"keyword": "审计"}, user("fts-reader"))
        )
        assert hit_sub["total"] == 1

    async def test_update_reindexes_and_delete_removes(self, fake_container):
        data = await create_affair(fake_container, title="改名前标题")
        await fake_container.bus.drain()
        await fake_container.fts_indexer.flush_now()
        assert (await fake_container.fts_indexer.search("改名前"))

        ok(
            await invoke(
                fake_container,
                "affair.update",
                {"id": data["id"], "title": "改名后标题"},
                user("fts-editor"),
            )
        )
        await fake_container.bus.drain()
        await fake_container.fts_indexer.flush_now()
        assert not (await fake_container.fts_indexer.search("改名前"))
        assert await fake_container.fts_indexer.search("改名后")

        await invoke(fake_container, "affair.delete", {"ids": [data["id"]]}, user("fts-editor"))
        await fake_container.bus.drain()
        await fake_container.fts_indexer.flush_now()
        assert not (await fake_container.fts_indexer.search("改名后"))

    async def test_search_includes_archived_with_badge(self, fake_container):
        data = await create_affair(fake_container, title="归档件检索测试")
        await fake_container.bus.drain()
        await fake_container.fts_indexer.flush_now()
        ok(await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True}, user("archiver")))
        await fake_container.bus.drain()
        await fake_container.fts_indexer.flush_now()

        # 归档数据检索可命中，且带状态徽标字段（FR-T-08：结果含归档但显式标注）
        result = ok(
            await invoke(fake_container, "affair.query", {"keyword": "归档件"}, user("fts-reader"))
        )
        assert result["total"] == 1
        assert result["items"][0]["status"] == "archived"

    async def test_index_failure_does_not_break_write(self, fake_container):
        """主写入流程不因索引失败回滚：建一条后直接炸掉 FTS 表再更新标题。"""
        data = await create_affair(fake_container, title="索引失败容错")
        async with fake_container.database.session() as session:
            await session.execute(text("DROP TABLE affairs_fts"))
            await session.commit()
        env = await invoke(
            fake_container,
            "affair.update",
            {"id": data["id"], "title": "改标题不受索引影响"},
            user("fts-editor"),
        )
        assert env.ok, "索引异常只能记 WARN，不得回滚主流程"


# ================================================================ FR-T-09 聚合（工具契约 §5）
@pytest.mark.asyncio
class TestStats:
    async def test_stats_shape(self, fake_container):
        clock = fake_container.clock
        await create_affair(fake_container, title="工作事务A", category="工作", level="A")
        data2 = await create_affair(fake_container, title="工作事务B", category="工作", level="B")
        ok(await invoke(fake_container, "affair.set_done", {"id": data2["id"], "done": True}, user("stat-user")))

        stats = ok(await invoke(fake_container, "affair.stats", {"days": 30}, user("stat-user")))
        assert stats["category_distribution"].get("工作") == 1  # 只剩 pending+active
        assert stats["level_completion"]["B"]["done"] == 1
        assert stats["completion_trend"], "完成趋势按日归档计数"
        assert isinstance(stats["overdue_top5"], list)
        assert "weekly_heatmap" in stats
