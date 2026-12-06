@echo off
setlocal
cd /d "%~dp0"
title SELF-CHECK

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [X] 还没装依赖：找不到 .venv\Scripts\python.exe
    echo     先双击 安装依赖.bat。
    echo.
    pause
    exit /b 1
)

"%PY%" "%~dp0自检.py"
echo.
pause
