@echo off
cd /d "%~dp0"
title COMFYUI
set "AUTO_RUN="
if /i "%~1"=="auto" set "AUTO_RUN=1"

echo ==================================================
echo   ComfyUI  http://127.0.0.1:8188
echo ==================================================
echo.

rem ── 路径全部从 .env 读 ────────────────────────────────
rem 本包不写死任何本机路径。COMFYUI_ROOT 指的是「里面有 main.py 的那个目录」，
rem 不是 models 目录、也不是上层文件夹。填错会在下面直接报出来。
set "CFY_DIR="
set "CFY_PY="
set "CFY_ARGS="
if exist "%~dp0.env" (
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "COMFYUI_ROOT=" "%~dp0.env"') do set "CFY_DIR=%%~b"
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "COMFYUI_PYTHON=" "%~dp0.env"') do set "CFY_PY=%%~b"
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "COMFYUI_ARGS=" "%~dp0.env"') do set "CFY_ARGS=%%~b"
)

rem 没填就按最常见的安装位置猜一遍，猜不到再报错
if not defined CFY_DIR if exist "D:\ComfyUI\main.py" set "CFY_DIR=D:\ComfyUI"
if not defined CFY_DIR if exist "D:\AI\ComfyUI\main.py" set "CFY_DIR=D:\AI\ComfyUI"
if not defined CFY_DIR if exist "C:\ComfyUI\main.py" set "CFY_DIR=C:\ComfyUI"
if not defined CFY_DIR if exist "%USERPROFILE%\ComfyUI\main.py" set "CFY_DIR=%USERPROFILE%\ComfyUI"

rem ComfyUI 官方便携包自带 python_embeded；整合包/手动装的通常有 venv
if not defined CFY_PY if defined CFY_DIR if exist "%CFY_DIR%\python_embeded\python.exe" set "CFY_PY=%CFY_DIR%\python_embeded\python.exe"
if not defined CFY_PY if defined CFY_DIR if exist "%CFY_DIR%\venv\Scripts\python.exe" set "CFY_PY=%CFY_DIR%\venv\Scripts\python.exe"
if not defined CFY_PY set "CFY_PY=python"

if not defined CFY_DIR (
    echo [ERROR] 没找到 ComfyUI 目录。
    echo         用记事本打开本目录下的 .env，把这一行改成你的 ComfyUI 目录：
    echo             COMFYUI_ROOT=D:\ComfyUI
    echo         注意：目录里要能看到 main.py。
    if not defined AUTO_RUN pause
    exit /b 1
)
if not exist "%CFY_DIR%\main.py" (
    echo [ERROR] "%CFY_DIR%" 下面没有 main.py，COMFYUI_ROOT 填错了。
    if not defined AUTO_RUN pause
    exit /b 1
)

rem 启动参数默认只用最保守的两个：任何版本的 ComfyUI 都认。
rem 想加 --lowvram / --highvram 之类，写进 .env 的 COMFYUI_ARGS，不要改这个文件。
if not defined CFY_ARGS set "CFY_ARGS=--listen 127.0.0.1 --port 8188"
if not defined PYTORCH_CUDA_ALLOC_CONF set "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True"

echo   目录 : %CFY_DIR%
echo   解释器 : %CFY_PY%
echo   参数 : %CFY_ARGS%
echo.
echo   首次启动要加载模型，慢是正常的。窗口不要关。
echo.

cd /d "%CFY_DIR%"
"%CFY_PY%" main.py %CFY_ARGS%

echo.
echo [ComfyUI 已退出] 退出码 %ERRORLEVEL%
if not defined AUTO_RUN pause
