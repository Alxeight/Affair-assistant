"""到期与开始提醒（FR-T-07）。

默认规则四条（§3.7.1）：
    end_due(end-24h) / end_due(end-1h) / overdue(end_at) / start_due(start_at)

重算时机（§3.7.2）：start_at / end_at / status 任一变更 → 先取消全部 pending，再按新时间重建。
重建时跳过 trigger_at 已在过去的规则——为「24h 前提醒」补发一条已经失去意义。

触发与去重（§3.7.3）：每 REMINDER_SCAN_INTERVAL_SEC 扫描 pending 且 trigger_at <= now；
命中即置 sent + 发 reminder.due 事件；同一 reminder 永不重复触发。

打扰控制（§3.7.4）：同一事务 5 分钟内最多 1 条（查该事务最近 sent_at 合并）；
静默时段只在 payload 标注 quiet，不阻断站内落库——浏览器通知降级由前端消费方决定。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta
from typing import Any

from core import event_names, timeutil
from core.logging import get_logger

from .models import Affair, Reminder
from .repository import ReminderRepository

MERGE_WINDOW_MINUTES = 5


@dataclass(slots=True)
class ReminderRule:
    type: str          # start_due / end_due / overdue
    base: str          # start_at / end_at
    offset_minutes: int  # 触发提前量（负数=提前）


def default_rules(settings: Any) -> list[ReminderRule]:
    rules: list[ReminderRule] = []
    if getattr(settings, "remind_end_24h", True):
        rules.append(ReminderRule("end_due", "end_at", -24 * 60))
    if getattr(settings, "remind_end_1h", True):
        rules.append(ReminderRule("end_due", "end_at", -60))
    if getattr(settings, "remind_overdue", True):
        rules.append(ReminderRule("overdue", "end_at", 0))
    if getattr(settings, "remind_start", True):
        rules.append(ReminderRule("start_due", "start_at", 0))
    return rules


async def rebuild_for(
    affair: Affair,
    *,
    session,
    settings: Any,
    now: datetime,
    ids_module,
) -> int:
    """删除未发送的 pending 并按新时间重建；返回新建条数。affair 不启用提醒时清零。"""
    # v1.0：直接用事务自身的归属，后台重建提醒时不依赖请求上下文
    repo = ReminderRepository(session, getattr(affair, "owner_id", "") or "")
    await repo.cancel_pending_for(affair.id, reason="rebuild")

    if not affair.reminders_enabled:
        return 0
    if affair.status not in ("pending", "active"):
        return 0

    created = 0
    for rule in default_rules(settings):
        base_iso = getattr(affair, rule.base)
        base = timeutil.to_utc(base_iso)
        trigger = base + timedelta(minutes=rule.offset_minutes)
        if trigger <= now:  # 已过期的规则不补发（失去意义的提醒是噪音）
            continue
        session.add(
            Reminder(
                id=ids_module.new_id(),
                affair_id=affair.id,
                type=rule.type,
                trigger_at=timeutil.to_iso(trigger),
                offset_minutes=rule.offset_minutes,
                status="pending",
            )
        )
        created += 1
    await session.flush()
    return created


def parse_quiet_hours(spec: str, tz_name: str = "Asia/Shanghai") -> tuple[dt_time, dt_time]:
    """'23:00-08:00' → (23:00, 08:00)。跨零点区间由 is_quiet 判定。"""
    try:
        start_s, end_s = spec.split("-", 1)
        h1, m1 = start_s.strip().split(":")
        h2, m2 = end_s.strip().split(":")
        return dt_time(int(h1), int(m1)), dt_time(int(h2), int(m2))
    except Exception:
        return dt_time(23, 0), dt_time(8, 0)


def is_quiet(now_local: datetime, quiet: tuple[dt_time, dt_time]) -> bool:
    """now_local 是展示时区的本地时刻。支持 23:00-08:00 这类跨零点区间。"""
    start, end = quiet
    t = now_local.time()
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end  # 跨零点


class ReminderScheduler:
    """后台扫描器：app lifespan 内启动，单 worker 内只有一个实例。"""

    def __init__(self, session_factory, *, clock, settings: Any, bus) -> None:
        self._session_factory = session_factory
        self._clock = clock
        self._settings = settings
        self._bus = bus
        self._task: asyncio.Task[Any] | None = None
        self._log = get_logger("affairs.reminders")

    async def scan_once(self) -> int:
        """一次扫描。返回本次实际触发条数（供测试与测试台直接调用）。"""
        now = self._clock.now_utc()
        quiet_spec = parse_quiet_hours(
            getattr(self._settings, "quiet_hours", "23:00-08:00"),
            getattr(self._settings, "display_timezone", "Asia/Shanghai"),
        )
        fired = 0
        async with self._session_factory() as session:
            repo = ReminderRepository(session)
            due_rows = await repo.due(now, limit=100)
            per_affair_sent: set[str] = set()
            for row in due_rows:
                if row.affair_id in per_affair_sent:
                    continue  # 同一批次内合并
                last_sent = await repo.last_sent_at(
                    row.affair_id, now, owner_id=getattr(row, "owner_id", "") or ""
                )
                if last_sent:
                    last_dt = timeutil.to_utc(last_sent)
                    if now - last_dt < timedelta(minutes=MERGE_WINDOW_MINUTES):
                        continue  # 5 分钟窗口内已推过
                row.status = "sent"
                row.sent_at = timeutil.to_iso(now)
                per_affair_sent.add(row.affair_id)
                fired += 1
                now_local = now.astimezone(timeutil._zone(self._settings.display_timezone))
                self._bus.publish(
                    event_names.REMINDER_DUE,
                    {
                        "reminder_id": row.id,
                        "affair_id": row.affair_id,
                        "type": row.type,
                        "channel": row.channel,
                        "quiet": is_quiet(now_local, quiet_spec),
                        "sent_at": row.sent_at,
                    },
                )
            if due_rows:
                await session.commit()
        return fired

    async def _loop(self) -> None:
        interval = int(getattr(self._settings, "reminder_scan_interval_sec", 60))
        try:
            while True:
                try:
                    await self.scan_once()
                except Exception as exc:  # noqa: BLE001 - 扫描失败不终止循环
                    self._log.error("reminder.scan_failed", error=str(exc))
                await asyncio.sleep(max(5, interval))
        except asyncio.CancelledError:  # pragma: no cover - 优雅退出
            raise

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
