@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo.
echo   事务管家 · 内核层 M0  环境安装
echo   ------------------------------------
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo   [错误] 未找到 python，请先安装 Python 3.11+ 并勾选 Add to PATH
  pause
  exit /b 1
)

if exist ".venv" (
  echo   已存在 .venv，跳过创建。如需重建，请先删除该目录。
) else (
  echo   [1/3] 创建虚拟环境 ...
  python -m venv .venv || goto :fail
)

echo   [2/3] 安装依赖 ...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt -q || goto :fail

echo   [3/3] 初始化数据库 ...
if not exist ".env" copy ".env.example" ".env" >nul
".venv\Scripts\python.exe" -m alembic upgrade head || goto :fail

echo.
echo   完成。执行 run.bat 启动服务。
echo.
pause
exit /b 0

:fail
echo.
echo   [失败] 请检查网络或 Python 版本后重试。
pause
exit /b 1
