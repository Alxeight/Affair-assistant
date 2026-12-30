"""时间工具（FR-CORE-03）。

三条硬规则：
1. 数据库一律存 UTC，且统一为 6 位微秒 + 固定 "+00:00" 后缀
   —— 因为 SQLite 以 TEXT 存储，`end_at <= :now` 是字符串比较，
      格式不统一会得到错误的比较结果。
2. API 出入参使用 ISO 8601 带时区偏移；省略时区按 DISPLAY_TIMEZONE 解释。
3. 后端永不做展示层格式化，展示交给前端。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Protocol, runtime_checkable

try:  # Windows 上 zoneinfo 依赖 tzdata 包；缺了就退化为固定时区
    from zoneinfo import ZoneInfo

    def _zone(name: str) -> tzinfo:
        try:
            return ZoneInfo(name)
        except Exception:  # pragma: no cover - 环境缺 tzdata 时兜底
            return _FIXED_ZONES.get(name, timezone(timedelta(hours=8)))

except ImportError:  # pragma: no cover
    def _zone(name: str) -> tzinfo:  # type: ignore[misc]
        return _FIXED_ZONES.get(name, timezone(timedelta(hours=8)))


_FIXED_ZONES = {
    "Asia/Shanghai": timezone(timedelta(hours=8), name="Asia/Shanghai"),
    "UTC": timezone.utc,
}

ISO_STORAGE_FORMAT = "%Y-%m-%dT%H:%M:%S.%f+00:00"


def _normalize(dt: datetime) -> datetime:
    """统一到 UTC 且补齐 6 位微秒（去掉 tzinfo 前的值不变）。"""
    if dt.tzinfo is None:
        raise ValueError("naive datetime 必须先绑定时区")
    return dt.astimezone(timezone.utc)


def to_utc(value: str | datetime, default_tz: str = "Asia/Shanghai") -> datetime:
    """把入参转成 UTC datetime；省略时区时按 default_tz 解释。"""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=_zone(default_tz))
        return _normalize(value)

    text = (value or "").strip()
    if not text:
        raise ValueError("时间不能为空")

    # Python 3.11+ 的 fromisoformat 支持 "Z" 与 "+08:00"
    normalized = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"无法解析的时间格式: {value!r}（应为 ISO 8601）") from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_zone(default_tz))
    return _normalize(dt)


def to_iso(dt: datetime) -> str:
    """UTC datetime → 数据库存储串（唯一合法格式）。"""
    utc = _normalize(dt)
    return utc.strftime(ISO_STORAGE_FORMAT)


def to_display(dt: datetime, tz: str = "Asia/Shanghai") -> str:
    """UTC datetime → 带偏移的展示串，供调试接口使用（非业务展示）。"""
    local = _normalize(dt).astimezone(_zone(tz))
    return local.isoformat(timespec="seconds")


def parse_storage(value: str) -> datetime:
    """解析数据库里的 UTC 串。"""
    return to_utc(value, default_tz="UTC")


def now_utc() -> datetime:
    """当前时刻（UTC）。业务代码请用 Clock 注入，方便测试造假时间。"""
    return datetime.now(timezone.utc)


@runtime_checkable
class Clock(Protocol):
    def now_utc(self) -> datetime: ...


class SystemClock:
    """生产用时钟。"""

    def now_utc(self) -> datetime:
        return now_utc()


class FakeClock:
    """测试用时钟：可冻结、可跳转，用来验证时间边界。"""

    def __init__(self, at: str | datetime = "2026-11-05T12:00:00+08:00") -> None:
        self._current = to_utc(at)

    def now_utc(self) -> datetime:
        return self._current

    def advance(self, *, hours: float = 0, minutes: float = 0, seconds: float = 0) -> datetime:
        self._current = self._current + timedelta(hours=hours, minutes=minutes, seconds=seconds)
        return self._current

    def set(self, at: str | datetime) -> datetime:
        self._current = to_utc(at)
        return self._current
