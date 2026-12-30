"""时间规范（FR-CORE-03 §3.3.2）。

核心断言：+08:00 入参落库必须变成 +00:00，且格式统一为 6 位微秒
—— 否则 SQLite 的字符串比较会给出错误结果。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core import timeutil


def test_shanghai_input_stored_as_utc() -> None:
    utc = timeutil.to_utc("2026-10-28T18:00:00+08:00")
    assert timeutil.to_iso(utc) == "2026-10-28T10:00:00.000000+00:00"


def test_naive_input_uses_default_timezone() -> None:
    utc = timeutil.to_utc("2026-10-28 18:00:00", default_tz="Asia/Shanghai")
    assert timeutil.to_iso(utc) == "2026-10-28T10:00:00.000000+00:00"


def test_z_suffix_supported() -> None:
    utc = timeutil.to_utc("2026-10-28T10:00:00Z")
    assert utc.tzinfo == timezone.utc
    assert timeutil.to_iso(utc).startswith("2026-10-28T10:00:00")


def test_storage_format_is_fixed_width() -> None:
    """字符串比较依赖等长：必须恒为 6 位微秒 + '+00:00'。"""
    samples = [
        "2026-01-01T00:00:00+08:00",
        "2026-06-15T08:30:00Z",
        "2026-12-31T23:59:59.123456+00:00",
    ]
    values = [timeutil.to_iso(timeutil.to_utc(s)) for s in samples]
    assert all(len(v) == len(values[0]) for v in values)
    assert all(v.endswith("+00:00") for v in values)
    assert values == sorted(values)      # 等长格式下，字典序 = 时间序


def test_lexicographic_order_matches_time_order() -> None:
    early = timeutil.to_iso(timeutil.to_utc("2026-11-05T09:00:00+08:00"))
    late = timeutil.to_iso(timeutil.to_utc("2026-11-05T10:00:00+08:00"))
    assert early < late


def test_display_converts_back() -> None:
    utc = timeutil.to_utc("2026-10-28T10:00:00+00:00")
    assert timeutil.to_display(utc, "Asia/Shanghai") == "2026-10-28T18:00:00+08:00"


def test_invalid_input_rejected() -> None:
    with pytest.raises(ValueError):
        timeutil.to_utc("昨天下午")
    with pytest.raises(ValueError):
        timeutil.to_utc("")


def test_fake_clock_crosses_deadline() -> None:
    clock = timeutil.FakeClock("2026-11-05T09:00:00+08:00")
    deadline = timeutil.to_utc("2026-11-05T10:00:00+08:00")
    assert clock.now_utc() < deadline
    clock.advance(hours=1)
    assert clock.now_utc() == deadline
    assert isinstance(clock.now_utc(), datetime)
