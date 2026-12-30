"""notes CRUD / 检索 / 任务清单写回 / 软删除恢复（FR-N-01 / FR-N-02 / FR-N-05）。"""

from __future__ import annotations

from tests.conftest import ai, failed, invoke, ok, user


# ---------------------------------------------------------------- markdown 纯函数
def test_word_count_chinese_and_english():
    from notes.markdown import word_count

    assert word_count("") == 0
    assert word_count("季度报告复盘") == 6          # 中文按字
    assert word_count("hello world") == 2           # 英文按词
    assert word_count("导出接口 export bug") == 6    # 混排各自计（4字+2词）


def test_excerpt_strips_markdown_syntax():
    from notes.markdown import excerpt

    md = "# 标题\n\n**加粗** 与 `code` 内容 [链接](https://x.cn)\n\n- [ ] 任务项"
    text = excerpt(md, 80)
    assert "标题" in text and "加粗" in text and "链接" in text
    assert "#" not in text and "**" not in text and "[" not in text


def test_toggle_task_writes_back_source():
    from notes.markdown import count_tasks, toggle_task

    md = "- [ ] 未完成\n- [x] 已完成\n  - [ ] 缩进项\n"
    assert count_tasks(md) == 3

    out, changed = toggle_task(md, 0)
    assert changed is True
    assert out.splitlines()[0] == "- [x] 未完成"      # 源码真实翻转
    assert out.splitlines()[1] == "- [x] 已完成"       # 其余不动

    out2, changed2 = toggle_task(md, 1, done=False)    # 指定目标状态
    assert changed2 is True
    assert out2.splitlines()[1] == "- [ ] 已完成"

    _, changed3 = toggle_task(md, 99)                   # 越界
    assert changed3 is False


# ---------------------------------------------------------------- CRUD
async def test_note_create_defaults_and_source_manual(container):
    data = ok(await invoke(container, "note.create", {
        "title": "Q3 安全审计复盘", "content": "# 复盘\n结论：导出接口字段缺失是主因",
        "category": "工作", "tags": ["安全", "审计"],
    }, user()))
    assert data["source"] == "manual"
    assert data["status"] == "active"
    assert data["pinned"] is False
    assert data["word_count"] > 0
    assert data["excerpt"].startswith("复盘")
    assert set(data["tags"]) == {"安全", "审计"}
    assert data["related_affairs"] == []

    # 标签字典与事务共用：同名 tag 即同一字典项
    from sqlalchemy import text
    async with container.database.session() as session:
        rows = (await session.execute(text(
            "SELECT count(*) FROM tags WHERE name IN ('安全','审计')"
        ))).scalar_one()
    assert rows == 2


async def test_note_create_ai_actor_marks_source_ai(container):
    data = ok(await invoke(container, "note.create", {"title": "AI 建议笔记"}, ai()))
    assert data["source"] == "ai"


async def test_note_update_replaces_tags_and_recomputes(container):
    data = ok(await invoke(container, "note.create", {
        "title": "笔记A", "content": "初始", "tags": ["t1"],
    }, user()))
    updated = ok(await invoke(container, "note.update", {
        "id": data["id"], "content": "改后内容", "tags": ["t2"], "pinned": True,
    }, user()))
    assert updated["tags"] == ["t2"]
    assert updated["pinned"] is True
    assert updated["word_count"] > 0
    assert updated["content"] == "改后内容"


async def test_note_manual_archive_and_back(container):
    data = ok(await invoke(container, "note.create", {"title": "归档测试"}, user()))
    # 手动归档（status=archived）：从主列表移出，但不同于删除
    ok(await invoke(container, "note.update", {"id": data["id"], "status": "archived"}, user()))
    main = ok(await invoke(container, "note.query", {}, user()))
    assert data["id"] not in [n["id"] for n in main["items"]]

    archived = ok(await invoke(container, "note.query", {"status": ["archived"]}, user()))
    assert data["id"] in [n["id"] for n in archived["items"]]

    back = ok(await invoke(container, "note.update", {"id": data["id"], "status": "active"}, user()))
    assert back["status"] == "active"


async def test_note_soft_delete_restore_and_recycle_isolation(container):
    data = ok(await invoke(container, "note.create", {"title": "回收站测试", "content": "内容"}, user()))
    nid = data["id"]

    res = ok(await invoke(container, "note.delete", {"ids": [nid], "reason": "写错了"}, user()))
    assert res["deleted"] == [nid]

    # 软删除：任何默认列表 / 检索结果都不可见（FR-N-05 验收）
    gone = ok(await invoke(container, "note.query", {}, user()))
    assert nid not in [n["id"] for n in gone["items"]]
    searched = ok(await invoke(container, "note.query", {"keyword": "回收站"}, user()))
    assert nid not in [n["id"] for n in searched["items"]]

    # 回收站视图可见
    bin_view = ok(await invoke(container, "note.query", {"status": ["deleted"]}, user()))
    assert nid in [n["id"] for n in bin_view["items"]]

    # 编辑被拒绝
    code = failed(await invoke(container, "note.update", {"id": nid, "title": "x"}, user()))
    assert code == "CONFLICT"

    # 恢复（仅 user）：回到归档区
    res2 = ok(await invoke(container, "note.restore", {"ids": [nid]}, user()))
    assert res2["restored"] == [nid]
    detail = ok(await invoke(container, "note.query", {"ids": [nid]}, user()))
    assert detail["items"][0]["status"] == "archived"


async def test_note_query_filters_sort_and_pinned(container):
    ok(await invoke(container, "note.create", {"title": "甲", "category": "工作", "tags": ["x"]}, user()))
    ok(await invoke(container, "note.create", {"title": "乙", "category": "生活"}, user()))
    pinned = ok(await invoke(container, "note.create", {"title": "丙", "pinned": True}, user()))

    # 置顶区独立：默认排序里 pinned 恒在最前
    main = ok(await invoke(container, "note.query", {}, user()))
    assert main["items"][0]["id"] == pinned["id"]

    cat = ok(await invoke(container, "note.query", {"categories": ["生活"]}, user()))
    assert [n["title"] for n in cat["items"]] == ["乙"]

    tag = ok(await invoke(container, "note.query", {"tags": ["x"]}, user()))
    assert [n["title"] for n in tag["items"]] == ["甲"]

    ok(await invoke(container, "note.create", {"title": "AI笔记"}, ai()))
    src = ok(await invoke(container, "note.query", {"source": ["ai"]}, user()))
    assert [n["title"] for n in src["items"]] == ["AI笔记"]

    title_asc = ok(await invoke(container, "note.query", {"order_by": "title", "order": "asc"}, user()))
    titles = [n["title"] for n in title_asc["items"]]
    assert titles == sorted(titles)


async def test_note_fts_search_title_content_and_tags(container):
    import asyncio

    ok(await invoke(container, "note.create", {
        "title": "部署手册", "content": "灰度发布流程详见附录", "tags": ["运维"],
    }, user()))
    ok(await invoke(container, "note.create", {"title": "买菜清单", "content": "白菜豆腐"}, user()))
    await container.bus.drain()
    await container.notes_fts_indexer.flush_now()

    by_title = ok(await invoke(container, "note.query", {"keyword": "部署"}, user()))
    assert [n["title"] for n in by_title["items"]] == ["部署手册"]

    by_content = ok(await invoke(container, "note.query", {"keyword": "灰度发布"}, user()))
    assert [n["title"] for n in by_content["items"]] == ["部署手册"]

    by_tag = ok(await invoke(container, "note.query", {"keyword": "运维"}, user()))
    assert [n["title"] for n in by_tag["items"]] == ["部署手册"]

    no_hit = ok(await invoke(container, "note.query", {"keyword": "不存在词"}, user()))
    assert no_hit["total"] == 0


async def test_note_max_related_affairs_rejected(container):
    affair = ok(await invoke(container, "affair.create", {"title": "T1"}, user()))
    ids = [affair["id"]] * 21  # 去重后 1 条，不触发；用 21 条不同假 ID
    fake = [f"01JAAAAAAAAAAAAAAAAAA{i:02d}" for i in range(21)]
    ids = fake
    code = failed(await invoke(container, "note.create", {
        "title": "超限", "related_affair_ids": ids,
    }, user()))
    assert code == "VALIDATION_FAILED"


async def test_note_content_length_limit(container):
    code = failed(await invoke(container, "note.create", {
        "title": "超长", "content": "字" * 200_001,
    }, user()))
    assert code == "VALIDATION_FAILED"


# ---------------------------------------------------------------- REST：任务清单写回
async def test_task_toggle_rest_route(container, client):
    data = ok(await invoke(container, "note.create", {
        "title": "行动清单", "content": "- [ ] 事项甲\n- [ ] 事项乙\n",
    }, user()))
    resp = await client.post(f"/api/v1/notes/{data['id']}/task-toggle", json={"task_index": 0})
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is True
    assert body["note"]["content"].splitlines()[0] == "- [x] 事项甲"

    # 再次翻转回未完成
    resp2 = await client.post(
        f"/api/v1/notes/{data['id']}/task-toggle", json={"task_index": 0, "done": False}
    )
    assert resp2.json()["note"]["content"].splitlines()[0] == "- [ ] 事项甲"
