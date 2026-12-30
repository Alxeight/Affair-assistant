"""快捷键注册中心测试（FR-OPS-03 §2.3.4 / §2.3.5）。

验收要求「? 面板列出的快捷键与实际行为 100% 一致」——
一致性靠「唯一真源 + 裁决函数」保证，所以这两件事必须被测试锁住。
"""

from __future__ import annotations

from ops.shortcuts import (
    BROWSER_RESERVED,
    SHORTCUTS,
    is_enabled,
    keymap,
    validate_binding,
)


def test_keymap_covers_spec_table():
    ids = {s.id for s in SHORTCUTS}
    assert {
        "command_palette", "submit", "new_affair", "new_room", "new_note",
        "goto_affairs", "goto_notes", "goto_meeting", "goto_dashboard", "goto_trash",
        "toggle_sidebar", "select_all", "focus_search", "help", "escape", "undo",
    } <= ids
    assert len(ids) == len(SHORTCUTS), "id 必须唯一"


def test_payload_is_json_ready():
    payload = keymap()
    assert payload["sequence_timeout_ms"] == 1000
    assert payload["shortcuts"] and all(isinstance(s["keys"], list) for s in payload["shortcuts"])
    assert any(s["sequence"] for s in payload["shortcuts"])
    assert any("组件不得自行" in r for r in payload["rules"])


def test_browser_reserved_binding_rejected():
    ok, reason = validate_binding(["ctrl+w"])
    assert not ok and "保留" in reason


def test_duplicate_binding_rejected():
    ok, reason = validate_binding(["ctrl+k"])
    assert not ok and "占用" in reason


def test_input_focus_disables_single_keys_only():
    # 输入框聚焦时：单键失效，Ctrl 组合仍生效，Esc 例外
    assert is_enabled("new_affair", input_focused=True) is False
    assert is_enabled("help", input_focused=True) is False
    assert is_enabled("command_palette", input_focused=True) is True
    assert is_enabled("escape", input_focused=True) is True


def test_modal_disables_navigation():
    assert is_enabled("goto_affairs", modal_open=True) is False
    assert is_enabled("new_affair", modal_open=True) is False
    assert is_enabled("escape", modal_open=True) is True
    assert is_enabled("command_palette", modal_open=True) is False


def test_unknown_shortcut_is_never_enabled():
    assert is_enabled("not_exists") is False


def test_reserved_set_documented():
    assert {"ctrl+w", "ctrl+t", "ctrl+n"} <= BROWSER_RESERVED
