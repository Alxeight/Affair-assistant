"""MCP 桥启动器（供 MCP 客户端以「脚本路径」方式拉起）。

为什么需要这个文件而不是让客户端跑 `python -m mcp_bridge`：
MCP 客户端（WorkBuddy / Cursor / Claude Desktop）拉起子进程时不保证工作目录，
而 `-m` 依赖 cwd 在 sys.path 上。用脚本绝对路径启动时 sys.path[0] 恒为
本文件所在目录（backend/），`mcp_bridge`、`core`、`gateway` 都能正常导入。

用法（mcp.json）：
    {
      "mcpServers": {
        "affairs-butler": {
          "command": "<backend>/.venv/Scripts/python.exe",
          "args": ["<backend>/mcp_server.py"]
        }
      }
    }
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from mcp_bridge.stdio import main  # noqa: E402 - 必须在 sys.path 修正之后导入

if __name__ == "__main__":
    raise SystemExit(main())
