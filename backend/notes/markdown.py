"""Markdown 源码级工具（FR-N-01 后端部分）。

前端负责渲染与交互；本模块提供三个可测试的纯函数，保证「同一套规则」
在浏览器与 API 两条通道下行为一致：
- word_count：正文字数（写入 notes.word_count，列表排序用）；
- excerpt：列表摘要（剥离 Markdown 语法后取前 N 字）；
- toggle_task：任务清单勾选写回 Markdown 源码（FR-N-01 验收铁律）。
"""

from __future__ import annotations

import re

# 任务清单行：允许 0-3 空格缩进 + -/+/* + 空格 + [ ] / [x] / [X]
_TASK_RE = re.compile(r"^(\s{0,3}[-+*]\s+\[)([ xX])(\].*)$")


def word_count(content: str) -> int:
    """中文字数按字符计，英文按单词计（与前端编辑器统计口径一致）。"""
    if not content:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", content))
    words = len(re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*", content))
    return cjk + words


_STRIP_PATTERNS = (
    (re.compile(r"```.*?```", re.DOTALL), " "),        # 代码块 → 占位
    (re.compile(r"`([^`]*)`"), r"\1"),                  # 行内代码
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), "图片"),      # 图片 → 词
    (re.compile(r"\[([^\]]*)\]\([^)]*\)"), r"\1"),      # 链接 → 文本
    (re.compile(r"^#{1,6}\s+", re.MULTILINE), ""),
    (re.compile(r"[*_~>]+"), ""),
    (re.compile(r"^\s*[-+*]\s+\[[ xX]\]\s*", re.MULTILINE), ""),
    (re.compile(r"^\s*[-+*]\s+", re.MULTILINE), ""),
    (re.compile(r"^\s*\d+\.\s+", re.MULTILINE), ""),
    (re.compile(r"^\s*(-{3,}|\|)\s*", re.MULTILINE), ""),
    (re.compile(r"\s+"), " "),
)


def excerpt(content: str, length: int = 80) -> str:
    """剥掉语法取纯文本前 N 字（NOTE_EXCERPT_LENGTH，默认 80）。"""
    text = content or ""
    for pattern, repl in _STRIP_PATTERNS:
        text = pattern.sub(repl, text)
    text = text.strip()
    if len(text) <= length:
        return text
    return text[: length - 1] + "…"


def count_tasks(content: str) -> int:
    return sum(1 for line in (content or "").splitlines() if _TASK_RE.match(line))


def toggle_task(content: str, task_index: int, *, done: bool | None = None) -> tuple[str, bool]:
    """翻转第 task_index 个任务项的勾选状态，写回 Markdown 源码。

    返回 (new_content, changed)。task_index 从 0 起，越界返回原文且 changed=False。
    FR-N-01 验收：勾选后源码必须真实变为 `- [x]`。
    """
    lines = (content or "").splitlines(keepends=True)
    seen = 0
    for i, line in enumerate(lines):
        m = _TASK_RE.match(line.rstrip("\r\n"))
        if not m:
            continue
        if seen != task_index:
            seen += 1
            continue
        new_state = done if done is not None else (m.group(2).lower() != "x")
        mark = "x" if new_state else " "
        if mark == m.group(2):
            return content, False
        body = line.rstrip("\r\n")
        eol = line[len(body):]
        lines[i] = f"{m.group(1)}{mark}{m.group(3)}{eol}"
        return "".join(lines), True
    return content, False
