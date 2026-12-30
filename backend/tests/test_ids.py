"""ULID：格式、字符集、单调性、时间反解（FR-CORE-03 §3.3.1）。"""

from __future__ import annotations

from core import ids


def test_format_is_26_crockford_chars() -> None:
    value = ids.new_id()
    assert len(value) == 26
    assert ids.is_valid(value)
    assert all(ch in ids.ENCODING for ch in value)
    # 易混字符不得出现
    assert not set("ILOU").intersection(value)


def test_strictly_increasing_under_burst() -> None:
    """同毫秒批量生成（子事务 / AI 批量创建）时，字典序必须等于创建序。"""
    ids.reset_monotonic_state()
    batch = [ids.new_id() for _ in range(2000)]
    assert all(a < b for a, b in zip(batch, batch[1:]))
    assert len(set(batch)) == len(batch)


def test_timestamp_is_decodable() -> None:
    value = ids.new_id()
    ts = ids.timestamp_ms(value)
    created = ids.created_at(value)
    assert created.tzinfo is not None
    assert abs(created.timestamp() * 1000 - ts) < 1


def test_prefixed_and_invalid() -> None:
    prefixed = ids.new_prefixed("req")
    assert prefixed.startswith("req_")
    assert ids.is_valid(prefixed.split("_", 1)[1])
    assert not ids.is_valid("too-short")
    assert not ids.is_valid("I" * 26)          # I/L/O/U 不在 Crockford 字符集内
