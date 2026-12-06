@echo off
setlocal
cd /d "%~dp0"
title AGENT-WEB

echo ==================================================
echo   管理页 + 聊天 + 跑图台   http://127.0.0.1:5174
echo ==================================================
echo.

set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0venv\Scripts\python.exe" set "PY=%~dp0venv\Scripts\python.exe"
if not defined PY (
    echo [X] 还没装依赖：找不到 .venv\Scripts\python.exe
    echo     先双击 安装依赖.bat。
    echo.
    pause
    exit /b 1
)

"%PY%" -c "import flask" >nul 2>nul
if errorlevel 1 (
    echo [X] 虚拟环境里没有 flask，依赖没装全。
    echo     重新双击 安装依赖.bat。
    echo.
    pause
    exit /b 1
)

echo   本窗口就是服务本体，关掉即停止。
echo.
rem 服务是前台跑的，所以浏览器要延迟几秒再开，否则打开就是「无法访问」。
rem 用 explorer 打开可避开 start 的引号嵌套问题。
start "" /min cmd /c "timeout /t 5 /nobreak >nul & explorer http://127.0.0.1:5174"
"%PY%" agent.py

echo.
echo [已退出] 退出码 %ERRORLEVEL%
pause
