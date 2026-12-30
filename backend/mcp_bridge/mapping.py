"""ToolSpec → MCP 工具定义映射（FR-IF-01）。

一份 manifest，两种协议：本模块只做「翻译」，不新增任何工具、不改任何业务规则。
三件事：
1. 把 pydantic 生成的 JSON Schema 内联化（去掉 $defs/$ref，多数 LLM 对 $ref 支持不好）；
2. 为每个业务工具补「何时使用 / 约束 / 示例」——这三段直接决定 AI 选不选对工具；
3. 决定「哪些工具对 MCP 可见」（暴露策略 + 权限可见性，两者不同，见下）。
"""

from __future__ import annotations

import copy
from typing import Any, Iterable

from gateway import registry as _registry
from gateway.registry import ToolSpec

# ---------------------------------------------------------------------------
# 暴露策略：只对外暴露业务工具。
# M3 补丁：策略常量与判定函数已上提到 gateway/registry.py，MCP 与 M3 的 LLM
# 装配共用同一份，避免两处各写一套后漂移。此处保留同名导出仅为兼容旧引用。
# ---------------------------------------------------------------------------
DEFAULT_EXPOSED_PREFIXES: tuple[str, ...] = _registry.DEFAULT_EXPOSED_PREFIXES

# 写类工具的 destructive 判定：真正的删除语义才标记
_DESTRUCTIVE_SUFFIXES = (".delete",)

# 反复出现在四个带 id 的工具里：防止 LLM 编造主键（编造必失败，白费一轮）
_ID_NOTE = "id 必须取自 affair.query / affair.create 的真实返回值，不要编造"

# ---------------------------------------------------------------------------
# 工具说明增强：summary 是给人看的一句话，LLM 需要的是「什么时候该用我」。
# 这里的内容是**纯展示元数据**，不参与任何执行逻辑。
# ---------------------------------------------------------------------------
TOOL_GUIDES: dict[str, dict[str, Any]] = {
    "affair.create": {
        "title": "创建事务",
        "when": "用户交代一件要做的事、安排、截止事项时使用（含「明天下午三点提醒我交报告」这类口语）",
        "notes": [
            "end_at 省略时自动取 start_at + 默认跨度，start_at 省略时取当前时刻",
            "同一天同名事务只告警不拒绝（返回 meta.warnings）",
            "AI 创建的数据 source=ai，用户可在列表中分辨来源",
        ],
        "example": {
            "title": "提交季度报告",
            "level": "A",
            "category": "工作",
            "end_at": "2026-11-07T18:00:00+08:00",
            "tags": ["安全"],
        },
    },
    "affair.update": {
        "title": "修改事务",
        "when": "用户要改标题、等级、分类、起止时间、备注、标签或子事务清单时使用",
        "notes": [
            "tags 与 set_subtasks 是替换式语义：传什么就是全量，不传该字段则不动",
            "修改时间会自动取消旧提醒并按新时间重建",
            "AI 修改非 AI 创建的数据时，响应 meta.warnings 会标注",
            _ID_NOTE,
        ],
        "example": {"id": "01JABCDEFGHJKMNPQRSTVWXYZ0", "level": "B"},
    },
    "affair.query": {
        "title": "查询事务",
        "when": "用户问「我最近有什么要做的」「查一下和审计有关的事」「有哪些 A 级事项」时使用",
        "notes": [
            "默认只返回 pending + active（不含归档、不含回收站）",
            "带 keyword 时自动放宽为含 archived，走中文 bigram 全文检索",
            "已知事务 ID 时用 ids 精确取（会议室绑定的上下文就该用这个，不要靠标题猜）",
            "排序默认：置顶优先 → 评分降序 → 截止时间升序",
            "limit 默认 20、上限 200；回答用户前先看 total，别假设只有一页",
        ],
        "example": {"keyword": "季度报告", "levels": ["A"], "limit": 10},
    },
    "affair.set_done": {
        "title": "完成 / 取消完成",
        "when": "用户说「做完了」「勾掉」「完成了」，或要撤销完成时使用",
        "notes": [
            "这是唯一正确的完成入口，不要用 affair.update 改状态",
            "过期事务取消完成会失败，需先把 end_at 改到未来",
            _ID_NOTE,
        ],
        "example": {"id": "01JABCDEFGHJKMNPQRSTVWXYZ0", "done": True},
    },
    "affair.delete": {
        "title": "删除事务（回收站）",
        "when": "用户明确要求删除、丢掉、清理某条事务时使用",
        "notes": [
            "默认软删除进回收站，30 天内可恢复",
            "AI 调用必须填 reason（缺了会被拒绝）",
            "hard=true 仅用户可用，AI 调用一律 PERMISSION_DENIED",
            _ID_NOTE,
        ],
        "example": {"ids": ["01JABCDEFGHJKMNPQRSTVWXYZ0"], "reason": "用户确认取消该事项"},
    },
    "affair.stats": {
        "title": "数据看板",
        "when": "用户问「这个月完成了多少」「各分类分布」「哪些快逾期」时使用",
        "notes": ["纯聚合读，返回五路：分类分布/等级完成度/完成趋势/逾期 TOP5/周热力"],
        "example": {"days": 30},
    },
    "affair.restore": {
        "title": "从回收站恢复",
        "when": "用户要求找回被删掉的事务时使用",
        "notes": ["仅用户身份可调用；AI 调用会被拒绝", "恢复后回到 archived，需要显式重新激活", _ID_NOTE],
        "example": {"ids": ["01JABCDEFGHJKMNPQRSTVWXYZ0"]},
    },
}


# ---------------------------------------------------------------------------
# JSON Schema 内联
# ---------------------------------------------------------------------------
def inline_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """把 `$ref: "#/$defs/X"` 就地展开，并移除 `$defs`。

    pydantic 对嵌套模型（如 TagSpec）会产出 $ref；不少 LLM 客户端对 $ref
    支持不完整，会直接忽略该参数。展开后 schema 自包含，兼容性最好。
    带递归保护：自引用模型（本仓目前没有）只会展开到第二层。
    """
    if not isinstance(schema, dict):
        return {}
    root = copy.deepcopy(schema)
    defs = root.pop("$defs", None) or {}
    if not defs:
        return root

    def _resolve(node: Any, depth: int = 0) -> Any:
        if depth > 6:
            return node
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref[len("#/$defs/") :]
                target = defs.get(name)
                if isinstance(target, dict):
                    merged = _resolve(copy.deepcopy(target), depth + 1)
                    # 保留 $ref 之外的同级关键字（如 description）
                    extras = {k: v for k, v in node.items() if k != "$ref"}
                    if extras and isinstance(merged, dict):
                        merged.update(extras)
                    return merged
                return node
            return {k: _resolve(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [_resolve(item, depth + 1) for item in node]
        return node

    return _resolve(root)


def input_schema(spec: ToolSpec) -> dict[str, Any]:
    """工具的 MCP inputSchema：内联后的参数 schema + 可选的 request_id（幂等键）。"""
    base = spec.params_model.model_json_schema() if spec.params_model else {"type": "object"}
    schema = inline_schema(base)
    schema.setdefault("type", "object")
    properties = schema.setdefault("properties", {})
    if isinstance(properties, dict):
        properties.setdefault(
            "request_id",
            {
                "type": "string",
                "maxLength": 40,
                "description": (
                    "幂等键。同一 request_id 重复调用只产生一次副作用，"
                    "第二次返回 meta.idempotent_hit=true。重试时请沿用原值。"
                ),
            },
        )
    return schema


def tool_definition(spec: ToolSpec) -> dict[str, Any]:
    """单个工具的 MCP 定义（tools/list 的元素）。"""
    guide = TOOL_GUIDES.get(spec.name, {})
    return {
        "name": spec.name,
        "title": guide.get("title") or spec.summary,
        "description": describe(spec),
        "inputSchema": input_schema(spec),
        "annotations": {
            "title": guide.get("title") or spec.summary,
            "readOnlyHint": not spec.write,
            "destructiveHint": any(spec.name.endswith(s) for s in _DESTRUCTIVE_SUFFIXES),
            "idempotentHint": not spec.write,
            "openWorldHint": False,
        },
    }


def describe(spec: ToolSpec) -> str:
    """拼给 LLM 看的说明：一句话摘要 + 何时使用 + 约束 + 示例。"""
    guide = TOOL_GUIDES.get(spec.name)
    if not guide:
        return spec.summary
    parts = [spec.summary, "", f"何时使用：{guide.get('when', '')}"]
    notes = guide.get("notes") or []
    if notes:
        parts.append("约束：" + "；".join(str(n) for n in notes))
    example = guide.get("example")
    if example:
        import json

        parts.append("示例参数：" + json.dumps(example, ensure_ascii=False))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 暴露与可见性（两个不同概念）
# ---------------------------------------------------------------------------
def is_exposed(spec: ToolSpec, prefixes: Iterable[str] = DEFAULT_EXPOSED_PREFIXES) -> bool:
    """暴露策略：是否属于本协议开放的命名空间（调试工具一律不暴露）。"""
    return _registry.is_exposed(spec, prefixes)


def is_visible(spec: ToolSpec, actor_type: str, prefixes: Iterable[str] = DEFAULT_EXPOSED_PREFIXES) -> bool:
    """可见性：在暴露策略之内，且该 actor 有权调用。

    只影响 tools/list 显示什么；即使不在列表里，tools/call 仍会送进网关，
    由鉴权段给出 PERMISSION_DENIED —— 保证「不显示」不等于「拦在协议层」。
    """
    return is_exposed(spec, prefixes) and actor_type in spec.allowed_actors


def list_tools(
    specs: Iterable[ToolSpec],
    actor_type: str,
    prefixes: Iterable[str] = DEFAULT_EXPOSED_PREFIXES,
) -> list[dict[str, Any]]:
    return [tool_definition(s) for s in specs if is_visible(s, actor_type, prefixes)]


__all__ = [
    "DEFAULT_EXPOSED_PREFIXES",
    "TOOL_GUIDES",
    "inline_schema",
    "input_schema",
    "tool_definition",
    "describe",
    "is_exposed",
    "is_visible",
    "list_tools",
]
