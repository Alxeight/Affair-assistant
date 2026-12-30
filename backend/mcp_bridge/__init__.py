"""事务管家 MCP 桥（FR-IF-01）。

把已注册的 ToolGateway 工具，通过 MCP（Model Context Protocol）暴露给
任意 AI 客户端（WorkBuddy / Cursor / Claude Desktop …）。

分层：
    mcp_bridge.protocol        JSON-RPC 2.0 与 MCP 版本常量（纯格式）
    mcp_bridge.mapping         ToolSpec → MCP 工具定义（纯翻译）
    mcp_bridge.server          方法分发（initialize / tools.list / tools.call）
    mcp_bridge.backend_client  回打 REST 网关（HTTP 或进程内）
    mcp_bridge.stdio           stdio 传输主循环

**本包不含任何业务规则**：所有读写都经 ToolGateway 的鉴权、校验、幂等、
限流、审计五段流水线。因此「MCP 特权通道」在结构上不存在。
"""

from __future__ import annotations

from .server import McpServer

__all__ = ["McpServer"]
__version__ = "0.3.0-m2"
