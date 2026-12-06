@echo off
setlocal
cd /d "%~dp0"
title LAUNCH-ALL

echo ==================================================
echo   一键启动全部
echo   ComfyUI + SnowLuma + 网页端 + QQ 机器人
echo ==================================================
echo.

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [X] 还没装依赖。先双击 安装依赖.bat，装完再来。
    echo.
    pause
    exit /b 1
)

rem ── 读 .env（只读启动要用的几项）────────────────────
set "Q_ENABLE="
set "COMFY_URL="
set "PROTO_PORT="
if exist "%~dp0.env" (
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "QQ_ENABLE=" "%~dp0.env"') do set "Q_ENABLE=%%~b"
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "COMFYUI_URL=" "%~dp0.env"') do set "COMFY_URL=%%~b"
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "QQ_WEBUI_PORT=" "%~dp0.env"') do set "PROTO_PORT=%%~b"
)
if not defined COMFY_URL set "COMFY_URL=http://127.0.0.1:8188"
if not defined PROTO_PORT set "PROTO_PORT=5099"

echo   配置确认：
echo     ComfyUI   : %COMFY_URL%
echo     SnowLuma  : http://127.0.0.1:%PROTO_PORT%
echo     QQ 机器人 : %Q_ENABLE%
echo.
echo   注意：QQ 必须用小号，且同一个号只能被 SnowLuma 接管一次。
echo.

rem ── [1/4] 清理旧的网页端 / 机器人窗口 ──────────────
echo [1/4] 清理旧进程
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":5174 " ^| findstr "LISTENING"') do (
    echo       结束网页端 PID %%a
    taskkill /PID %%a /F >nul 2>&1
)
taskkill /FI "WINDOWTITLE eq AGENT-WEB" /F >nul 2>&1
taskkill /FI "WINDOWTITLE eq QQBOT-ADAPTER" /F >nul 2>&1

rem ── [2/4] ComfyUI（8188 已在跑就不动，正在出的图不受影响）──
echo [2/4] ComfyUI
set "CFY_UP="
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":8188 " ^| findstr "LISTENING"') do set "CFY_UP=1"
if defined CFY_UP (
    echo       8188 已在监听，跳过启动
) else (
    start "COMFYUI" cmd /k "%~dp0启动ComfyUI.bat"
    echo       已在新窗口启动 ComfyUI
)

rem ── [3/4] SnowLuma + 网页端 ─────────────────────────
echo [3/4] SnowLuma + 网页端
set "PROTO_UP="
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":%PROTO_PORT% " ^| findstr "LISTENING"') do set "PROTO_UP=1"
if defined PROTO_UP (
    echo       %PROTO_PORT% 已在监听，跳过 SnowLuma
) else (
    start "SNOWLUMA" cmd /k "%~dp0启动SnowLuma.bat"
    echo       已在新窗口启动 SnowLuma
)
start "AGENT-WEB" cmd /k "%~dp0启动网页端.bat"
echo       已在新窗口启动网页端

rem ── [4/4] QQ 适配层 ────────────────────────────────
echo [4/4] QQ 机器人
if /i "%Q_ENABLE%"=="false" (
    echo       .env 里 QQ_ENABLE=false，跳过
) else (
    rem 给 SnowLuma 几秒把 WebSocket 端口拉起来，不然第一轮连接必然失败
    timeout /t 5 /nobreak >nul
    start "QQBOT-ADAPTER" cmd /k "%~dp0启动QQ机器人.bat"
    echo       已在新窗口启动 QQ 适配层
)

echo.
echo ==================================================
echo   四个窗口都起来了。逐个看它们有没有报错：
echo     COMFYUI        看到 "To see the GUI go to: http://127.0.0.1:8188"
echo     SNOWLUMA       浏览器开 http://127.0.0.1:%PROTO_PORT% 扫码登录
echo     AGENT-WEB      看到 "本机: http://127.0.0.1:5174"
echo     QQBOT-ADAPTER  看到 "已连接" 之类的日志
echo.
echo   网页端：http://127.0.0.1:5174
echo ==================================================
echo.
if not defined AUTO_RUN pause
