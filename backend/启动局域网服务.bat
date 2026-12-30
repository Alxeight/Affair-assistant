@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
title 事务管家 - 局域网服务
cd /d "%~dp0"

echo.
echo  ==========================================================
echo    事务管家 · 局域网服务
echo  ==========================================================
echo.

if not exist ".venv\Scripts\python.exe" (
  echo  [错误] 当前目录下找不到 .venv\Scripts\python.exe
  echo         这个脚本必须放在 backend 目录里运行。
  goto :end
)

set "LANIP="
set "TOKEN="
set "ALT="
for /f "usebackq tokens=1,* delims==" %%a in (`".venv\Scripts\python.exe" scripts\lan_info.py`) do (
  if /i "%%a"=="IP" set "LANIP=%%b"
  if /i "%%a"=="TOKEN" set "TOKEN=%%b"
  if /i "%%a"=="ALT" set "ALT=%%b"
)

if not defined LANIP set "LANIP=127.0.0.1"

echo  手机 App 第一次打开时，填下面这两项：
echo.
echo      地址     http://!LANIP!:8000
echo      访问码   !TOKEN!
echo.
echo      整串     http://!LANIP!:8000^|!TOKEN!
echo.

rem 把整串放进剪贴板，方便发到微信再复制到手机
if defined TOKEN (
  <nul set /p "=http://!LANIP!:8000^|!TOKEN!" | clip >nul 2>&1
  if not errorlevel 1 echo   ^(这一整串已复制到剪贴板，可以直接发到手机微信^)
  echo.
)

if defined ALT (
  echo  说明：!ALT! 是虚拟网卡地址，一般不用管；
  echo        手机连不上时再换成它们试试。
  echo.
)

echo  ----------------------------------------------------------
echo   运维台（在这里看手机的操作日志）：
echo      http://127.0.0.1:8000/ops
echo      服务起来后会自动打开，没弹出来就手动复制这行到浏览器
echo.
echo   请注意：
echo     1. 第一次启动如果弹出 Windows 防火墙提示，必须点「允许访问」
echo     2. 这个窗口不能关，关掉手机就连不上
echo     3. 电脑休眠会断开，建议把电源选项里的睡眠改成「从不」
echo  ----------------------------------------------------------
echo.

rem 等 4 秒（服务起来之后）再打开运维台；token 直接带在地址里，免手动输入
if defined TOKEN (
  start "" /min powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 4; Start-Process 'http://127.0.0.1:8000/ops?t=!TOKEN!'"
) else (
  start "" /min powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 4; Start-Process 'http://127.0.0.1:8000/ops'"
)

".venv\Scripts\python.exe" run.py --host 0.0.0.0 --port 8000

echo.
echo  服务已停止。

:end
echo.
echo  按任意键关闭窗口...
pause >nul
exit /b 0
