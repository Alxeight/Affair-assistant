"""笔记 ⇄ 事务双向穿透（FR-N-04，本模块最高优先级验收）。

穿透五步法（规格 §3.4.4 验收用例）：
1. 创建事务 T，创建笔记 N 关联 T          → N 显示 T「进行中」
2. T 完成 → 归档                          → N 显示「已归档」，可跳转
3. 软删除 T                               → N 显示「回收站」，可跳转
4. 物理删除 T                             → N 显示「原事务已删除」+ 快照标题
5. 打开 N 本体                            → 内容完整无损，可编辑保存
"""

from __future__ import annotations

from tests.conftest import invoke, ok, user


async def _mk_affair(container, title: str) -> dict:
    return ok(await invoke(container, "affair.create", {"title": title, "level": "B"}, user()))


async def _note_detail(container, note_id: dict | str) -> dict:
    data = ok(await invoke(container, "note.query", {"ids": [note_id]}, user()))
    return data["items"][0]


async def test_penetration_five_steps(container) -> None:
    # ① 创建并关联
    affair = await _mk_affair(container, "提交季度安全审计报告")
    note = ok(await invoke(container, "note.create", {
        "title": "审计复盘", "content": "结论：导出接口字段缺失是主因",
        "related_affair_ids": [affair["id"]],
    }, user()))
    detail = await _note_detail(container, note["id"])
    rel = detail["related_affairs"][0]
    assert rel["affair_id"] == affair["id"]
    assert rel["exists"] is True
    assert rel["status"] in ("active", "pending")
    assert rel["title_snapshot"] == "提交季度安全审计报告"
    # 快照在链接行上落库
    from sqlalchemy import text
    async with container.database.session() as session:
        row = (await session.execute(text(
            "SELECT affair_title_snapshot, affair_status_snapshot "
            "FROM note_affair_links WHERE note_id = :nid"
        ), {"nid": note["id"]})).first()
    assert row[0] == "提交季度安全审计报告"

    # ② 完成 → 归档（事件驱动快照 + 实时校准双保险）
    ok(await invoke(container, "affair.set_done", {"id": affair["id"], "done": True}, user()))
    await container.bus.drain()
    detail = await _note_detail(container, note["id"])
    assert detail["related_affairs"][0]["status"] == "archived"

    # ③ 软删除
    ok(await invoke(container, "affair.delete", {"ids": [affair["id"]], "reason": "不需要了"}, user()))
    await container.bus.drain()
    detail = await _note_detail(container, note["id"])
    assert detail["related_affairs"][0]["status"] == "deleted"
    assert detail["related_affairs"][0]["exists"] is True  # 回收站仍存在

    # ④ 物理删除（仅 user；模拟清空回收站）
    ok(await invoke(container, "affair.delete", {"ids": [affair["id"]], "hard": True}, user()))
    await container.bus.drain()
    detail = await _note_detail(container, note["id"])
    rel = detail["related_affairs"][0]
    assert rel["exists"] is False                          # 「原事务已删除」
    assert rel["title_snapshot"] == "提交季度安全审计报告"  # 快照标题保留

    # ⑤ 本体完好，可正常编辑保存
    updated = ok(await invoke(container, "note.update", {
        "id": note["id"], "content": "结论：导出接口字段缺失是主因（已修复）",
    }, user()))
    assert updated["content"].endswith("（已修复）")

    # 链接行仍在（事务物理删除绝不级联删除链接）
    from sqlalchemy import text
    async with container.database.session() as session:
        n = (await session.execute(text(
            "SELECT count(*) FROM note_affair_links WHERE note_id = :nid"
        ), {"nid": note["id"]})).scalar_one()
    assert n == 1


async def test_hard_delete_event_marks_snapshot_gone(container) -> None:
    affair = await _mk_affair(container, "临时事项")
    note = ok(await invoke(container, "note.create", {
        "title": "关联笔记", "related_affair_ids": [affair["id"]],
    }, user()))
    ok(await invoke(container, "affair.delete", {"ids": [affair["id"]], "hard": True}, user()))
    await container.bus.drain()  # affair.deleted(hard) → 快照置 gone
    from sqlalchemy import text
    async with container.database.session() as session:
        row = (await session.execute(text(
            "SELECT affair_status_snapshot FROM note_affair_links WHERE note_id = :nid"
        ), {"nid": note["id"]})).first()
    assert row[0] == "gone"


async def test_affair_title_rename_syncs_snapshot(container) -> None:
    affair = await _mk_affair(container, "旧标题")
    note = ok(await invoke(container, "note.create", {
        "title": "跟随改名", "related_affair_ids": [affair["id"]],
    }, user()))
    ok(await invoke(container, "affair.update", {"id": affair["id"], "title": "新标题"}, user()))
    await container.bus.drain()  # affair.updated 携带 title → 快照同步
    from sqlalchemy import text
    async with container.database.session() as session:
        row = (await session.execute(text(
            "SELECT affair_title_snapshot FROM note_affair_links WHERE note_id = :nid"
        ), {"nid": note["id"]})).first()
    assert row[0] == "新标题"


async def test_affair_restore_updates_snapshot(container) -> None:
    affair = await _mk_affair(container, "恢复测试")
    note = ok(await invoke(container, "note.create", {
        "title": "恢复跟随", "related_affair_ids": [affair["id"]]},
        user(),
    ))
    ok(await invoke(container, "affair.delete", {"ids": [affair["id"]]}, user()))
    await container.bus.drain()
    ok(await invoke(container, "affair.restore", {"ids": [affair["id"]]}, user()))
    await container.bus.drain()
    detail = await _note_detail(container, note["id"])
    assert detail["related_affairs"][0]["status"] == "archived"  # core 契约：恢复回 archived


async def test_linking_nonexistent_affair_keeps_snapshot_placeholder(container) -> None:
    note = ok(await invoke(container, "note.create", {
        "title": "幽灵关联", "related_affair_ids": ["01JZZZZZZZZZZZZZZZZZZZZZZZ"],
    }, user()))
    detail = await _note_detail(container, note["id"])
    rel = detail["related_affairs"][0]
    assert rel["exists"] is False
    assert rel["status"] == "gone"


async def test_unlink_and_relink_via_update(container) -> None:
    a1 = await _mk_affair(container, "事务一")
    a2 = await _mk_affair(container, "事务二")
    note = ok(await invoke(container, "note.create", {
        "title": "链接操作", "related_affair_ids": [a1["id"], a2["id"]]},
        user(),
    ))
    updated = ok(await invoke(container, "note.update", {
        "id": note["id"], "related_affair_ids": [a2["id"]]},
        user(),
    ))
    ids = [r["affair_id"] for r in updated["related_affairs"]]
    assert ids == [a2["id"]]  # a1 解除链接，仅删链接行不删事务

    relinked = ok(await invoke(container, "note.update", {
        "id": note["id"], "related_affair_ids": [a1["id"], a2["id"]]},
        user(),
    ))
    assert len(relinked["related_affairs"]) == 2


async def test_forward_view_affair_note_count(container) -> None:
    """正向视图：affair 视图的 note_count 字段 M4 起真实计数（原占位 0）。"""
    affair = await _mk_affair(container, "被笔记引用的事务")
    ok(await invoke(container, "note.create", {
        "title": "笔记1", "related_affair_ids": [affair["id"]]},
        user(),
    ))
    ok(await invoke(container, "note.create", {
        "title": "笔记2", "related_affair_ids": [affair["id"]]},
        user(),
    ))
    # 单条视图
    single = ok(await invoke(container, "affair.query", {"ids": [affair["id"]]}, user()))
    assert single["items"][0]["note_count"] == 2
    # 列表视图（同一页批量）
    listing = ok(await invoke(container, "affair.query", {"limit": 50}, user()))
    target = next(a for a in listing["items"] if a["id"] == affair["id"])
    assert target["note_count"] == 2
