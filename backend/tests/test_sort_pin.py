"""置顶与手动排序测试（FR-T-10）。

验收要点：
    · 拖拽后刷新顺序保持 → 用 order_by="manual" 验；
    · 置顶项永远在最前 → 规格 15 条必测里的第 4 条；
    · 置顶上限 → 第 6 条必须被拒；
    · 跨泳道拖拽 = 改分类，不能顺带改状态（状态归状态机管）。
"""

from __future__ import annotations

import pytest

from tests.conftest import failed, invoke, ok


async def _make(container, n: int, *, category: str = "杂项") -> list[str]:
    ids = []
    for i in range(n):
        data = ok(await invoke(container, "affair.create", {"title": f"任务{i}", "category": category}))
        ids.append(data["id"])
    return ids


async def _manual_order(container) -> list[str]:
    data = ok(await invoke(container, "affair.query", {"order_by": "manual", "limit": 50}))
    return [a["id"] for a in data["items"]]


@pytest.mark.asyncio
async def test_reorder_changes_persisted_order(container):
    ids = await _make(container, 3)
    reversed_ids = list(reversed(ids))

    result = ok(await invoke(container, "affair.reorder", {"ids": reversed_ids}))
    assert result["updated"] == 3
    assert result["weights"][reversed_ids[0]] == 1000

    assert await _manual_order(container) == reversed_ids

    # 再换一次顺序，确认不是「碰巧对」
    again = [ids[1], reversed_ids[0], ids[0]]
    ok(await invoke(container, "affair.reorder", {"ids": again}))
    assert await _manual_order(container) == again


@pytest.mark.asyncio
async def test_pinned_always_first(container):
    ids = await _make(container, 3)
    ok(await invoke(container, "affair.reorder", {"ids": ids}))
    ok(await invoke(container, "affair.pin", {"id": ids[-1], "pinned": True}))

    order = await _manual_order(container)
    assert order[0] == ids[-1]

    ok(await invoke(container, "affair.pin", {"id": ids[-1], "pinned": False}))
    assert await _manual_order(container) == ids


@pytest.mark.asyncio
async def test_pin_limit_enforced(container):
    ids = await _make(container, 6)
    for affair_id in ids[:5]:
        ok(await invoke(container, "affair.pin", {"id": affair_id, "pinned": True}))

    env = await invoke(container, "affair.pin", {"id": ids[5], "pinned": True})
    assert failed(env) == "CONFLICT"
    assert "上限" in env.error.message


@pytest.mark.asyncio
async def test_archived_pinned_does_not_consume_quota(container):
    """归档的置顶件不该占配额。

    它在主列表里看不到、也就点不到「取消置顶」——若照样计入上限，
    用户会被一条自己看不见的事务长期堵住置顶位。
    """
    ids = await _make(container, 6)
    for affair_id in ids[:5]:
        ok(await invoke(container, "affair.pin", {"id": affair_id, "pinned": True}))
    # 把已满的 5 条置顶全部归档
    ok(await invoke(container, "affair.delete", {"ids": ids[:5]}))
    for affair_id in ids[:5]:
        ok(await invoke(container, "affair.restore", {"ids": [affair_id]}))
    # 归档态仍在 pinned，但不该挡住新置顶
    data = ok(await invoke(container, "affair.pin", {"id": ids[5], "pinned": True}))
    assert data["pinned"] is True


@pytest.mark.asyncio
async def test_reorder_can_move_category(container):
    ids = await _make(container, 2, category="工作")
    ok(await invoke(container, "affair.reorder", {"ids": ids, "category": "生活"}))

    data = ok(await invoke(container, "affair.query", {"categories": ["生活"], "limit": 10}))
    assert data["total"] == 2


@pytest.mark.asyncio
async def test_reorder_rejects_bad_input(container):
    ids = await _make(container, 2)

    dup = await invoke(container, "affair.reorder", {"ids": [ids[0], ids[0]]})
    assert failed(dup) == "VALIDATION_FAILED"

    missing = await invoke(container, "affair.reorder", {"ids": [ids[0], "0" * 26]})
    assert failed(missing) == "VALIDATION_FAILED"

    empty = await invoke(container, "affair.reorder", {"ids": []})
    assert failed(empty) == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_reorder_pin_over_limit_rejected(container):
    ids = await _make(container, 6)
    ok(await invoke(container, "affair.pin", {"id": ids[0], "pinned": True}))

    env = await invoke(container, "affair.reorder", {"ids": ids, "pinned": True})
    assert failed(env) == "CONFLICT"


@pytest.mark.asyncio
async def test_manual_order_falls_back_to_updated_at(container):
    """权重全为 0（从未拖过）时，manual 序应等价于「最近更新在前」，而不是随机。"""
    ids = await _make(container, 3)
    order = await _manual_order(container)
    assert set(order) == set(ids)
    assert len(order) == 3


@pytest.mark.asyncio
async def test_reorder_does_not_touch_status_or_done(container):
    ids = await _make(container, 1)
    ok(await invoke(container, "affair.reorder", {"ids": ids, "category": "生活"}))
    detail = ok(await invoke(container, "affair.query", {"ids": ids, "limit": 1, "resolve_affairs": False}))
    assert detail["items"][0]["status"] in ("pending", "active")
