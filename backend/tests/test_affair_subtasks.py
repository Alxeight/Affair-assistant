"""子任务清单明细与「清单编辑」闭环（v1.0 P4）。

前端要做的事：列出清单 → 勾一项 / 加一条 / 删一条 → 保存。
后端只提供两件事：读明细（affair.subtasks）+ 整体替换（affair.update.set_subtasks）。
这组用例确认这两件事真的能拼成闭环，且进度跟着变。
"""

from __future__ import annotations

import pytest

from tests.conftest import invoke, ok


@pytest.mark.asyncio
async def test_subtasks_detail_returns_ids_for_editing(container):
    created = ok(
        await invoke(
            container,
            "affair.create",
            {
                "title": "上线准备",
                "subtasks": [
                    {"title": "写部署文档", "sort_order": 1},
                    {"title": "备份数据库", "sort_order": 2},
                    {"title": "灰度放量", "sort_order": 3, "is_done": True},
                ],
            },
        )
    )
    aid = created["id"]

    detail = ok(await invoke(container, "affair.subtasks", {"id": aid}))
    assert detail["total"] == 3
    assert detail["done"] == 1
    assert detail["progress"] == 33
    titles = [it["title"] for it in detail["items"]]
    assert titles == ["写部署文档", "备份数据库", "灰度放量"]     # 按 sort_order
    # 每条都要有 26 位 id —— 没有 id 前端就只能整体重建，改一项等于删全部
    assert all(len(it["id"]) == 26 for it in detail["items"])
    assert all(set(it) >= {"id", "title", "is_done", "sort_order", "status"} for it in detail["items"])


@pytest.mark.asyncio
async def test_edit_checklist_round_trip(container):
    created = ok(
        await invoke(
            container,
            "affair.create",
            {"title": "整理房间", "subtasks": [{"title": "扫地"}, {"title": "擦桌子"}]},
        )
    )
    aid = created["id"]
    items = ok(await invoke(container, "affair.subtasks", {"id": aid}))["items"]

    # 勾掉第一项、删掉第二项、新增一项，一次保存
    payload = [
        {"id": items[0]["id"], "title": items[0]["title"], "is_done": True, "sort_order": 0},
        {"title": "洗衣服", "sort_order": 1},
    ]
    updated = ok(
        await invoke(container, "affair.update", {"id": aid, "set_subtasks": payload})
    )
    assert updated["progress"] == 50      # 2 条完成 1 条

    detail = ok(await invoke(container, "affair.subtasks", {"id": aid}))
    assert [it["title"] for it in detail["items"]] == ["扫地", "洗衣服"]
    assert detail["items"][0]["is_done"] is True

    # 全勾完 → 100%
    all_done = [
        {"id": it["id"], "title": it["title"], "is_done": True, "sort_order": i}
        for i, it in enumerate(detail["items"])
    ]
    ok(await invoke(container, "affair.update", {"id": aid, "set_subtasks": all_done}))
    assert ok(await invoke(container, "affair.subtasks", {"id": aid}))["progress"] == 100


@pytest.mark.asyncio
async def test_subtasks_of_other_user_is_not_found(container):
    """越权与不存在必须返回同一个错误，否则成了探测别人事务的 oracle。"""
    from tests.conftest import user

    created = ok(await invoke(container, "affair.create", {"title": "我的事"}))
    aid = created["id"]

    env = await invoke(
        container, "affair.subtasks", {"id": aid}, user("x"),
        owner_id="01OTHERTENANT00000000000000",
    )
    assert env.ok is False
    assert env.error.code in ("NOT_FOUND", "AFFAIR_NOT_FOUND"), env.error.code
