"""结构化 JSONL 日志器（06 文档 §2.2）。

设计取舍：用 ~120 行自实现替代 structlog，换取零依赖、字段完全可控。
强制字段：ts / level / logger / event / trace_id；外部调用必须带 duration_ms。
脱敏红线：api_key、authorization、password、token、secret 一律不落盘；
标题类字段仅 DEBUG 输出且截断 50 字符。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import trace

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
_SENSITIVE = ("api_key", "apikey", "authorization", "password", "secret", "token")
_TITLE_KEYS = ("title", "affair_title", "note_title")
_TRUNCATE_AT = 50

# ---------------------------------------------------------------------------
# 值级脱敏（M3 补丁 B5）
#
# 原实现只看键名：key 里带 api_key/token 才打码。但 M3 会把 Provider 的原始
# 请求/异常原文整体记一条（`error=str(exc)`、`body=payload`），密钥此时是
# **值里的一个子串**，键名完全正常 —— 于是 `Authorization: Bearer sk-…` 明文落盘。
# 这里补一层内容扫描，作为键名规则之后的兜底。
# ---------------------------------------------------------------------------
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "sk-***"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer ***"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|client[_-]?secret|password)"
            r"(\s*[:=]\s*)[\"']?[A-Za-z0-9._\-]{12,}[\"']?"
        ),
        r"\1\2***",
    ),
)
_MAX_SCRUB_DEPTH = 6

_config: dict[str, Any] = {
    "level": "INFO",
    "format": "json",
    "dir": None,          # None = 只输出到控制台
    "retention_days": 30,
    "enabled": True,
}
_lock = threading.Lock()
_last_cleanup_day: str | None = None


def configure(
    *,
    level: str = "INFO",
    log_format: str = "json",
    log_dir: str | os.PathLike[str] | None = None,
    retention_days: int = 30,
    enabled: bool = True,
) -> None:
    _config.update(
        level=level.upper(),
        format=log_format.lower(),
        dir=Path(log_dir) if log_dir else None,
        retention_days=retention_days,
        enabled=enabled,
    )
    if _config["dir"]:
        Path(_config["dir"]).mkdir(parents=True, exist_ok=True)


def _scrub_text(text: str) -> str:
    """把字符串里长得像密钥的片段替换掉（幂等：替换后的 *** 不再被匹配）。"""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def scrub_text(text: str) -> str:
    """公开脱敏入口：审计摘要、运维台展示等场景复用同一套红线。"""
    return _scrub_text(text)


def _scrub(value: Any, depth: int = 0) -> Any:
    """递归扫描值本身：str 走正则，dict/list 逐项下钻。"""
    if depth > _MAX_SCRUB_DEPTH:
        return "***"  # 异常深的结构不冒险，整块丢弃
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        return {k: _redact(str(k), _scrub(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item, depth + 1) for item in value]
    return value


def _redact(key: str, value: Any) -> Any:
    lowered = key.lower()
    if any(token in lowered for token in _SENSITIVE):
        return "***"
    scrubbed = _scrub(value)
    if lowered in _TITLE_KEYS and isinstance(scrubbed, str):
        return scrubbed[:_TRUNCATE_AT] + ("…" if len(scrubbed) > _TRUNCATE_AT else "")
    return scrubbed


def _cleanup_old_files(directory: Path, retention_days: int) -> None:
    global _last_cleanup_day
    today = datetime.now().strftime("%Y-%m-%d")
    if _last_cleanup_day == today:
        return
    _last_cleanup_day = today
    cutoff = datetime.now() - timedelta(days=retention_days)
    try:
        for path in directory.glob("app-*.jsonl"):
            try:
                stamp = datetime.strptime(path.stem.replace("app-", ""), "%Y-%m-%d")
            except ValueError:
                continue
            if stamp < cutoff:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def _emit(record: dict[str, Any]) -> None:
    if not _config["enabled"]:
        return
    if _LEVELS.get(record["level"], 20) < _LEVELS.get(_config["level"], 20):
        return

    with _lock:
        if _config["format"] == "console":
            extras = " ".join(
                f"{k}={v}" for k, v in record.items()
                if k not in {"ts", "level", "logger", "event"}
            )
            line = f"{record['ts'][11:23]} {record['level']:<5} {record['logger']:<22} {record['event']} {extras}"
            print(line, file=sys.stdout, flush=True)
            return

        payload = json.dumps(record, ensure_ascii=False, default=str)
        directory = _config["dir"]
        if directory is None:
            print(payload, file=sys.stdout, flush=True)
            return
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        _cleanup_old_files(directory, int(_config["retention_days"]))
        path = directory / f"app-{datetime.now().strftime('%Y-%m-%d')}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(payload + "\n")


class Logger:
    """点分式事件名 + 结构化字段。用法：log.info("tool.invoked", tool="affair.create")"""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def _log(self, level: str, event: str, /, **fields: Any) -> None:
        record: dict[str, Any] = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "level": level,
            "logger": self.name,
            "event": event,
            "trace_id": trace.get_trace_id(),
        }
        request_id = trace.get_request_id()
        if request_id:
            record["request_id"] = request_id
        for key, value in fields.items():
            record[key] = _redact(key, value)
        _emit(record)

    def debug(self, event: str, /, **fields: Any) -> None:
        self._log("DEBUG", event, **fields)

    def info(self, event: str, /, **fields: Any) -> None:
        self._log("INFO", event, **fields)

    def warn(self, event: str, /, **fields: Any) -> None:
        self._log("WARN", event, **fields)

    def error(self, event: str, /, **fields: Any) -> None:
        self._log("ERROR", event, **fields)


def get_logger(name: str) -> Logger:
    return Logger(name)
