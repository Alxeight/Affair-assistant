@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem MCP 桥（stdio）。它不是给人直接用的——由 MCP 客户端拉起。
rem 手工调试时：在本窗口敲 JSON-RPC（一行一条），或运行 测试工具/M2接口测试台.html。

if not exist ".venv\Scripts\python.exe" (
  echo   [提示] 未找到运行环境，先运行 install.bat
  pause
  exit /b 1
)

echo.
echo   事务管家 · MCP 桥（stdio / JSON-RPC）
echo   前提：另一个窗口已启动 run.bat（后端 127.0.0.1:8000）
echo   输入示例：
echo     {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}
echo     {"jsonrpc":"2.0","id":2,"method":"tools/list"}
echo     {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"affair.query","arguments":{"limit":3}}}
echo.
echo   注意：本窗口的 stdout 是协议通道，只有 JSON 才会被回应。
echo.

".venv\Scripts\python.exe" mcp_server.py
pause
