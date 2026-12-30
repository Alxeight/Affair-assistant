"""M3 开工前补丁的回归测试（B1 / B2 / B3 / B5）。

每个用例对应台账里的一条缺口，写清「修好之后什么必须成立」，
避免以后有人把分类过滤或值级脱敏当成多余代码删掉。
"""

from __future__ import annotations

import pytest

from core import logging as applog
from core import timeutil
from gateway import registry
from gateway.schemas import ErrorCode

from mcp_bridge import mapping as mcp_mapping

from tests.conftest import ai, failed, invoke, ok, user


async def create_affair(container, **overrides) -> dict:
    params: dict = {"title": "补丁用例事务"}
    params.update(overrides)
    return ok(await invoke(container, "affair.create", params))


# ============================================================ B1 ids 精确查询
@pytest.mark.asyncio
class TestQueryByIds:
    async def test_ids_returns_exact_set(self, fake_container) -> None:
        a = await create_affair(fake_container, title="甲")
        b = await create_affair(fake_container, title="乙")
        c = await create_affair(fake_container, title="丙")

        data = ok(
            await invoke(fake_container, "affair.query", {"ids": [a["id"], c["id"]]})
        )
        assert data["total"] == 2
        assert {item["id"] for item in data["items"]} == {a["id"], c["id"]}
        assert b["id"] not in {item["id"] for item in data["items"]}

    async def test_ids_reaches_completed_and_archived(self, fake_container) -> None:
        """会议室绑定的往往是已完成/已归档的事，被状态过滤掉就等于「绑了看不见」。"""
        done = await create_affair(fake_container, title="已完成，但被绑定")
        ok(await invoke(fake_container, "affair.set_done", {"id": done["id"], "done": True}))

        data = ok(await invoke(fake_container, "affair.query", {"ids": [done["id"]]}))
        assert data["total"] == 1
        assert data["items"][0]["status"] == "archived"

    async def test_ids_not_limited_by_default_page_size(self, fake_container) -> None:
        """绑定 25 条就必须取回 25 条，不能被默认 limit=20 悄悄截断。"""
        created = [await create_affair(fake_container, title=f"批量-{i}") for i in range(25)]
        ids = [item["id"] for item in created]

        data = ok(await invoke(fake_container, "affair.query", {"ids": ids}))
        assert data["total"] == 25
        assert data["count"] == 25
        assert {item["id"] for item in data["items"]} == set(ids)

    async def test_ids_unknown_returns_empty(self, fake_container) -> None:
        await create_affair(fake_container, title="无关事务")
        data = ok(
            await invoke(
                fake_container, "affair.query", {"ids": ["01JABCDEFGHJKMNPQRSTVWXYZ0"]}
            )
        )
        assert data["total"] == 0
        assert data["items"] == []

    async def test_ids_combines_with_other_filters(self, fake_container) -> None:
        """ids 是 AND 语义的一部分，不是「只要命中 ids 就全放过」。"""
        a = await create_affair(fake_container, title="A 级", level="A")
        b = await create_affair(fake_container, title="B 级", level="B")
        data = ok(
            await invoke(
                fake_container, "affair.query", {"ids": [a["id"], b["id"]], "levels": ["A"]}
            )
        )
        assert [item["id"] for item in data["items"]] == [a["id"]]


# ================================================== B2/B3 调试工具与分类隔离
class TestDebugIsolation:
    def test_registry_is_split_into_two_categories(self) -> None:
        everything = registry.all_tools()
        business = registry.all_tools(include_debug=False)
        debug = registry.all_tools(category=registry.CATEGORY_DEBUG)

        assert len(everything) == len(business) + len(debug)
        assert all(t.category == registry.CATEGORY_DEBUG for t in debug)
        assert all(t.category == registry.CATEGORY_BUSINESS for t in business)
        assert {t.name for t in business} == {
            "affair.create", "affair.update", "affair.query",
            "affair.set_done", "affair.delete", "affair.restore", "affair.stats",
            # v1.0：子任务清单明细
            "affair.subtasks",
            # M5：拖拽置顶（FR-T-10）
            "affair.pin", "affair.reorder",
            "note.create", "note.update", "note.query",
            "note.delete", "note.restore", "note.template.list",
            # M5：运维层（FR-OPS-01~03）
            "ops.backup.create", "ops.backup.list", "ops.export.create",
            "ops.import.execute", "ops.metrics.get", "ops.parse.quick_input",
            "ops.shortcuts.list",
        }

    def test_debug_tools_are_user_only(self) -> None:
        for spec in registry.all_tools(category=registry.CATEGORY_DEBUG):
            assert spec.allowed_actors == frozenset({"user"}), f"{spec.name} 仍对非用户开放"

    def test_manifest_hides_debug_by_default(self) -> None:
        default_names = {item.name for item in registry.manifest()}
        assert all(not n.startswith(("demo.", "system.")) for n in default_names)

        full_names = {item.name for item in registry.manifest(include_debug=True)}
        assert {"demo.create", "system.echo"} <= full_names

    def test_exposed_tools_are_business_only(self) -> None:
        exposed = registry.exposed_tools(actor_type="ai")
        assert exposed, "AI 至少要能看到事务工具"
        assert all(t.category == registry.CATEGORY_BUSINESS for t in exposed)
        assert all("ai" in t.allowed_actors for t in exposed)
        assert "affair.restore" not in {t.name for t in exposed}  # 仅 user

    def test_mcp_and_registry_share_one_policy(self) -> None:
        """策略只能有一份：MCP 的前缀常量必须就是 registry 的那个对象/等值元组。"""
        assert tuple(mcp_mapping.DEFAULT_EXPOSED_PREFIXES) == tuple(
            registry.DEFAULT_EXPOSED_PREFIXES
        )
        specs = registry.all_tools()
        assert len(mcp_mapping.list_tools(specs, "ai")) == len(
            registry.exposed_tools(actor_type="ai")
        )

    async def test_ai_call_to_debug_tool_is_denied_but_user_ok(self, container) -> None:
        env = await invoke(container, "demo.create", {"title": "AI 尝试"}, ai())
        assert failed(env) == ErrorCode.PERMISSION_DENIED

        ok(await invoke(container, "demo.create", {"title": "用户创建"}, user()))


# ======================================================= B5 值级日志脱敏
class TestLogScrubbing:
    def test_secret_inside_plain_string_is_masked(self) -> None:
        masked = applog._redact(
            "error", "HTTP 401 Authorization: Bearer sk-abcdefghijklmnop123456"
        )
        assert "sk-abcdefghijklmnop123456" not in masked
        assert "***" in masked

    def test_nested_structures_are_scanned(self) -> None:
        payload = {
            "headers": {"X-Custom": "Bearer abcdefghijklmnopqrstuvwxyz"},
            "items": ["ok", "key=sk-1234567890abcdefghij"],
        }
        masked = applog._redact("body", payload)
        dumped = str(masked)
        assert "abcdefghijklmnopqrstuvwxyz" not in dumped
        assert "sk-1234567890abcdefghij" not in dumped
        assert "ok" in masked["items"]  # 正常值不该被误伤

    def test_assignment_style_key_is_masked(self) -> None:
        masked = applog._redact("msg", "api_key=AKIAABCDEFGHIJKLMNOP&x=1")
        assert "AKIAABCDEFGHIJKLMNOP" not in masked
        assert masked.startswith("api_key=***")

    def test_plain_sentence_survives(self) -> None:
        """脱敏不能过度：没有密钥特征的文本原样保留。"""
        text = "Bearer token 已过期，请重新登录"
        assert applog._redact("msg", text) == text

    def test_log_file_never_contains_raw_secret(self, tmp_path) -> None:
        applog.configure(level="INFO", log_format="json", log_dir=tmp_path, enabled=True)
        try:
            applog.get_logger("test.scrub").info(
                "provider.failed",
                error="HTTP 401 for key sk-abcdefghijklmnopqrst",
                body={"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz"},
            )
        finally:
            applog.configure(log_dir=None)

        files = list(tmp_path.glob("app-*.jsonl"))
        assert files, "日志文件应已落盘"
        written = "".join(p.read_text(encoding="utf-8") for p in files)
        assert "sk-abcdefghijklmnopqrst" not in written
        assert "Bearer abcdefghijklmnopqrstuvwxyz" not in written
        assert "provider.failed" in written
