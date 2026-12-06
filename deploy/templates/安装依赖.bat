@echo off
setlocal
cd /d "%~dp0"
title AGENT-SETUP

echo ==================================================
echo   安装依赖（只需跑一次）
echo ==================================================
echo.

rem ── 找系统 Python ─────────────────────────────────────
rem 已有 .venv 就直接复用，不再重复建。
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY=%~dp0.venv\Scripts\python.exe"
    echo 发现已有虚拟环境，直接用它。
    goto :install
)

echo 正在查找系统 Python ...
where py >nul 2>nul
if not errorlevel 1 (
    set "BASE=py -3"
    goto :mkvenv
)
where python >nul 2>nul
if not errorlevel 1 (
    set "BASE=python"
    goto :mkvenv
)

echo [X] 没有找到 Python。
echo     去 python.org 装一个 3.10 以上的版本，安装时务必勾选
echo     "Add python.exe to PATH"，装完重开这个窗口再双击本文件。
echo.
pause
exit /b 1

:mkvenv
echo 用 %BASE% 建虚拟环境 ...
%BASE% -m venv "%~dp0.venv"
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo [X] 虚拟环境没建起来。把上面的报错发给我。
    pause
    exit /b 1
)
set "PY=%~dp0.venv\Scripts\python.exe"

:install
echo.
echo ── 升级 pip ──
"%PY%" -m pip install --upgrade pip

echo.
echo ── 安装 requirements.txt ──
"%PY%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo.
    echo [WARN] 直连 PyPI 失败，改用清华源重试一次...
    "%PY%" -m pip install -r "%~dp0requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple
)

echo.
echo ── 验证 ──
"%PY%" -c "import flask, requests, dotenv, websockets, PIL; print('OK flask/requests/dotenv/websockets/Pillow')"
if errorlevel 1 (
    echo.
    echo [X] 有依赖没装上。把上面那行报错发给你的编程 AI。
    pause
    exit /b 1
)

echo.
echo ==================================================
echo   装好了。下一步：用记事本打开 .env 填配置。
echo   至少填这两项：
echo       DEEPSEEK_API_KEY=你的key
echo       COMFYUI_ROOT=你的ComfyUI目录
echo ==================================================
echo.
pause
