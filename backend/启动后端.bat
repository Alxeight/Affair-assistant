@echo off
chcp 936 >nul
cd /d "%~dp0"
title 事务管家 - 后端服务 (端口 8000)

echo ============================================================
echo   事务管家 - 后端服务
echo ============================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo   [X] 缺少虚拟环境 .venv
    echo       请先双击 install.bat 安装依赖，再运行本文件。
    echo.
    pause
    exit /b 1
)

if not exist ".env" (
    echo   [X] 缺少 .env 配置文件
    echo       请复制 .env.example 为 .env，填好 API_TOKEN 后重试。
    echo.
    pause
    exit /b 1
)

echo   本机打开： http://127.0.0.1:8000/docs
echo   手机打开： http://本机IP:8000
echo.
echo   本机 IP（手机填这个地址加 :8000）：
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /c:"IPv4"') do echo      %%a
echo.
echo   停止服务：按 Ctrl+C，或直接关闭本窗口。
echo ------------------------------------------------------------
echo.

.venv\Scripts\python.exe run.py --host 0.0.0.0 --port 8000

echo.
echo ------------------------------------------------------------
echo   服务已退出，退出码 %errorlevel%
echo   若是端口被占用，请关掉旧的 python 进程后重试。
echo.
pause
