"""快捷键注册中心（FR-OPS-03 §2.3.4 / §2.3.5）。

Python 侧只负责三件事：**定义唯一真源、校验绑定、裁决生效条件**。
实际按键监听在测试台/前端，但它们不允许自建 keymap —— 一律从 `/api/v1/ops/shortcuts`
取，这样「? 帮助面板列出的键」与「真正生效的键」不可能漂移（规格验收项）。

生效规则（规格 2.3.5）：
    输入聚焦   → 除 Ctrl/Cmd 组合外，全部单键失效
    模态打开   → 导航类失效，Esc 例外
    浏览器保留 → 禁止绑定并给出原因
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

# 浏览器/系统会先截获的组合，绑了也不会触发，必须显式拒绝
BROWSER_RESERVED: frozenset[str] = frozenset({
    "ctrl+w", "ctrl+t", "ctrl+n", "ctrl+shift+w", "ctrl+shift+t", "ctrl+shift+n",
    "meta+w", "meta+t", "meta+n", "alt+f4", "f5", "ctrl+r", "ctrl+shift+i", "f12",
})

SCOPE_GLOBAL = "global"
SCOPE_NAV = "nav"


@dataclass(frozen=True)
class Shortcut:
    id: str
    keys: tuple[str, ...]       # 单位键如 ("ctrl+k",)；序列键如 ("g","t")
    label: str
    action: str
    scope: str = SCOPE_GLOBAL
    note: str = ""
    sequence: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "keys": list(self.keys),
            "label": self.label,
            "action": self.action,
            "scope": self.scope,
            "note": self.note,
            "sequence": self.sequence,
        }


SHORTCUTS: tuple[Shortcut, ...] = (
    Shortcut("command_palette", ("ctrl+k",), "唤起全局命令台", "openCommandPalette",
             note="Tab 在 快捷录入 / 搜索 / 命令 三模式间切换"),
    Shortcut("submit", ("ctrl+enter",), "提交当前录入", "submitInput"),
    Shortcut("new_affair", ("n",), "新建事务", "newAffair"),
    Shortcut("new_room", ("m",), "新建会议室", "newRoom"),
    Shortcut("new_note", ("w",), "新建笔记", "newNote"),
    Shortcut("goto_affairs", ("g", "t"), "跳转事务", "gotoAffairs", scope=SCOPE_NAV, sequence=True),
    Shortcut("goto_notes", ("g", "n"), "跳转笔记", "gotoNotes", scope=SCOPE_NAV, sequence=True),
    Shortcut("goto_meeting", ("g", "m"), "跳转会议室", "gotoMeeting", scope=SCOPE_NAV, sequence=True),
    Shortcut("goto_dashboard", ("g", "d"), "跳转看板", "gotoDashboard", scope=SCOPE_NAV, sequence=True),
    Shortcut("goto_trash", ("g", "r"), "跳转回收站", "gotoTrash", scope=SCOPE_NAV, sequence=True),
    Shortcut("toggle_sidebar", ("b",), "切换侧栏折叠", "toggleSidebar"),
    Shortcut("select_all", ("a",), "当前列表全选", "selectAll"),
    Shortcut("focus_search", ("/",), "聚焦搜索框", "focusSearch"),
    Shortcut("help", ("?",), "快捷键帮助面板", "showShortcutHelp"),
    Shortcut("escape", ("esc",), "关闭浮层 / 取消录入", "closeOverlay", note="输入聚焦与模态下仍然生效"),
    Shortcut("undo", ("ctrl+z",), "编辑器内撤销", "undoInEditor",
             note="仅编辑器内生效，不是全局 Undo 栈"),
)

_SEQUENCE_TIMEOUT_MS = 1000


def normalise(keys: Iterable[str]) -> tuple[str, ...]:
    return tuple(k.strip().lower() for k in keys if k and k.strip())


def validate_binding(keys: Iterable[str]) -> tuple[bool, str]:
    """返回 (是否可绑定, 原因)。"""
    combo = "+".join(normalise(keys))
    if not combo:
        return False, "按键为空"
    if combo in BROWSER_RESERVED:
        return False, f"{combo} 被浏览器保留，无法绑定"
    used = {"+".join(s.keys) for s in SHORTCUTS}
    if combo in used:
        return False, f"{combo} 已被占用"
    return True, ""


def is_enabled(
    shortcut_id: str,
    *,
    input_focused: bool = False,
    modal_open: bool = False,
) -> bool:
    """按规格 2.3.5 裁决某个快捷键此刻是否生效。"""
    spec = next((s for s in SHORTCUTS if s.id == shortcut_id), None)
    if spec is None:
        return False
    # Esc 是唯一在任何焦点/模态下都必须生效的键（规格 2.3.5 的显式例外）
    if shortcut_id == "escape":
        return True
    keys = "+".join(spec.keys)
    has_modifier = any(k in keys for k in ("ctrl", "meta", "cmd"))
    if input_focused and not has_modifier:
        return False
    if modal_open:
        return False
    return True


def keymap() -> dict[str, Any]:
    return {
        "shortcuts": [s.to_dict() for s in SHORTCUTS],
        "sequence_timeout_ms": _SEQUENCE_TIMEOUT_MS,
        "browser_reserved": sorted(BROWSER_RESERVED),
        "rules": [
            "输入框聚焦时，除 Ctrl/Cmd 组合键外所有单键快捷键失效",
            "模态打开时禁用导航类快捷键，Esc 例外",
            "快捷键统一由注册中心分发，组件不得自行 addEventListener('keydown')",
        ],
    }
