@echo off
setlocal
cd /d "%~dp0"
rem --- venv python auto-detect: desktop my_env / laptop confyui_env ---
set "PY="
if not defined PY if exist "D:\AI\my_env\Scripts\python.exe" set "PY=D:\AI\my_env\Scripts\python.exe"
if not defined PY if exist "D:\AI\confyui_env\Scripts\python.exe" set "PY=D:\AI\confyui_env\Scripts\python.exe"
if not defined PY if exist "D:\AI\comfy_env\Scripts\python.exe" set "PY=D:\AI\comfy_env\Scripts\python.exe"
if not defined PY set "PY=python"
rem 这个标题是一键脚本识别并结束上一个实例的标记，不要改
title QQBOT-ADAPTER

echo ==================================================
echo   QQ 机器人适配层  ^(独立进程^)
echo ==================================================
echo.
echo   前置: NapCat 已在运行并完成登录
echo         启动命令 D:\AI\NapCat\启动NapCat.bat
echo.
echo   本窗口持续输出日志，请勿关闭。
echo   NapCat 重启后本进程会自动重连，无需手动重启。
echo.

if not exist "%PY%" (
    echo [ERROR] 找不到 Python:
    echo         %PY%
    pause
    exit /b 1
)

echo [1/2] 清理旧的 QQ 适配层进程
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ts = Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match '(^|\s)-m\s+app\.qq_bot(\s|$)' }; if ($ts) { foreach ($t in $ts) { Write-Host ('      结束旧进程 PID ' + $t.ProcessId); Stop-Process -Id $t.ProcessId -Force -ErrorAction SilentlyContinue } } else { Write-Host '      没有旧进程' }"
ping -n 2 127.0.0.1 >nul
echo [2/2] 启动 QQ 适配层
echo.

%PY% -m app.qq_bot
set "RC=%ERRORLEVEL%"

echo.
echo [进程已退出] 退出码 %RC%
if not "%RC%"=="0" echo              ^(非 0 说明启动或运行出错，看上面的日志^)
echo.
echo   提示: 本脚本启动前会自动结束旧的 QQ 适配层进程；
echo         要整套重启（网页端 + 协议端 + 本适配层），请用 一键启动全部.bat。
echo.
pause
