"""FR-T-04 排行榜评分：边界值全覆盖（规格验收要求，浮点容差 1e-6）。

边界：0 / 24 / 72 / 168 小时；逾期惩罚 24h 步进与 30 封顶；进度加成开区间；
置顶 +10000。规格 §3.4.1 的代码分支是权威，示例里「7 天→10 分」与分支
`h<=168 → 20` 相抵（168h 恰在界上），测试按分支断言并在开发日志注明。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from affairs import rank

NOW = datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)
EPS = 1e-6


def end_in(hours: float) -> datetime:
    return NOW + timedelta(hours=hours)


class TestUrgencyBoundaries:
    @pytest.mark.parametrize(
        "hours,expected",
        [
            (-100.0, 60),
            (-EPS, 60),
            (0.0, 60),
            (EPS, 50),          # 刚过 0 → 50
            (24.0, 50),
            (24.0 + EPS, 35),
            (72.0, 35),
            (72.0 + EPS, 20),
            (168.0, 20),
            (168.0 + EPS, 10),
            (10000.0, 10),
        ],
    )
    def test_boundaries(self, hours, expected):
        assert rank.urgency_score(hours) == expected


class TestOverduePenalty:
    @pytest.mark.parametrize(
        "hours,expected",
        [
            (EPS, 0),
            (0.0, 0),       # 恰到期：无惩罚（还没逾期满 24h）
            (-EPS, 0),
            (-24.0, 5),
            (-47.9, 5),
            (-48.0, 10),
            (-168.0, 30),   # 35 超上限，min 30 生效
            (-240.0, 30),
            (-10000.0, 30),
        ],
    )
    def test_penalty(self, hours, expected):
        assert rank.overdue_penalty(hours) == expected


class TestProgressBonus:
    @pytest.mark.parametrize("progress,expected", [(0, 0), (100, 0), (1, 8), (40, 8), (99, 8)])
    def test_bonus(self, progress, expected):
        assert rank.progress_bonus(progress) == expected


class TestRankScore:
    def test_a_level_week_vs_d_level_2h(self):
        """规格验收①：A 剩 7 天(=168h, 界上→20) 420 > D 剩 2h 150。"""
        a = rank.rank_score(level="A", end_at=end_in(168), now=NOW, progress=0)
        d = rank.rank_score(level="D", end_at=end_in(2), now=NOW, progress=0)
        assert a == 400 + 20
        assert d == 100 + 50
        assert a > d

    def test_d_level_2h_vs_30d(self):
        """验收②：同等级，越紧迫越靠前。"""
        d2 = rank.rank_score(level="D", end_at=end_in(2), now=NOW)
        d30 = rank.rank_score(level="D", end_at=end_in(30 * 24), now=NOW)
        assert d2 == 150 > d30 == 110

    def test_overdue_c_ranks_before_same_deadline_c(self):
        """验收③：C 逾期 48h 含 +10 惩罚，排在 1h 后到期（未逾期）的 C 之前。"""
        overdue = rank.rank_score(level="C", end_at=end_in(-48), now=NOW)
        due = rank.rank_score(level="C", end_at=end_in(1), now=NOW)
        assert overdue == 200 + 60 + 10
        assert due == 200 + 50  # h=1 ≤ 24 → urgency 50
        assert overdue > due

    def test_pinned_beats_level_a(self):
        """验收④：置顶 +10000 压过一切等级。"""
        pinned_d = rank.rank_score(level="D", end_at=end_in(30 * 24), now=NOW, pinned=True)
        unpinned_a = rank.rank_score(level="A", end_at=end_in(2), now=NOW)
        assert pinned_d >= 10000 + 110 > unpinned_a

    def test_progress_40_beats_0(self):
        """验收⑤：进行中 +8。"""
        p40 = rank.rank_score(level="B", end_at=end_in(48), now=NOW, progress=40)
        p0 = rank.rank_score(level="B", end_at=end_in(48), now=NOW, progress=0)
        assert p40 == p0 + 8

    def test_unknown_level_falls_back_to_c_weight(self):
        assert rank.rank_score(level="X", end_at=end_in(10), now=NOW) >= 200
