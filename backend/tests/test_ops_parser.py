"""快捷录入解析器测试（FR-OPS-03）。

重点验三件事：
    1. 规格 2.3.1 列的每种语法都能识别；
    2. 「宁可不识别也不猜错」——低置信度必须整句回退；
    3. 时间基准是 Asia/Shanghai，不是 UTC。
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ops.parser import parse_quick_input

TZ = ZoneInfo("Asia/Shanghai")


def now() -> datetime:
    # 2026-11-06 是周五，便于验「下周三」
    return datetime(2026, 11, 6, 23, 40, tzinfo=TZ)


@pytest.mark.parametrize(
    ("text", "title", "level", "category", "tags", "start", "end"),
    [
        (
            "明天下午3点 提交季度报告 A级 工作 #安全 #季度",
            "提交季度报告", "A", "工作", ["安全", "季度"],
            "2026-11-07T15:00:00+08:00", "2026-11-08T15:00:00+08:00",
        ),
        (
            "下周三上午9点半 项目复盘 B 生活",
            "项目复盘", "B", "生活", [],
            "2026-11-11T09:30:00+08:00", "2026-11-12T09:30:00+08:00",
        ),
        (
            "2026-12-01 15:00 面试 A级",
            "面试", "A", "杂项", [],
            "2026-12-01T15:00:00+08:00", "2026-12-02T15:00:00+08:00",
        ),
        (
            "3天后 交房租 用时2h",
            "交房租", "C", "杂项", [],
            "2026-11-09T09:00:00+08:00", "2026-11-09T11:00:00+08:00",
        ),
        (
            "周六 打球 #运动",
            "打球", "C", "杂项", ["运动"],
            "2026-11-07T09:00:00+08:00", "2026-11-08T09:00:00+08:00",
        ),
    ],
)
def test_parses_spec_syntax(text, title, level, category, tags, start, end):
    r = parse_quick_input(text, now=now()).to_dict()
    assert r["title"] == title
    assert r["level"] == level
    assert r["category"] == category
    assert r["tags"] == tags
    assert r["start_at"] == start
    assert r["end_at"] == end
    assert r["low_confidence"] is False


def test_relative_offset_hours():
    r = parse_quick_input("2小时后 开会", now=now()).to_dict()
    assert r["start_at"] == "2026-11-07T01:40:00+08:00"
    assert r["title"] == "开会"


def test_low_confidence_never_guesses():
    """规格 2.3.2：置信度不足时整句作标题，不填任何推断值。"""
    text = "随便记一下这个想法"
    r = parse_quick_input(text, now=now()).to_dict()
    assert r["low_confidence"] is True
    assert r["title"] == text
    assert r["start_at"] is None and r["end_at"] is None
    assert r["level"] == "C" and r["category"] == "杂项" and r["tags"] == []
    assert r["confidence"] < 0.6


def test_level_alone_reaches_threshold():
    """只有等级也算有效识别（0.5 + 0.1 = 0.6），不该回退成整句。"""
    r = parse_quick_input("整理桌面 A级", now=now()).to_dict()
    assert r["low_confidence"] is False
    assert r["title"] == "整理桌面"
    assert r["level"] == "A"


def test_expired_time_rolls_to_next_day():
    r = parse_quick_input("08:00 晨会", now=now()).to_dict()
    assert r["start_at"] == "2026-11-07T08:00:00+08:00"
    assert any("顺延" in h for h in r["hints"])


def test_empty_input_is_safe():
    r = parse_quick_input("   ", now=now()).to_dict()
    assert r["low_confidence"] is True
    assert r["title"] == ""


def test_bracket_and_bang_level_syntax():
    assert parse_quick_input("写周报 [B] 工作", now=now()).to_dict()["level"] == "B"
    assert parse_quick_input("写周报 !D 工作", now=now()).to_dict()["level"] == "D"


def test_hash_tag_is_tag_not_category():
    """`#工作` 是标签，不是分类；不能把「工作」当分类吃掉、只剩孤立的 `#`。

    曾经的实现先跑分类后跑标签，`#工作` 里的「工作」被分类命中，
    结果 title 尾部留一个 `#`、tags 为空。本用例锁死顺序。
    """
    r = parse_quick_input("明天下午3点 跟王总开会 #工作 !A", now=now()).to_dict()
    assert r["tags"] == ["工作"]
    assert r["category"] == "杂项"
    assert r["level"] == "A"
    assert r["title"] == "跟王总开会"
    assert "#" not in r["title"] and "!" not in r["title"]


def test_bare_keyword_still_category():
    """不带 `#` 的裸关键词仍然是分类（区分 `#工作` 与 `工作`）。"""
    r = parse_quick_input("明天 交季度报告 工作", now=now()).to_dict()
    assert r["category"] == "工作"
    assert r["tags"] == []
    assert r["title"] == "交季度报告"
