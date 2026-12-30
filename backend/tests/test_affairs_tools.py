"""affair.* 网关契约：权限矩阵 / 幂等 / AI 行为约束 / 查询排序（模块规格 §5）。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from core import timeutil
from tests.conftest import ai, failed, invoke, ok, user


@pytest.mark.asyncio
class TestPermissions:
    async def test_manifest_registers_ten_affair_tools(self, container):
        manifest = await invoke(container, "system.echo", {"message": "noop"})
        # 直接查注册表更可靠
        from gateway import registry

        names = [t.name for t in registry.all_tools() if t.name.startswith("affair.")]
        assert sorted(names) == [
            "affair.create",
            "affair.delete",
            # M5 / FR-T-10
            "affair.pin",
            "affair.query",
            "affair.reorder",
            "affair.restore",
            "affair.set_done",
            "affair.stats",
            # v1.0 P4：清单明细（前端勾选要拿 id，否则只能整清单重建）
            "affair.subtasks",
            "affair.update",
        ]

    async def test_restore_denied_for_ai(self, container):
        env = await invoke(container, "affair.restore", {"ids": ["0" * 26]}, ai())
        assert failed(env) == "PERMISSION_DENIED"

    async def test_ai_hard_delete_denied_data_survives(self, fake_container):
        data = ok(await invoke(fake_container, "affair.create", {"title": "AI 硬删目标"}, user("perm-1")))
        env = await invoke(
            fake_container,
            "affair.delete",
            {"ids": [data["id"]], "hard": True, "reason": "清理"},
            ai(),
        )
        assert failed(env) == "PERMISSION_DENIED"
        still = ok(await invoke(fake_container, "affair.query", {}, user("perm-1")))
        assert any(i["id"] == data["id"] for i in still["items"]), "数据仍在"

    async def test_ai_soft_delete_requires_reason(self, fake_container):
        data = ok(await invoke(fake_container, "affair.create", {"title": "AI 软删目标"}, user("perm-2")))
        env = await invoke(fake_container, "affair.delete", {"ids": [data["id"]]}, ai())
        assert failed(env) == "VALIDATION_FAILED"
        env2 = await invoke(
            fake_container, "affair.delete", {"ids": [data["id"]], "reason": "无效事务"}, ai()
        )
        assert env2.ok

    async def test_ai_source_marker(self, fake_container):
        data = ok(await invoke(fake_container, "affair.create", {"title": "AI 建"}, ai("agent-x")))
        assert data["source"] == "ai"

    async def test_ai_editing_manual_data_flagged(self, fake_container):
        data = ok(await invoke(fake_container, "affair.create", {"title": "人建"}, user("perm-3")))
        env = await invoke(
            fake_container, "affair.update", {"id": data["id"], "remark": "AI 补充"}, ai()
        )
        assert env.ok
        assert any("非 AI 创建" in w for w in env.meta.warnings), "高亮标注进响应"
        # 审计留痕：AI 对 affair.update 的调用可被事后追踪
        audit = ok(await invoke(fake_container, "system.audit.query", {"tool": "affair.update"}, user("auditor")))
        assert audit["count"] >= 1


@pytest.mark.asyncio
class TestGatewayContract:
    async def test_idempotent_create(self, fake_container):
        rid = "req-m1-idem-001"
        env1 = await invoke(fake_container, "affair.create", {"title": "幂等验证"}, user("idem"), request_id=rid)
        env2 = await invoke(fake_container, "affair.create", {"title": "幂等验证"}, user("idem"), request_id=rid)
        assert env1.ok and env2.ok
        assert env2.meta.idempotent_hit is True
        assert env2.data["id"] == env1.data["id"]
        rows = ok(await invoke(fake_container, "affair.query", {"status": ["active", "pending"]}, user("idem-reader")))
        assert rows["total"] == 1, "库中仅一条"

    async def test_envelope_shape(self, fake_container):
        env = await invoke(fake_container, "affair.create", {"title": "信封结构"}, user("env-user"))
        assert env.request_id and env.trace_id
        assert env.meta.elapsed_ms >= 0

    async def test_failed_calls_audited(self, fake_container):
        env = await invoke(
            fake_container,
            "affair.update",
            {"id": "0" * 26, "remark": "不存在的"},
            user("audit-user"),
        )
        assert failed(env) == "NOT_FOUND"
        audit = ok(await invoke(fake_container, "system.audit.query", {"result_code": "NOT_FOUND"}, user("auditor")))
        assert audit["count"] >= 1


@pytest.mark.asyncio
class TestQueryContract:
    async def _seed(self, container) -> None:
        clock = container.clock
        base = {
            "tags": ["安全"],
            "remark": "批量种子",
        }
        await invoke(container, "affair.create", {**base, "title": "A 级紧急", "level": "A", "category": "工作",
                       "start_at": timeutil.to_iso(clock.now_utc()),
                       "end_at": timeutil.to_iso(clock.now_utc() + timedelta(hours=2))}, user("seeder"))
        await invoke(container, "affair.create", {**base, "title": "D 级远期", "level": "D", "category": "生活",
                       "start_at": timeutil.to_iso(clock.now_utc()),
                       "end_at": timeutil.to_iso(clock.now_utc() + timedelta(days=30))}, user("seeder"))
        pinned = ok(await invoke(container, "affair.create", {**base, "title": "置顶的 D 级", "level": "D", "category": "杂项",
                       "start_at": timeutil.to_iso(clock.now_utc()),
                       "end_at": timeutil.to_iso(clock.now_utc() + timedelta(days=15))}, user("seeder")))
        await invoke(container, "affair.update", {"id": pinned["id"], "pinned": True}, user("seeder"))

    async def test_rank_order_pinned_first_then_urgency(self, container):
        await self._seed(container)
        result = ok(await invoke(container, "affair.query", {"order_by": "rank_score"}, user("rank-reader")))
        titles = [i["title"] for i in result["items"]]
        assert titles[0] == "置顶的 D 级", "置顶独立于排序区最前"
        assert titles[1] == "A 级紧急"
        assert titles[2] == "D 级远期"

    async def test_filters(self, container):
        await self._seed(container)
        by_level = ok(await invoke(container, "affair.query", {"levels": ["A"]}, user("filter-1")))
        assert by_level["total"] == 1 and by_level["items"][0]["level"] == "A"

        by_cat = ok(await invoke(container, "affair.query", {"categories": ["工作"]}, user("filter-2")))
        assert by_cat["total"] == 1

        by_tag = ok(await invoke(container, "affair.query", {"tags": ["安全"]}, user("filter-3")))
        assert by_tag["total"] == 3

    async def test_default_status_excludes_archived(self, fake_container):
        d1 = ok(await invoke(fake_container, "affair.create", {"title": "做不完的"}, user("def-1")))
        await invoke(fake_container, "affair.set_done", {"id": d1["id"], "done": True}, user("def-1"))
        ok(await invoke(fake_container, "affair.create", {"title": "进行中的"}, user("def-1")))

        default = ok(await invoke(fake_container, "affair.query", {}, user("def-reader")))
        assert all(i["status"] in ("pending", "active") for i in default["items"])
        assert default["total"] == 1

    async def test_hours_left_and_subtasks_fields(self, fake_container):
        d = ok(await invoke(
            fake_container,
            "affair.create",
            {"title": "带子项", "subtasks": [{"title": "x"}, {"title": "y", "is_done": True}]},
            user("view-1"),
        ))
        rows = ok(await invoke(fake_container, "affair.query", {"limit": 1}, user("view-reader")))
        item = next(i for i in rows["items"] if i["id"] == d["id"])
        assert 0 < item["hours_left"] <= 24
        assert item["subtasks"] == {"total": 2, "done": 1}
        assert item["note_count"] == 0  # M4 占位
        assert item["tags"] == []
