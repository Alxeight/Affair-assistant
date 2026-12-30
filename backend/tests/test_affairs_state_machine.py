"""FR-T-01 状态机：7 条迁移路径表驱动全覆盖 + is_done 双向同步 + 双保险归档。

验收口径（规格 §3.1.4）：
- 关闭后台任务（fake_container 不启动 scheduler 的自动循环），仅靠查询即完成归档纠正；
- 注入假时钟跨过 end_at 后第一次读取即已归档；
- 已归档且过期的事务尝试恢复激活必须被拒绝。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, text

from core import timeutil
from tests.conftest import ai, failed, invoke, ok, user

from affairs.models import Reminder


async def create_affair(container, **overrides) -> dict:
    params = {
        "title": "提交季度安全审计报告",
        "level": "A",
        "category": "工作",
        "tags": ["安全", "季度"],
    }
    params.update(overrides)
    return ok(await invoke(container, "affair.create", params))


async def pending_reminders(container, affair_id: str) -> int:
    async with container.database.session() as session:
        rows = (
            await session.execute(
                select(Reminder).where(
                    Reminder.affair_id == affair_id, Reminder.status == "pending"
                )
            )
        ).scalars().all()
        return len(rows)


@pytest.mark.asyncio
class TestStateMachine:
    async def test_path1_create_future_starts_pending(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            start_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=2)),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=26)),
        )
        assert data["status"] == "pending"
        assert data["is_done"] is False
        assert data["archive_reason"] is None

    async def test_path2_create_now_starts_active(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            start_at=timeutil.to_iso(clock.now_utc()),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=24)),
        )
        assert data["status"] == "active"

    async def test_path3_pending_activates_on_read(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            start_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=2)),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=26)),
        )
        assert data["status"] == "pending"

        clock.advance(hours=3)  # 跨过 start_at，无后台任务参与
        result = ok(await invoke(fake_container, "affair.query", {"status": ["active"]}))
        assert any(i["id"] == data["id"] and i["status"] == "active" for i in result["items"])

    async def test_path4_done_archives(self, fake_container):
        data = await create_affair(fake_container)
        before = await pending_reminders(fake_container, data["id"])
        assert before > 0

        done = ok(
            await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True})
        )
        assert done["status"] == "archived"
        assert done["is_done"] is True
        assert done["archive_reason"] == "done"          # 手动完成 ≠ 过期
        assert done["archived_at"] is not None
        assert await pending_reminders(fake_container, data["id"]) == 0  # 提醒取消

        # 幂等：重复勾选不重复迁移
        again = ok(await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True}))
        assert again["status"] == "archived"

    async def test_path5_archived_reactivates_if_not_expired(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=48)),
        )
        await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True})
        back = ok(await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": False}))
        assert back["status"] == "active"
        assert back["is_done"] is False
        assert back["archive_reason"] is None

    async def test_path6_expired_reactivation_refused(self, fake_container):
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            start_at=timeutil.to_iso(clock.now_utc()),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=2)),
        )
        await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True})
        clock.advance(hours=3)  # 已过期

        env = await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": False})
        assert failed(env) == "VALIDATION_FAILED"
        assert "结束时间" in env.error.message

    async def test_path7_soft_delete_cascades(self, fake_container):
        data = await create_affair(
            fake_container,
            subtasks=[{"title": "收集材料"}, {"title": "写正文"}],
        )
        env = await invoke(
            fake_container,
            "affair.delete",
            {"ids": [data["id"]], "reason": "测试软删"},
        )
        assert env.ok
        assert env.data["deleted"] == [data["id"]]

        # 回收站可见；子事务级联软删；默认查询不可见
        trash = ok(await invoke(fake_container, "affair.query", {"status": ["deleted"]}))
        assert any(i["id"] == data["id"] for i in trash["items"])
        normal = ok(await invoke(fake_container, "affair.query", {}))
        assert all(i["id"] != data["id"] for i in normal["items"])
        async with fake_container.database.session() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT status FROM subtasks WHERE affair_id = :a"
                    ),
                    {"a": data["id"]},
                )
            ).scalars().all()
            assert rows and all(r == "deleted" for r in rows)

    async def test_path8_restore_returns_to_archived(self, fake_container):
        data = await create_affair(fake_container)
        await invoke(fake_container, "affair.delete", {"ids": [data["id"]]})

        env_ai = await invoke(
            fake_container, "affair.restore", {"ids": [data["id"]]}, ai()
        )
        assert failed(env_ai) == "PERMISSION_DENIED"  # 仅 user

        restored = ok(await invoke(fake_container, "affair.restore", {"ids": [data["id"]]}, user()))
        assert restored["restored"] == [data["id"]]
        view = ok(await invoke(fake_container, "affair.query", {"status": ["archived"]}))
        assert any(i["id"] == data["id"] and i["status"] == "archived" for i in view["items"])


@pytest.mark.asyncio
class TestDualInsuranceArchive:
    async def _seed_200(self, container) -> tuple[int, int]:
        """直插 200 条（绕过网关限流）：100 条已过期 / 100 条未过期。"""
        from core import ids
        from affairs.models import Affair

        now = container.clock.now_utc()
        expired = alive = 0
        async with container.database.session() as session:
            for i in range(200):
                end = now + timedelta(hours=(-200 + i) if i < 100 else (i + 1))
                status = "active"
                session.add(
                    Affair(
                        id=ids.new_id(),
                        title=f"批量事务 {i:03d}",
                        level="C",
                        category="杂项",
                        start_at=timeutil.to_iso(now - timedelta(hours=10)),
                        end_at=timeutil.to_iso(end),
                        status=status,
                        created_at=timeutil.to_iso(now),
                        updated_at=timeutil.to_iso(now),
                    )
                )
                if i < 100:
                    expired += 1
                else:
                    alive += 1
            await session.commit()
        return expired, alive

    async def test_lazy_archive_200_rows_accuracy(self, fake_container):
        expired, alive = await self._seed_200(fake_container)
        result = ok(
            await invoke(
                fake_container,
                "affair.query",
                {"status": ["active"], "limit": 200},
                user("bulk-reader"),
            )
        )
        assert result["total"] == alive  # 过期件已全部归档，不在 active 里

        archived = ok(
            await invoke(
                fake_container,
                "affair.query",
                {"status": ["archived"], "limit": 200},
                user("bulk-reader-2"),
            )
        )
        assert archived["total"] == expired
        for item in archived["items"]:
            assert item["archive_reason"] == "expired"
            assert item["is_done"] is False   # 到期归档不代表完成（§3.1.2）

    async def test_first_read_after_deadline_is_archived(self, fake_container):
        """隔一周才打开应用：第一次读取即自动修正（规格 §3.1.3 设计理由）。"""
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            start_at=timeutil.to_iso(clock.now_utc()),
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=1)),
        )
        clock.advance(hours=7 * 24)  # 应用一周没开

        # 唯一一次读取，无任何后台任务
        result = ok(
            await invoke(fake_container, "affair.query", {"status": ["archived"]}, user("week-reader"))
        )
        assert any(i["id"] == data["id"] and i["archive_reason"] == "expired" for i in result["items"])

    async def test_lazy_archive_publishes_bulk_event(self, fake_container):
        await self._seed_200(fake_container)
        ok(await invoke(fake_container, "affair.query", {}, user("event-reader")))
        await fake_container.bus.flush_pending()
        events = await fake_container.bus.recent(limit=50, event="affair.archived.bulk")
        assert events, "惰性归档必须发布批量事件（合并，避免事件风暴）"
        assert len(events[0]["payload"]["ids"]) == 100


@pytest.mark.asyncio
class TestIsDoneSync:
    async def test_sync_rules_all_paths(self, fake_container):
        """§3.1.2 三条规则的组合路径。"""
        clock = fake_container.clock
        data = await create_affair(
            fake_container,
            end_at=timeutil.to_iso(clock.now_utc() + timedelta(hours=48)),
        )
        # 规则1：done=true ⇒ archived + reason=done
        d1 = ok(await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": True}))
        assert (d1["is_done"], d1["status"], d1["archive_reason"]) == (True, "archived", "done")
        # 规则3：status=active ⇒ done=false
        d2 = ok(await invoke(fake_container, "affair.set_done", {"id": data["id"], "done": False}))
        assert (d2["is_done"], d2["status"]) == (False, "active")
        # 规则4：到期归档 ⇒ done 保持 false + reason=expired
        clock.advance(hours=49)
        ok(await invoke(fake_container, "affair.query", {}, user("sync-reader")))
        d3 = ok(await invoke(
            fake_container, "affair.query", {"status": ["archived"]}, user("sync-reader-2")
        ))
        mine = next(i for i in d3["items"] if i["id"] == data["id"])
        assert (mine["is_done"], mine["archive_reason"]) == (False, "expired")


@pytest.mark.asyncio
class TestValidation:
    async def test_end_before_start_rejected(self, container):
        env = await invoke(
            container,
            "affair.create",
            {"title": "时间倒置", "start_at": "2026-11-05T12:00:00+08:00",
             "end_at": "2026-11-05T10:00:00+08:00"},
        )
        assert failed(env) == "VALIDATION_FAILED"

    async def test_span_over_366_days_rejected(self, container):
        env = await invoke(
            container,
            "affair.create",
            {"title": "跨两年", "start_at": "2026-01-01T00:00:00+08:00",
             "end_at": "2028-01-01T00:00:00+08:00"},
        )
        assert failed(env) == "VALIDATION_FAILED"
        assert "跨度" in env.error.message

    async def test_same_day_same_title_warns_not_rejects(self, container):
        await invoke(container, "affair.create", {"title": "写周报", "start_at": "2026-11-05T09:00:00+08:00"})
        env = await invoke(
            container, "affair.create", {"title": "写周报", "start_at": "2026-11-05T15:00:00+08:00"}, user("dup-user")
        )
        assert env.ok  # 告警不拒绝
        assert any("同名" in w for w in env.meta.warnings)

    async def test_default_duration_applied(self, container):
        data = await create_affair(container)
        assert data["end_at"] > data["start_at"]  # 默认跨度 24h

    async def test_plus8_timezone_normalized(self, container):
        data = await create_affair(
            container, start_at="2026-11-06T02:00:00+08:00", end_at="2026-11-07T02:00:00+08:00"
        )
        assert data["start_at"] == "2026-11-05T18:00:00.000000+00:00"
