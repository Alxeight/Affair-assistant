"""启动入口。

    python run.py                 # 默认 127.0.0.1:8000
    python run.py --port 8800     # 换端口
    python run.py --auto-port     # 8000 被占就自动往后找一个空端口

单 worker 是硬约束：限流计数与幂等内存状态都在进程内，
多个 worker 会让"60 次/分钟"变成 60×N。多进程方案留到 v1.2。
"""

from __future__ import annotations

import argparse
import locale
import os
import socket
import subprocess
import sys

import uvicorn

from app import create_app

PORT_SCAN_LIMIT = 20


def _is_free(host: str, port: int) -> bool:
    """能不能绑上——绑不上就说明有人占着。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _run_text(cmd: list[str]) -> str:
    """跑一个命令行小工具拿文本。

    不能用 text=True：中文 Windows 的 netstat / tasklist 输出是 GBK，
    而 UTF-8 模式下 Python 会按 utf-8 解码，读线程直接崩、stdout 变 None。
    这里拿字节自己按候选编码降级解，解不出来也不抛异常。
    """
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    raw = proc.stdout or b""
    candidates = ("utf-8", locale.getpreferredencoding(False), "gbk", "latin-1")
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return ""


def _pids_on_port(port: int) -> list[str]:
    """找出监听该端口的进程号。找不到就返回空列表。"""
    pids: list[str] = []
    if os.name == "nt":
        out = _run_text(["netstat", "-ano", "-p", "TCP"])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3].upper() == "LISTENING":
                pids.append(parts[4])
    else:
        out = _run_text(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"])
        pids = [line.strip() for line in out.splitlines() if line.strip()]
    return sorted(set(pids))


def _process_name(pid: str) -> str:
    if os.name == "nt":
        out = _run_text(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"]).strip()
        first = out.splitlines()[0] if out else ""
        return first.split('","')[0].strip('"') or "未知进程"
    return _run_text(["ps", "-p", pid, "-o", "comm="]).strip() or "未知进程"


def _print_conflict(host: str, port: int) -> None:
    pids = _pids_on_port(port)
    if os.name == "nt":
        kill_cmd = "taskkill /PID {pid} /F"
        probe_cmd = f"netstat -ano | findstr :{port}"
    else:
        kill_cmd = "kill -9 {pid}"
        probe_cmd = f"lsof -nP -iTCP:{port} -sTCP:LISTEN"

    print(f"\n  [启动失败] {host}:{port} 已被占用。", file=sys.stderr)
    if pids:
        for pid in pids:
            print(f"  占用进程：PID {pid}（{_process_name(pid)}）", file=sys.stderr)
        print("\n  三种处理方式，任选其一：", file=sys.stderr)
        print(f"    1) 先停掉旧进程：  {kill_cmd.format(pid=pids[0])}", file=sys.stderr)
        print(f"    2) 换个端口启动：  python run.py --port {port + 1}", file=sys.stderr)
        print("    3) 自动找空端口：  python run.py --auto-port", file=sys.stderr)
    else:
        print("  没查到占用进程号（可能权限不足，或该端口处于保留状态）。", file=sys.stderr)
        print(f"    自查命令：{probe_cmd}", file=sys.stderr)
        print(f"    换端口：  python run.py --port {port + 1}", file=sys.stderr)
    print(
        "\n  提示：多数情况是上一次启动的服务没关掉（关掉终端窗口不算结束进程）。\n",
        file=sys.stderr,
    )


def _pick_port(host: str, port: int) -> int:
    for candidate in range(port, port + PORT_SCAN_LIMIT):
        if _is_free(host, candidate):
            if candidate != port:
                print(f"  {port} 被占用，改用 {candidate}。", flush=True)
            return candidate
    print(f"  {port}~{port + PORT_SCAN_LIMIT - 1} 全部被占用，请手动指定 --port。", file=sys.stderr)
    raise SystemExit(2)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动事务管家（内核层 + 事务引擎 + AI 接口层 + 运维层）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--auto-port", action="store_true", help="端口被占用时自动顺延找空端口")
    args = parser.parse_args()

    port = _pick_port(args.host, args.port) if args.auto_port else args.port
    if not args.auto_port and not _is_free(args.host, port):
        _print_conflict(args.host, port)
        raise SystemExit(2)

    app = create_app()
    print(
        f"\n  事务管家 · 工程化运行态 M5（REST + MCP 双通道）"
        f"\n  接口文档  http://{args.host}:{port}/docs"
        f"\n  运行状态  http://{args.host}:{port}/api/v1/ops/status"
        f"\n  MCP 调试  POST http://{args.host}:{port}/api/v1/mcp/rpc"
        f"\n  MCP 真机  python mcp_server.py（stdio，给 WorkBuddy / Cursor 用）\n",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=port, log_level=args.log_level, workers=1)


if __name__ == "__main__":
    main()
