#!/usr/bin/env python3
"""单窗口实时日志：把 uvicorn 的 HTTP 请求行和业务事件合并显示。

为什么需要它：
    systemd 里 stdout/stderr 被 append 进了文件，业务日志（JSONL）又单独落文件，
    所以在服务器上"看不见请求"。这个脚本把两个文件同时跟住，在一个终端里滚。

用法：
    python3 logs.py                        # 跟默认目录 /var/log/affair-manager
    python3 logs.py --dir ./logs            # 跟本地开发目录
    python3 logs.py --lines 80              # 启动时先回显最后 80 行
    python3 logs.py --http-only             # 只看 HTTP 请求行
    python3 logs.py --app-only              # 只看业务事件（谁调了什么工具）
    python3 logs.py --no-color              # 关掉颜色（重定向到文件时）

退出：Ctrl+C
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
LEVEL_COLOR = {
    "DEBUG": "\033[2;37m",
    "INFO": "\033[36m",
    "WARN": "\033[33m",
    "ERROR": "\033[31m",
}
STATUS_COLOR = {"2": "\033[32m", "3": "\033[36m", "4": "\033[33m", "5": "\033[31m"}

# uvicorn 的 access 行： INFO:     203.0.113.10:52344 - "POST /api/v1/tools/invoke HTTP/1.1" 200 OK
ACCESS_RE = re.compile(r'^(?P<lvl>INFO|WARNING|ERROR):\s+(?P<rest>.*)$')
STATUS_RE = re.compile(r'"\s+(\d{3})')


class Tailer:
    """跟住一个文件：处理"每天换文件"和"被截断"两种情况。"""

    def __init__(self, resolver, label: str) -> None:
        self._resolver = resolver      # 返回当前应该跟的 Path
        self._label = label
        self._path: Path | None = None
        self._fh = None
        self._pos = 0

    def _open(self, path: Path, from_end: bool) -> None:
        self._close()
        try:
            fh = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            return
        self._fh = fh
        self._path = path
        if from_end:
            fh.seek(0, os.SEEK_END)
            self._pos = fh.tell()
        else:
            self._pos = 0

    def _close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh = None

    def prime(self, lines: int) -> list[str]:
        """先读出文件末尾若干行，用来开场回显。

        只从文件尾部回读一小段：日志跑几天后单个 jsonl 可能有几十 MB，
        整体 readlines() 会把内存和启动时间都拖垮。
        """
        path = self._resolver()
        if path is None or not path.exists():
            return []
        tail: list[str] = []
        if lines > 0:
            try:
                with path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    window = min(size, max(64 * 1024, lines * 512))
                    fh.seek(size - window)
                    chunk = fh.read(window)
                text = chunk.decode("utf-8", "replace")
                rows = text.splitlines()
                if window < size and rows:
                    rows = rows[1:]          # 从中间切进来，第一行是残行
                tail = rows[-lines:]
            except OSError:
                tail = []
        self._open(path, from_end=True)
        return tail

    def poll(self) -> list[str]:
        path = self._resolver()
        if path is None or not path.exists():
            self._close()
            return []
        # 换天了 / 换了文件 / 被 logrotate 重建
        if self._fh is None or path != self._path:
            self._open(path, from_end=False)
            return []
        if path.stat().st_size < self._pos:      # 被截断
            self._open(path, from_end=False)
            return []
        try:
            self._fh.seek(self._pos)
            out = self._fh.readlines()
            self._pos = self._fh.tell()
        except (OSError, ValueError):
            self._close()
            return []
        return out


def fmt_time(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp).strftime("%H:%M:%S")
    except (ValueError, TypeError):
        return "--:--:--"


def fmt_app_line(raw: str, color: bool) -> str | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError:
        return f"{DIM}[业务]{RESET} {raw}" if color else f"[业务] {raw}"
    if not isinstance(rec, dict):
        return raw

    ts = fmt_time(str(rec.get("ts", "")))
    level = str(rec.get("level", "INFO"))
    event = str(rec.get("event", ""))
    lc = LEVEL_COLOR.get(level, "") if color else ""

    extras = []
    for key, value in rec.items():
        if key in {"ts", "level", "logger", "event"}:
            continue
        if key == "trace_id":
            extras.append(f"trace={str(value)[-6:]}")
            continue
        if isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False)
        else:
            text = str(value)
        if len(text) > 120:
            text = text[:117] + "…"
        extras.append(f"{key}={text}")
    tail = (" " + " ".join(extras)) if extras else ""

    if color:
        return f"{DIM}{ts}{RESET} {lc}{level:<5}{RESET} {BOLD}{event:<26}{RESET}{tail}"
    return f"{ts} {level:<5} {event:<26}{tail}"


def fmt_http_line(raw: str, color: bool) -> str | None:
    line = raw.rstrip("\n")
    if not line.strip():
        return None
    if not color:
        return line
    m = ACCESS_RE.match(line)
    if not m:
        return f"{DIM}{line}{RESET}"
    lvl = m.group("lvl")
    rest = m.group("rest")
    lc = {"INFO": "\033[36m", "WARNING": "\033[33m", "ERROR": "\033[31m"}.get(lvl, "")
    sc = STATUS_RE.search(rest)
    colored = rest
    if sc:
        code = sc.group(1)
        cc = STATUS_COLOR.get(code[0], "")
        colored = rest[: sc.start(1)] + f"{cc}{BOLD}{code}{RESET}{rest[sc.end(1):]}"
    return f"{DIM}HTTP {RESET}{lc}{lvl:<5}{RESET} {colored}"


def banner(text: str, color: bool) -> str:
    line = f"── {text} ──"
    return f"{BOLD}{line}{RESET}" if color else line


def main() -> int:
    ap = argparse.ArgumentParser(description="事务管家实时日志")
    ap.add_argument("--dir", default="/var/log/affair-manager", help="日志目录")
    ap.add_argument("--lines", type=int, default=40, help="开场回显行数")
    ap.add_argument("--interval", type=float, default=0.25, help="轮询间隔（秒）")
    ap.add_argument("--http-only", action="store_true", help="只看 HTTP 请求")
    ap.add_argument("--app-only", action="store_true", help="只看业务事件")
    ap.add_argument("--no-color", action="store_true", help="关闭颜色")
    args = ap.parse_args()

    log_dir = Path(args.dir).expanduser().resolve()
    color = not args.no_color and sys.stdout.isatty()

    if not log_dir.is_dir():
        print(f"[X] 日志目录不存在：{log_dir}", file=sys.stderr)
        print("    用 --dir 指定实际目录，例如 --dir /opt/affair-manager/logs", file=sys.stderr)
        return 1

    stdout_log = log_dir / "stdout.log"
    stderr_log = log_dir / "stderr.log"

    def today_app() -> Path:
        return log_dir / f"app-{datetime.now().strftime('%Y-%m-%d')}.jsonl"

    http_tail = Tailer(lambda: stdout_log if stdout_log.exists() else None, "http")
    err_tail = Tailer(lambda: stderr_log if stderr_log.exists() else None, "err")
    app_tail = Tailer(today_app, "app")

    print(banner(f"事务管家 · 实时日志  {log_dir}", color))
    print(
        f"{DIM if color else ''}请求 = stdout.log   "
        f"业务 = app-*.jsonl   Ctrl+C 退出{RESET if color else ''}",
        flush=True,
    )

    if not args.app_only:
        for raw in http_tail.prime(args.lines):
            out = fmt_http_line(raw, color)
            if out:
                print(out, flush=True)
    if not args.http_only:
        for raw in app_tail.prime(args.lines):
            out = fmt_app_line(raw, color)
            if out:
                print(out, flush=True)
    print(banner("实时", color), flush=True)

    last_day = datetime.now().strftime("%Y-%m-%d")
    try:
        while True:
            today = datetime.now().strftime("%Y-%m-%d")
            if today != last_day:
                last_day = today
                print(banner(f"新的一天 {today}", color), flush=True)
            if not args.app_only:
                for raw in http_tail.poll():
                    out = fmt_http_line(raw, color)
                    if out:
                        print(out, flush=True)
                for raw in err_tail.poll():
                    text = raw.rstrip()
                    if text:
                        pre = "\033[31m[stderr]" if color else "[stderr]"
                        print(f"{pre} {text}{RESET if color else ''}", flush=True)
            if not args.http_only:
                for raw in app_tail.poll():
                    out = fmt_app_line(raw, color)
                    if out:
                        print(out, flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n已退出。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
