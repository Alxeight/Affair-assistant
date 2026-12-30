"""ULID 生成与解析（FR-CORE-03）。

26 字符 Crockford Base32：前 10 字符 = 48 位毫秒时间戳，后 16 字符 = 80 位随机数。
保证单调：同一毫秒内生成的 ID，随机段 +1，使字典序严格等于创建顺序。

全系统唯一 ID 来源，禁止各处自行调用 uuid / 自增。
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

# Crockford Base32：去掉 I / L / O / U，避免人工抄写歧义
ENCODING = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
DECODING = {ch: i for i, ch in enumerate(ENCODING)}
ID_LENGTH = 26
_RAND_BITS = 80
_RAND_MAX = (1 << _RAND_BITS) - 1

_lock = threading.Lock()
_last_ms: int = -1
_last_rand: int = 0


def _encode(value: int, length: int) -> str:
    chars = []
    for shift in range(5 * (length - 1), -1, -5):
        chars.append(ENCODING[(value >> shift) & 0x1F])
    return "".join(chars)


def new_id() -> str:
    """生成单调递增的 ULID。线程安全。"""
    global _last_ms, _last_rand

    with _lock:
        now_ms = int(time.time() * 1000)
        # 系统时钟回拨时不允许倒退，压住时间戳保持单调
        if now_ms < _last_ms:
            now_ms = _last_ms

        if now_ms == _last_ms:
            rand = _last_rand + 1
            if rand > _RAND_MAX:                      # 同毫秒溢出（约 1.2e24 次，理论值）
                now_ms += 1
                rand = int.from_bytes(os.urandom(10), "big") & _RAND_MAX
        else:
            rand = int.from_bytes(os.urandom(10), "big") & _RAND_MAX

        _last_ms, _last_rand = now_ms, rand

    return _encode(now_ms, 10) + _encode(rand, 16)


def new_prefixed(prefix: str) -> str:
    """对外可读前缀（日志/调试用），如 req_01JA...；数据库内仍存纯 ULID。"""
    return f"{prefix}_{new_id()}"


def is_valid(value: str) -> bool:
    if not isinstance(value, str) or len(value) != ID_LENGTH:
        return False
    return all(ch in DECODING for ch in value.upper())


def timestamp_ms(value: str) -> int:
    """从 ULID 反解毫秒时间戳。"""
    if not is_valid(value):
        raise ValueError(f"非法 ULID: {value!r}")
    ts = 0
    for ch in value[:10]:
        ts = (ts << 5) | DECODING[ch]
    return ts


def created_at(value: str) -> datetime:
    """从 ULID 反解创建时刻（UTC）。"""
    return datetime.fromtimestamp(timestamp_ms(value) / 1000, tz=timezone.utc)


def reset_monotonic_state() -> None:
    """仅供测试重置内部状态。"""
    global _last_ms, _last_rand
    with _lock:
        _last_ms, _last_rand = -1, 0
