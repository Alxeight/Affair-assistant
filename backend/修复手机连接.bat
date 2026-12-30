@echo off
chcp 936 >nul
setlocal
title 事务管家 - 修复手机连接

fltmc >nul 2>&1
if errorlevel 1 (
  echo.
  echo   需要管理员权限来调整防火墙，正在弹出授权窗口...
  echo   请在弹出的窗口里点「是」。
  echo.
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b 0
)

cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0修复手机连接.ps1"

echo.
echo   按任意键关闭 ...
pause >nul
exit /b 0
