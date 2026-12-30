@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo   [提示] 未找到运行环境，先运行 install.bat
  pause
  exit /b 1
)

echo.
echo   事务管家 · 工程化运行态 M5（M0-M5 六层全量）
echo   接口文档  http://127.0.0.1:8000/docs
echo   运行状态  http://127.0.0.1:8000/api/v1/ops/status
echo   MCP 调试  POST http://127.0.0.1:8000/api/v1/mcp/rpc
echo   测试台    03_便携测试台\M5_工程化测试台.html（双击即用）
echo   关闭本窗口即停止服务
echo.

".venv\Scripts\python.exe" run.py --port 8000
if errorlevel 1 (
  echo.
  echo   [端口被占用时可换端口]  .venv\Scripts\python.exe run.py --port 8001
  echo   [或自动找空端口]        .venv\Scripts\python.exe run.py --auto-port
  echo.
)
pause
