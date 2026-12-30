"""工具注册引导。

工具是**在模块导入时**通过 `@register_tool` 装饰器注册的（M0 的设计）。
FastAPI 进程里靠 `app.py` 的 `import affairs` 完成注册；MCP 桥是独立进程，
如果只 import 网关不 import 业务包，`registry.all_tools()` 会是空的——
表现就是「握手成功、tools/list 返回 0 个工具」，非常容易误判成协议问题。

所以这里显式做一次引导，且是幂等的。
"""

from __future__ import annotations

import importlib
from typing import Any

from gateway import registry

_BUSINESS_PACKAGES = ("selfcheck", "affairs")


def ensure_tools_registered(log: Any = None) -> int:
    """确保业务工具已注册，返回当前工具总数。"""
    if registry.all_tools():
        return len(registry.all_tools())

    for name in _BUSINESS_PACKAGES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - 缺一个包不应让整个桥起不来
            if log:
                log.error("mcp.bootstrap.failed", package=name, error=str(exc))

    total = len(registry.all_tools())
    if log:
        log.info("mcp.bootstrap.done", tools=total)
    return total


__all__ = ["ensure_tools_registered"]
