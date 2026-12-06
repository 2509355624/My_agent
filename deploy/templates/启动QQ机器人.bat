@echo off
setlocal
cd /d "%~dp0"
title QQBOT-ADAPTER

echo ==================================================
echo   QQ 机器人适配层（独立进程）
echo ==================================================
echo.
echo   前置条件：SnowLuma 已经启动并扫码登录。
echo   本窗口持续输出日志，不要关。SnowLuma 重启后本进程会自动重连。
echo.

set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY (
    echo [X] 还没装依赖：找不到 .venv\Scripts\python.exe
    echo     先双击 安装依赖.bat。
    pause
    exit /b 1
)

rem ── 看一眼 .env 的 QQ 段，把最容易配错的项直接摆在窗口上 ──
set "Q_ENABLE="
set "Q_WS="
if exist "%~dp0.env" (
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "QQ_ENABLE=" "%~dp0.env"') do set "Q_ENABLE=%%~b"
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "QQ_WS_URL=" "%~dp0.env"') do set "Q_WS=%%~b"
)
if /i "%Q_ENABLE%"=="false" (
    echo [X] .env 里 QQ_ENABLE=false，进程起来也会立刻退出。
    echo     改成 QQ_ENABLE=true 再试。
    echo.
    pause
    exit /b 1
)
if defined Q_WS echo   连接地址 : %Q_WS%
echo.

"%PY%" -m app.qq_bot
set "RC=%ERRORLEVEL%"

echo.
echo [进程已退出] 退出码 %RC%
if not "%RC%"=="0" echo              （非 0 说明启动或运行出错，看上面的日志）
echo.
echo   若提示「已有实例在运行」，说明旧进程还在，用任务管理器结束 python 进程后重试。
echo.
pause
