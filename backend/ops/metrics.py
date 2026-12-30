"""运行指标聚合（FR-OPS-02 §2.2.5 / `ops.metrics.get`）。

数据全部来自已落库的运行时表，不额外埋点：
    tool_audit_logs  请求量、错误率、P50/P95、慢调用
    ai_usage_logs    AI 调用次数、成功率、成本
    affairs          活跃/归档计数
    event_logs       事件积压参考
    backups          最近备份时间

缓存 60 秒（`dashboard_cache_ttl_sec`），由 EventBus 上任意事务/笔记事件触发失效
（见 `ops.invalidate_cache`）——「新建一条事务后看板计数 1 秒内更新」靠的是这个，
不是靠把 TTL 调小。
"""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core import timeutil

# 进程内缓存：key = 数据库路径 + 窗口参数。多进程各存一份，TTL 短，可接受。
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def invalidate_cache() -> None:
    """事件驱动失效。由 Container 订阅事务/笔记事件时调用。"""
    _CACHE.clear()


def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
    return float(ordered[idx])


def _db_path(settings: Any) -> Path | None:
    url = str(getattr(settings, "database_url", ""))
    if "///" not in url:
        return None
    raw = url.split("///", 1)[1]
    if raw.startswith("/") and ":" in raw[:3]:  # Windows: /C:/...
        raw = raw[1:]
    return Path(raw)


class MetricsService:
    def __init__(self, session: AsyncSession, *, clock: Any, settings: Any) -> None:
        self.session = session
        self.clock = clock
        self.settings = settings

    async def snapshot(self, *, window_hours: int = 1, use_cache: bool = True) -> dict[str, Any]:
        ttl = int(getattr(self.settings, "dashboard_cache_ttl_sec", 60))
        key = f"{getattr(self.settings, 'database_url', '')}|{window_hours}"
        if use_cache and ttl > 0:
            hit = _CACHE.get(key)
            if hit and (time.time() - hit[0]) < ttl:
                payload = dict(hit[1])
                payload["cached"] = True
                payload["cache_age_sec"] = round(time.time() - hit[0], 1)
                return payload

        payload = await self._collect(window_hours)
        if ttl > 0:
            _CACHE[key] = (time.time(), payload)
        payload = dict(payload)
        payload["cached"] = False
        return payload

    async def _collect(self, window_hours: int) -> dict[str, Any]:
        now = self.clock.now_utc()
        since = timeutil.to_iso(now - timedelta(hours=window_hours))
        since_24h = timeutil.to_iso(now - timedelta(hours=24))
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        rows = (
            await self.session.execute(
                text(
                    "SELECT result_code, elapsed_ms FROM tool_audit_logs "
                    "WHERE created_at >= :since"
                ),
                {"since": since},
            )
        ).all()
        latencies = [int(r[1] or 0) for r in rows]
        errors = sum(1 for r in rows if r[0] != "ok")
        slow_ms = int(getattr(self.settings, "slow_query_ms", 200))
        slow = sum(1 for ms in latencies if ms > slow_ms)

        ai = (
            await self.session.execute(
                text(
                    "SELECT COUNT(*), SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), "
                    "AVG(elapsed_ms) FROM ai_usage_logs WHERE created_at >= :since"
                ),
                {"since": since_24h},
            )
        ).one()
        ai_calls = int(ai[0] or 0)
        ai_ok = int(ai[1] or 0)

        cost = (
            await self.session.execute(
                text(
                    "SELECT "
                    "COALESCE(SUM(CASE WHEN created_at >= :month THEN cost ELSE 0 END), 0), "
                    "COALESCE(SUM(cost), 0) FROM ai_usage_logs"
                ),
                {"month": timeutil.to_iso(month_start)},
            )
        ).one()

        status_rows = (
            await self.session.execute(
                text("SELECT status, COUNT(*) FROM affairs GROUP BY status")
            )
        ).all()
        by_status = {r[0]: int(r[1]) for r in status_rows}

        backup_row = (
            await self.session.execute(
                text("SELECT COUNT(*), MAX(created_at) FROM backups")
            )
        ).one()

        db_path = _db_path(self.settings)
        db_bytes = db_path.stat().st_size if db_path and db_path.exists() else 0
        log_dir = Path(str(getattr(self.settings, "log_dir", "logs")))
        log_bytes = sum(p.stat().st_size for p in log_dir.glob("*.jsonl")) if log_dir.exists() else 0

        total = len(rows)
        error_rate = (errors / total) if total else 0.0
        p95 = _percentile(latencies, 95)
        ai_rate = (ai_ok / ai_calls) if ai_calls else 1.0

        alerts: list[dict[str, Any]] = []
        if error_rate > float(getattr(self.settings, "metrics_error_rate_alert", 0.05)):
            alerts.append({
                "metric": "error_rate", "value": round(error_rate, 4),
                "threshold": getattr(self.settings, "metrics_error_rate_alert", 0.05), "level": "WARN",
            })
        if p95 > float(getattr(self.settings, "metrics_p95_alert_ms", 300)):
            alerts.append({
                "metric": "tool_p95_ms", "value": p95,
                "threshold": getattr(self.settings, "metrics_p95_alert_ms", 300), "level": "WARN",
            })
        if ai_calls and ai_rate < 0.9:
            alerts.append({
                "metric": "ai_success_rate", "value": round(ai_rate, 4),
                "threshold": 0.9, "level": "WARN",
            })
        monthly_alert = float(getattr(self.settings, "ai_cost_monthly_alert", 50.0))
        if float(cost[0] or 0) > monthly_alert:
            alerts.append({
                "metric": "ai_cost_month", "value": round(float(cost[0] or 0), 2),
                "threshold": monthly_alert, "level": "WARN",
            })
        if db_bytes > 500 * 1024 * 1024:
            alerts.append({
                "metric": "db_bytes", "value": db_bytes,
                "threshold": 500 * 1024 * 1024, "level": "WARN",
            })

        return {
            "window_hours": window_hours,
            "generated_at": timeutil.to_iso(now),
            "requests": {
                "total": total,
                "errors": errors,
                "error_rate": round(error_rate, 4),
                "p50_ms": _percentile(latencies, 50),
                "p95_ms": p95,
                "slow_calls": slow,
                "slow_threshold_ms": slow_ms,
            },
            "ai": {
                "calls_24h": ai_calls,
                "success_rate": round(ai_rate, 4),
                "avg_elapsed_ms": round(float(ai[2] or 0), 1),
                "cost_today": round(float(cost[0] or 0), 4),
                "cost_total": round(float(cost[1] or 0), 4),
                "monthly_alert": monthly_alert,
            },
            "affairs": {
                "active": by_status.get("pending", 0) + by_status.get("active", 0),
                "archived": by_status.get("archived", 0),
                "deleted": by_status.get("deleted", 0),
                "total": sum(by_status.values()),
            },
            "storage": {
                "db_bytes": db_bytes,
                "db_mb": round(db_bytes / 1024 / 1024, 2),
                "log_bytes": log_bytes,
                "log_mb": round(log_bytes / 1024 / 1024, 2),
                "backups": int(backup_row[0] or 0),
                "last_backup_at": backup_row[1],
            },
            "alerts": alerts,
        }
