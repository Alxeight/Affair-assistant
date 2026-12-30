"""MCP 工具定义映射层测试（FR-IF-01）。

关注三件事，都是「AI 能不能用对」的直接前提：
1. schema 自包含（$ref 全部内联）——否则客户端会静默丢掉参数；
2. 暴露/可见策略正确——调试工具不能出现在 AI 视野里；
3. 描述里有「何时使用」——这是模型选对工具的唯一依据。
"""

from __future__ import annotations

import json

from affairs.schemas import AffairCreateParams
from gateway import registry
from gateway.registry import ToolSpec
from mcp_bridge import mapping

import app  # noqa: F401  导入即注册全部工具


def names(actor: str) -> list[str]:
    return [t["name"] for t in mapping.list_tools(registry.all_tools(), actor)]


# ---------------------------------------------------------------- schema
def test_inline_schema_removes_defs_and_ref():
    raw = AffairCreateParams.model_json_schema()
    assert "$defs" in raw, "前置条件：pydantic 应当产出 $defs"

    inlined = mapping.inline_schema(raw)

    assert "$defs" not in inlined
    assert "$ref" not in json.dumps(inlined), "内联后不应残留任何 $ref"
    # 嵌套的 TagSpec 字段应已展开成对象，这是「AI 能填子事务」的关键
    subtasks = inlined["properties"]["subtasks"]
    item = subtasks["items"]
    assert item["type"] == "object"
    assert set(("title", "is_done", "sort_order")).issubset(item["properties"])


def test_inline_schema_keeps_sibling_description():
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/Y", "description": "外层说明"}},
        "$defs": {"Y": {"type": "string", "description": "内层说明"}},
    }
    result = mapping.inline_schema(schema)
    assert result["properties"]["x"]["type"] == "string"
    assert result["properties"]["x"]["description"] == "外层说明"


def test_inline_schema_tolerates_empty():
    assert mapping.inline_schema({}) == {}
    assert mapping.inline_schema({"type": "object"}) == {"type": "object"}


def test_input_schema_adds_request_id():
    spec = registry.get_tool("affair.create")
    schema = mapping.input_schema(spec)
    assert "request_id" in schema["properties"]
    assert "幂等" in schema["properties"]["request_id"]["description"]


# ---------------------------------------------------------------- 暴露策略
def test_debug_tools_are_not_exposed():
    exposed = names("ai") + names("user")
    assert not [n for n in exposed if n.startswith("system.")]
    assert not [n for n in exposed if n.startswith("demo.")]


def test_ai_sees_14_tools_user_sees_16():
    """M2 规格 6 个 Tool + M4 note 五个 AI 可见工具 + M5 两个置顶/排序工具
    + v1.0 一个子任务明细 = AI 视角 14 个；
    restore（事务/笔记）均为仅用户可调 → user 视角 16 个。

    ops.* 虽然对 AI 开放（metrics / parse），但不在 MCP 暴露前缀（affair./note.）内，
    因此不出现在这里 —— 暴露策略与工具权限是两件事，别混。
    """
    ai_names = names("ai")
    assert ai_names == [
        "affair.create",
        "affair.delete",
        "affair.pin",
        "affair.query",
        "affair.reorder",
        "affair.set_done",
        "affair.stats",
        "affair.subtasks",
        "affair.update",
        "note.create",
        "note.delete",
        "note.query",
        "note.template.list",
        "note.update",
    ]
    assert names("user") == sorted(names("user"))
    assert len(names("user")) == 16
    assert "affair.restore" in names("user")
    assert "note.restore" in names("user")
    assert "affair.restore" not in ai_names
    assert "note.restore" not in ai_names


def test_is_exposed_vs_is_visible_are_different():
    restore = registry.get_tool("affair.restore")
    echo = registry.get_tool("system.echo")
    assert mapping.is_exposed(restore) is True, "restore 属于对外命名空间"
    assert mapping.is_visible(restore, "ai") is False, "但对 AI 不可见（权限）"
    assert mapping.is_exposed(echo, mapping.DEFAULT_EXPOSED_PREFIXES) is False


# ---------------------------------------------------------------- 定义内容
def test_definition_contains_guide_sections():
    spec = registry.get_tool("affair.create")
    definition = mapping.tool_definition(spec)
    description = definition["description"]
    assert "何时使用：" in description
    assert "约束：" in description
    assert "示例参数：" in description
    assert definition["title"] == "创建事务"


def test_annotations_reflect_write_and_destructive():
    query = mapping.tool_definition(registry.get_tool("affair.query"))
    delete = mapping.tool_definition(registry.get_tool("affair.delete"))
    assert query["annotations"]["readOnlyHint"] is True
    assert query["annotations"]["idempotentHint"] is True
    assert delete["annotations"]["readOnlyHint"] is False
    assert delete["annotations"]["destructiveHint"] is True
    assert delete["annotations"]["openWorldHint"] is False


def test_every_definition_has_valid_shape():
    for definition in mapping.list_tools(registry.all_tools(), "user"):
        assert set(definition) >= {"name", "title", "description", "inputSchema", "annotations"}
        assert definition["inputSchema"]["type"] == "object"
        json.dumps(definition)  # 必须可序列化，否则协议层发不出去


def test_unknown_tool_falls_back_to_summary():
    spec = ToolSpec(name="x.custom", summary="一句话摘要", handler=lambda ctx, p: None)  # type: ignore[arg-type]
    assert mapping.describe(spec) == "一句话摘要"
    assert mapping.tool_definition(spec)["title"] == "一句话摘要"
