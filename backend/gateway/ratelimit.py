"""滑动窗口限流（FR-CORE-04 第④段）。

写操作 60 次/分钟/actor，读操作 300 次/分钟。
单进程内存实现 —— v1.0 单用户够用，但**必须锁单 worker**：
uvicorn --workers 4 时每个进程各算一份，实际放行量会变成 4 倍。
多 worker 方案（SQLite 计数表 / Redis）留到 v1.2。
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Deque


@dataclass(slots=True)
class LimitResult:
    allowed: bool
    used: int
    limit: int
    retry_after_sec: int = 0


class SlidingWindowLimiter:
    def __init__(self, *, write_limit: int = 60, read_limit: int = 300, window_sec: float = 60.0) -> None:
        self.write_limit = write_limit
        self.read_limit = read_limit
        self.window_sec = window_sec
        self._buckets: dict[str, Deque[float]] = {}

    def check(self, actor_key: str, *, is_write: bool) -> LimitResult:
        if self.write_limit <= 0 and self.read_limit <= 0:
            return LimitResult(True, 0, 0)

        limit = self.write_limit if is_write else self.read_limit
        key = f"{actor_key}|{'w' if is_write else 'r'}"
        now = time.monotonic()
        cutoff = now - self.window_sec

        bucket = self._buckets.setdefault(key, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        # 先判后记：被拒的请求一步都没执行，不该继续占用额度。
        # 若连拒绝也记账，「每秒探测一次配额是否恢复」这类重试会把窗口永久填满
        # （旧的每秒过期一条、新的每秒补一条，净持平），限流就从节流变成永久封禁：
        # 手机端断线重连、测试台连跑两轮，都会卡在这里再也恢复不了。
        if len(bucket) >= limit:
            retry_after = max(1, int(self.window_sec - (now - bucket[0])) + 1)
            return LimitResult(False, len(bucket), limit, retry_after)

        bucket.append(now)
        return LimitResult(True, len(bucket), limit)

    def reset(self) -> None:
        self._buckets.clear()

    def snapshot(self) -> dict[str, int]:
        now = time.monotonic()
        cutoff = now - self.window_sec
        return {
            key: sum(1 for ts in bucket if ts > cutoff)
            for key, bucket in self._buckets.items()
        }
