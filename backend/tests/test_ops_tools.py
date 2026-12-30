"""ops.* 工具与运维接口测试（FR-OPS-02 / FR-T-09 数据源）。

关注点：
    · 指标结构稳定（前端看板依赖字段名）；
    · 缓存命中与失效可观测（「1 秒内更新」的前提）；
    · 快捷键接口是唯一真源，前端不再自建 keymap。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from ops import metrics as ops_metrics
from tests.conftest import invoke, ok


@pytest.mark.asyncio
async def test_metrics_snapshot_shape(container):
    await invoke(container, "affair.create", {"title": "指标用事务"})
    data = ok(await invoke(container, "ops.metrics.get", {"use_cache": False}))

    assert set(data) >= {
        "requests", "ai", "affairs", "storage", "alerts",
        "window_hours", "generated_at", "cached",
    }
    assert data["requests"]["total"] >= 1
    assert data["affairs"]["active"] >= 1
    assert isinstance(data["alerts"], list)
    assert data["storage"]["db_bytes"] >= 0


@pytest.mark.asyncio
async def test_metrics_cache_hit_and_invalidate(container):
    ops_metrics.invalidate_cache()
    first = ok(await invoke(container, "ops.metrics.get", {}))
    assert first["cached"] is False

    second = ok(await invoke(container, "ops.metrics.get", {}))
    assert second["cached"] is True
    assert "cache_age_sec" in second

    ops_metrics.invalidate_cache()
    third = ok(await invoke(container, "ops.metrics.get", {}))
    assert third["cached"] is False


@pytest.mark.asyncio
async def test_metrics_tracks_errors(container):
    """失败调用要计入错误率 —— 否则「出问题能查」是空话。"""
    env = await invoke(container, "affair.set_done", {"id": "0" * 26})
    assert env.ok is False

    data = ok(await invoke(container, "ops.metrics.get", {"use_cache": False}))
    assert data["requests"]["errors"] >= 1
    assert data["requests"]["error_rate"] > 0


@pytest.mark.asyncio
async def test_quick_input_tool(container):
    data = ok(await invoke(container, "ops.parse.quick_input", {"text": "明天下午3点 交报告 A级 工作 #安全"}))
    assert data["title"] == "交报告"
    assert data["level"] == "A"
    assert data["category"] == "工作"
    assert data["tags"] == ["安全"]
    assert data["start_at"] and data["start_at"].endswith("+08:00")


@pytest.mark.asyncio
async def test_shortcuts_endpoint(client: AsyncClient):
    resp = await client.get("/api/v1/ops/shortcuts")
    assert resp.status_code == 200
    body = resp.json()
    assert body["sequence_timeout_ms"] == 1000
    ids = {s["id"] for s in body["shortcuts"]}
    assert {"command_palette", "help", "escape"} <= ids


@pytest.mark.asyncio
async def test_ops_status_endpoint(client: AsyncClient):
    resp = await client.get("/api/v1/ops/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["backup_enabled"] is True
    assert body["backup_retention"] >= 1
    assert "db_bytes" in body
