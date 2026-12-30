"""快捷录入解析器（FR-OPS-03 / `ops.parse.quick_input`）。

一条设计原则贯穿全文：**宁可不识别，也不猜错时间**（规格 2.3.2 最后一条）。
置信度低于阈值时不使用任何推断值，整句回退成标题，并明确告知「未识别」。

纯函数：不碰数据库、不依赖当前请求，因此可以被 REST / MCP / 单测三处共用。
时间基准固定 `Asia/Shanghai`（`settings.display_timezone` 可覆盖）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_LEVEL = "C"
DEFAULT_CATEGORY = "杂项"
DEFAULT_DURATION = timedelta(hours=24)

LEVELS = ("A", "B", "C", "D")
CATEGORIES = ("工作", "生活", "杂项")
WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

RE_ABS_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
RE_CN_DATE = re.compile(r"(\d{1,2})月(\d{1,2})[日号]?")
RE_MD = re.compile(r"(?<![\d-])(\d{1,2})-(\d{1,2})(?![\d-])")
RE_REL_DAY = re.compile(r"(大后天|后天|明天|今天)")
RE_WEEK = re.compile(r"(下)?周([一二三四五六日天])")
RE_REL_OFFSET = re.compile(r"(\d+)\s*(天|周|小时)(?:后|之后|以后)")
RE_HHMM = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
RE_CN_TIME = re.compile(r"(上午|早上|早晨|下午|晚上|中午|傍晚)?\s*(\d{1,2})\s*[点时](半|\d{1,2}分?)?")
RE_DURATION = re.compile(
    r"(?:用时|预计|耗时)?\s*(\d+(?:\.\d+)?)\s*(小时|分钟|min|h|m)(?![a-zA-Z])", re.I
)
RE_TAG = re.compile(r"#([^\s#]{1,20})")
RE_LEVEL_BRACKET = re.compile(r"[\[【(（]([ABCD])[\]】)）]")
RE_LEVEL_BANG = re.compile(r"!([ABCD])(?![A-Za-z])")
RE_LEVEL_CN = re.compile(r"([ABCD])\s*级")
RE_LEVEL_BARE = re.compile(r"(?:^|\s)([ABCD])(?:\s|$)")


@dataclass
class ParseResult:
    raw: str
    title: str
    level: str = DEFAULT_LEVEL
    category: str = DEFAULT_CATEGORY
    tags: list[str] = field(default_factory=list)
    start_at: str | None = None
    end_at: str | None = None
    duration_minutes: int | None = None
    confidence: float = 0.0
    matched: dict[str, str] = field(default_factory=dict)
    hints: list[str] = field(default_factory=list)
    low_confidence: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "title": self.title,
            "level": self.level,
            "category": self.category,
            "tags": self.tags,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "duration_minutes": self.duration_minutes,
            "confidence": round(self.confidence, 2),
            "matched": self.matched,
            "hints": self.hints,
            "low_confidence": self.low_confidence,
        }


def _cut(text: str, span: tuple[int, int]) -> str:
    start, end = span
    return (text[:start] + " " + text[end:]).strip()


def _clean_title(text: str) -> str:
    text = re.sub(r"\s{2,}", " ", text)
    # 剥掉被吃掉语法后残留的孤立标记（如 `#工作` 只走了 `#`、`!A` 只走了 `!`）
    return text.strip(" ，,、;；:：#!@")


def _parse_clock(token: str | None, hour: int, minute: int) -> tuple[int, int] | None:
    if token in ("下午", "晚上", "傍晚") and hour < 12:
        hour += 12
    if token == "中午" and hour < 11:
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def parse_quick_input(
    raw: str,
    *,
    now: datetime,
    timezone: str = "Asia/Shanghai",
    confidence_min: float = 0.6,
    default_duration_hours: int = 24,
) -> ParseResult:
    """把一句话解析成事务字段。now 必须是**带时区**的当前时刻。"""
    tz = ZoneInfo(timezone)
    local_now = now.astimezone(tz)
    text = (raw or "").strip()
    result = ParseResult(raw=text, title=text)
    if not text:
        result.low_confidence = True
        result.hints.append("内容为空")
        return result

    work = text
    base_date: datetime | None = None
    date_hit = ""
    clock_hit: tuple[int, int] | None = None

    # ① 绝对日期
    m = RE_ABS_DATE.search(work)
    if m:
        try:
            base_date = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=tz)
            date_hit = m.group(0)
            work = _cut(work, m.span())
        except ValueError:
            base_date = None
    if base_date is None:
        m = RE_CN_DATE.search(work)
        if m:
            try:
                base_date = datetime(local_now.year, int(m.group(1)), int(m.group(2)), tzinfo=tz)
                date_hit = m.group(0)
                work = _cut(work, m.span())
            except ValueError:
                base_date = None
    if base_date is None:
        m = RE_MD.search(work)
        if m:
            try:
                base_date = datetime(local_now.year, int(m.group(1)), int(m.group(2)), tzinfo=tz)
                date_hit = m.group(0)
                work = _cut(work, m.span())
            except ValueError:
                base_date = None

    # ② 相对日（今天/明天/后天/大后天）
    if base_date is None:
        m = RE_REL_DAY.search(work)
        if m:
            offset = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}[m.group(1)]
            base_date = (local_now + timedelta(days=offset)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            date_hit = m.group(0)
            work = _cut(work, m.span())

    # ③ 周（下周三 → 下一自然周的周三）
    if base_date is None:
        m = RE_WEEK.search(work)
        if m:
            target = WEEKDAY_MAP[m.group(2)]
            monday = (local_now - timedelta(days=local_now.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            delta = target - monday.weekday()
            if m.group(1):  # 下周
                delta += 7
            elif delta < local_now.weekday():
                delta += 7
            base_date = monday + timedelta(days=delta)
            date_hit = m.group(0)
            work = _cut(work, m.span())

    # ④ 相对偏移 N天后 / N小时后 / N周后
    m = RE_REL_OFFSET.search(work)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        if unit == "小时":
            target_dt = local_now + timedelta(hours=n)
            base_date = target_dt.replace(minute=0, second=0, microsecond=0)
            clock_hit = (target_dt.hour, target_dt.minute)
        else:
            days = n * 7 if unit == "周" else n
            base_date = (local_now + timedelta(days=days)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        date_hit = m.group(0)
        work = _cut(work, m.span())

    # ⑤ 时刻
    if clock_hit is None:
        m = RE_HHMM.search(work)
        if m:
            parsed = _parse_clock(None, int(m.group(1)), int(m.group(2)))
            if parsed:
                clock_hit = parsed
                work = _cut(work, m.span())
        if clock_hit is None:
            m = RE_CN_TIME.search(work)
            if m:
                hour = int(m.group(2))
                minute = 0
                if m.group(3):
                    minute = 30 if m.group(3) == "半" else int(m.group(3).rstrip("分"))
                parsed = _parse_clock(m.group(1), hour, minute)
                if parsed:
                    clock_hit = parsed
                    work = _cut(work, m.span())

    # ⑤' 只有时刻、没有日期：以今天为基准（date_hit 为空，因此过期会顺延）
    if clock_hit is not None and base_date is None:
        base_date = local_now.replace(hour=0, minute=0, second=0, microsecond=0)

    # ⑥ 时长
    duration = DEFAULT_DURATION
    m = RE_DURATION.search(work)
    if m:
        value = float(m.group(1))
        unit = m.group(2).lower()
        if unit in ("小时", "h"):
            duration = timedelta(hours=value)
        else:
            duration = timedelta(minutes=value)
        result.duration_minutes = int(duration.total_seconds() // 60)
        result.matched["duration"] = m.group(0).strip()
        work = _cut(work, m.span())

    # ⑦ 等级
    level = DEFAULT_LEVEL
    for pattern in (RE_LEVEL_BRACKET, RE_LEVEL_BANG, RE_LEVEL_CN, RE_LEVEL_BARE):
        m = pattern.search(work)
        if m:
            level = m.group(1)
            result.matched["level"] = m.group(0).strip()
            work = _cut(work, m.span())
            break

    # ⑧ 标签（必须先于分类：`#工作` 是标签而不是分类，否则「工作」被分类吃掉、只剩孤立的 #）
    tags = [t for t in RE_TAG.findall(work)]
    for tag in tags:
        work = work.replace(f"#{tag}", " ", 1)
    if tags:
        result.matched["tags"] = " ".join(f"#{t}" for t in tags)

    # ⑨ 分类（裸关键词匹配 工作/生活/杂项）
    category = DEFAULT_CATEGORY
    for name in CATEGORIES:
        if name in work:
            category = name
            result.matched["category"] = name
            work = work.replace(name, " ", 1)
            break

    # ⑩ 组装时间
    if base_date is not None:
        if clock_hit is not None:
            start = base_date.replace(hour=clock_hit[0], minute=clock_hit[1], second=0, microsecond=0)
        elif date_hit and base_date.date() != local_now.date():
            start = base_date.replace(hour=9, minute=0)
            result.hints.append("未指定时刻，按 09:00 起算")
        else:
            start = base_date.replace(hour=local_now.hour, minute=local_now.minute)
        result.start_at = start.isoformat()
        result.end_at = (start + duration).isoformat()
        if start < local_now and not date_hit:
            rolled = start + timedelta(days=1)
            result.start_at = rolled.isoformat()
            result.end_at = (rolled + duration).isoformat()
            result.hints.append("时间已过，已顺延至次日同一时刻")

    # ⑪ 置信度
    confidence = 0.5
    if date_hit or clock_hit:
        confidence += 0.30
        if date_hit and clock_hit:
            confidence += 0.05
    if "level" in result.matched:
        confidence += 0.10
    if "category" in result.matched:
        confidence += 0.06
    if tags:
        confidence += 0.06
    confidence = min(confidence, 0.98)
    result.confidence = confidence
    result.level = level
    result.category = category
    result.tags = tags

    if confidence < confidence_min:
        # 规格 2.3.2：不猜测。整句作标题，其余留默认，时间不填。
        result.low_confidence = True
        result.title = text
        result.level = DEFAULT_LEVEL
        result.category = DEFAULT_CATEGORY
        result.tags = []
        result.start_at = None
        result.end_at = None
        result.duration_minutes = None
        result.hints.append("未识别到时间/等级，已保留原句为标题")
        return result

    title = _clean_title(work)
    result.title = title or text
    if not title:
        result.hints.append("标题为空，已回退为原句")
    return result
