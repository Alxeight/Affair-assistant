"""stdio 传输（MCP 标准传输之一）。

三条硬约束，任何一条破了客户端就会「连上但立刻挂」：
1. **stdout 只走协议**：一行一条 JSON，中间不能有任何 print / 日志 / 横幅；
2. **UTF-8**：Windows 控制台默认 GBK，中文入参会在解析前就乱码，必须显式 reconfigure；
3. **不回包给通知**：notification 没有 id，回了就是协议违规。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
from typing import Any

from . import mapping, protocol
from .backend_client import HttpBackendClient
from .server import McpServer


def _configure_stdio() -> tuple[io.TextIOBase, io.TextIOBase]:
    """把 stdin/stdout 强制成 UTF-8，并把真正的协议出口单独留下。

    返回 (stdin, protocol_out)。此后进程内任何 print 都会落到 stderr，
    不会污染协议流——这是本文件最重要的一行防御。
    """
    stdin = sys.stdin
    stdout = sys.stdout
    for stream, kwargs in (
        (stdin, {"encoding": "utf-8", "errors": "strict"}),
        (stdout, {"encoding": "utf-8", "newline": "\n", "errors": "strict"}),
    ):
        try:
            stream.reconfigure(**kwargs)  # type: ignore[union-attr]
        except (AttributeError, ValueError):  # pragma: no cover - 非标准流
            pass
    sys.stdout = sys.stderr
    return stdin, stdout


def _write(stream: io.TextIOBase, payload: dict[str, Any]) -> None:
    stream.write(protocol.dumps(payload) + "\n")
    stream.flush()


async def serve(
    server: McpServer,
    stdin: io.TextIOBase,
    stdout: io.TextIOBase,
    *,
    log: Any = None,
) -> int:
    """主循环：读一行 → 分发 → 写一行。顺序处理，一次一条。"""
    count = 0
    while True:
        line = await asyncio.to_thread(stdin.readline)
        if not line:
            if log:
                log.info("mcp.stdio.eof", messages=count)
            return 0
        line = line.strip()
        if not line:
            continue

        count += 1
        try:
            request = protocol.parse_message(line)
        except protocol.JsonRpcError as exc:
            _write(stdout, exc.to_response(None))
            if log:
                log.warn("mcp.stdio.parse_error", code=exc.code, reason=exc.message)
            continue

        if log:
            log.info("mcp.stdio.request", method=request.method, notification=request.notification)

        response = await server.handle(request)
        try:
            if response is not None:
                _write(stdout, response)
        except (BrokenPipeError, ValueError):  # 客户端已断开
            return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp_bridge",
        description="事务管家 MCP 桥（stdio）。请先启动 backend/run.bat。",
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="后端 REST 地址，默认 http://127.0.0.1:8000",
    )
    parser.add_argument(
        "--actor-id",
        default="ai:mcp-client",
        help="审计与限流用的调用方标识，默认 ai:mcp-client；initialize 时会被客户端名覆盖",
    )
    parser.add_argument(
        "--tools",
        default=",".join(mapping.DEFAULT_EXPOSED_PREFIXES),
        help="对外暴露的工具名前缀，逗号分隔，默认 affair.",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="单次后端调用超时（秒）")
    parser.add_argument("--log-level", default="INFO", help="日志级别（写文件与 stderr）")
    parser.add_argument("--quiet", action="store_true", help="不向 stderr 打印启动横幅")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    stdin, stdout = _configure_stdio()

    from core import logging as applog

    try:
        applog.configure(level=args.log_level, log_format="json", log_dir="logs")
        log = applog.get_logger("mcp.stdio")
    except Exception:  # pragma: no cover - 日志不可用不应阻断协议
        log = None

    prefixes = tuple(p.strip() for p in str(args.tools).split(",") if p.strip())
    backend = HttpBackendClient(args.base_url, timeout=args.timeout)
    server = McpServer(
        backend,
        actor_id=args.actor_id,
        exposed_prefixes=prefixes or mapping.DEFAULT_EXPOSED_PREFIXES,
    )

    # 独立进程必须显式引导一次：工具注册发生在 import 时
    from .bootstrap import ensure_tools_registered

    tool_count = ensure_tools_registered(log)

    if not args.quiet:
        print(
            f"[mcp_bridge] 已就绪：后端 {args.base_url} · 工具 {tool_count} 个 · "
            f"暴露前缀 {','.join(prefixes)} · 日志写 logs/",
            file=sys.stderr,
            flush=True,
        )
    if log:
        log.info("mcp.stdio.start", base_url=args.base_url, prefixes=list(prefixes), tools=tool_count)

    try:
        return asyncio.run(serve(server, stdin, stdout, log=log))
    except KeyboardInterrupt:  # pragma: no cover
        return 0
    except BrokenPipeError:  # pragma: no cover - 客户端提前关闭
        return 0
    finally:
        try:
            asyncio.run(backend.aclose())
        except Exception:  # pragma: no cover
            pass


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
