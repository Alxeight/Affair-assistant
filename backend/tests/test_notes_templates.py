"""笔记模板库（FR-N-03）：内置五套、占位符引擎、自定义 CRUD、使用计数。"""

from __future__ import annotations

from tests.conftest import failed, invoke, ok, user


async def _seed(container) -> None:
    async with container.database.session() as session:
        from notes.templates import ensure_builtin_templates

        await ensure_builtin_templates(session, container.clock)
        await session.commit()


async def test_builtin_five_templates_seeded_idempotently(container):
    await _seed(container)
    data = ok(await invoke(container, "note.template.list", {}, user()))
    names = {t["name"] for t in data["items"]}
    assert names == {"复盘模板", "会议纪要", "问题排查", "知识卡片", "项目启动"}
    assert all(t["builtin"] for t in data["items"])

    # 幂等：再种一次不重复
    await _seed(container)
    data2 = ok(await invoke(container, "note.template.list", {}, user()))
    assert data2["total"] == 5


async def test_placeholder_engine_renders(container):
    from datetime import datetime

    from notes.templates import render_template

    out = render_template(
        "# {{title}}\n日期 {{date}}，时间 {{datetime}}，作者 {{author}}",
        title="Q3 复盘", now=datetime(2026, 11, 7, 9, 30), tz="Asia/Shanghai",
    )
    assert "# Q3 复盘" in out
    assert "日期 2026-11-07" in out
    assert "时间 2026-11-07 09:30" in out
    assert "作者 我" in out  # 默认「我」

    out2 = render_template("{{author}}", title="x", now=datetime(2026, 1, 1), tz="Asia/Shanghai", author="张三")
    assert out2 == "张三"


async def test_create_from_template_marks_source_and_bumps_usage(container):
    await _seed(container)
    listing = ok(await invoke(container, "note.template.list", {}, user()))
    meeting = next(t for t in listing["items"] if t["name"] == "会议纪要")

    # 占位符替换后作为草稿进入 note.create（模拟编辑器保存）
    from notes.templates import render_template
    from core import timeutil

    rendered = render_template(
        meeting["content"], title="排期讨论",
        now=container.clock.now_utc(), tz=container.settings.display_timezone,
    )
    assert "{{" not in rendered and "排期讨论" in rendered

    data = ok(await invoke(container, "note.create", {
        "title": "排期讨论", "content": rendered, "template_id": meeting["id"],
    }, user()))
    assert data["source"] == "template"

    # usage_count +1
    listing2 = ok(await invoke(container, "note.template.list", {}, user()))
    meeting2 = next(t for t in listing2["items"] if t["name"] == "会议纪要")
    assert meeting2["usage_count"] == meeting["usage_count"] + 1


async def test_create_with_template_only_renders_content(container):
    await _seed(container)
    listing = ok(await invoke(container, "note.template.list", {}, user()))
    tpl = next(t for t in listing["items"] if t["name"] == "知识卡片")
    data = ok(await invoke(container, "note.create", {
        "title": "什么是FTS", "template_id": tpl["id"],
    }, user()))
    # 未传正文 → 服务端按模板渲染（占位符已替换）
    assert data["content"].startswith("# 什么是FTS")
    assert "{{" not in data["content"]


async def test_builtin_template_undeletable_and_immutable(container, client):
    await _seed(container)
    listing = ok(await invoke(container, "note.template.list", {}, user()))
    tpl = next(t for t in listing["items"] if t["name"] == "复盘模板")

    # 工具面没有删除入口；REST 通道删除内置模板 → 409 冲突（M4 全局结构化）
    resp = await client.delete(f"/api/v1/notes/templates/{tpl['id']}")
    assert resp.status_code == 409
    assert resp.json()["ok"] is False
    # 改内容 → 冲突
    resp2 = await client.patch(
        f"/api/v1/notes/templates/{tpl['id']}",
        json={"content": "# 被篡改的内置模板"},
    )
    assert resp2.status_code == 409

    # 内置模板可以停用 / 重启用
    resp_off = await client.patch(f"/api/v1/notes/templates/{tpl['id']}", json={"enabled": False})
    assert resp_off.status_code == 200
    default_list = ok(await invoke(container, "note.template.list", {}, user()))
    assert tpl["id"] not in [t["id"] for t in default_list["items"]]


async def test_custom_template_crud_and_conflict(container, client):
    await _seed(container)
    resp = await client.post("/api/v1/notes/templates", json={
        "name": "我的晨记", "category": "生活", "content": "# {{title}}\n- [ ] 今日三件事",
    })
    assert resp.status_code == 201
    tpl = resp.json()["template"]
    assert tpl["builtin"] is False

    # 重名冲突
    resp_dup = await client.post("/api/v1/notes/templates", json={
        "name": "我的晨记", "content": "x",
    })
    assert resp_dup.json()["ok"] is False

    # 编辑自定义模板
    resp_upd = await client.patch(
        f"/api/v1/notes/templates/{tpl['id']}",
        json={"content": "# {{title}}\n- [ ] 改过的清单"},
    )
    assert resp_upd.json()["template"]["content"] == "# {{title}}\n- [ ] 改过的清单"

    # 停用后不再出现在默认列表
    await client.patch(f"/api/v1/notes/templates/{tpl['id']}", json={"enabled": False})
    default_list = ok(await invoke(container, "note.template.list", {}, user()))
    assert tpl["id"] not in [t["id"] for t in default_list["items"]]
    with_disabled = ok(await invoke(container, "note.template.list", {"include_disabled": True}, user()))
    assert tpl["id"] in [t["id"] for t in with_disabled["items"]]

    # 删除自定义模板成功
    resp_del = await client.delete(f"/api/v1/notes/templates/{tpl['id']}")
    assert resp_del.json()["ok"] is True
    all_after = ok(await invoke(container, "note.template.list", {"include_disabled": True}, user()))
    assert tpl["id"] not in [t["id"] for t in all_after["items"]]


async def test_template_render_rest_endpoint(container, client):
    await _seed(container)
    listing = ok(await invoke(container, "note.template.list", {}, user()))
    tpl = next(t for t in listing["items"] if t["name"] == "项目启动")
    resp = await client.post(
        f"/api/v1/notes/templates/{tpl['id']}/render", json={"title": "新项目X"}
    )
    body = resp.json()
    assert body["ok"] is True
    assert "# 新项目X · 项目启动" in body["template"]["rendered_content"]
    assert "{{date}}" not in body["template"]["rendered_content"]


async def test_unknown_template_rejected(container):
    await _seed(container)
    code = failed(await invoke(container, "note.create", {
        "title": "x", "template_id": "01JAAAAAAAAAAAAAAAAAAAAA",
    }, user()))
    assert code == "VALIDATION_FAILED"
