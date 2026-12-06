@echo off
cd /d "%~dp0"
title SNOWLUMA
set "AUTO_RUN="
if /i "%~1"=="auto" set "AUTO_RUN=1"

echo ==================================================
echo   SnowLuma  协议端  http://127.0.0.1:5099
echo ==================================================
echo.

rem SnowLuma 是把 QQ 桌面版当壳用的：先开 QQ，再跑它注入。
rem 两个路径都从 .env 读：SNOWLUMA_DIR / QQ_EXE
set "SL_DIR="
set "QQ_EXE="
if exist "%~dp0.env" (
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "SNOWLUMA_DIR=" "%~dp0.env"') do set "SL_DIR=%%~b"
    for /f "tokens=1,* delims==" %%a in ('findstr /i /b "QQ_EXE=" "%~dp0.env"') do set "QQ_EXE=%%~b"
)
if not defined SL_DIR if exist "D:\SnowLuma\index.mjs" set "SL_DIR=D:\SnowLuma"
if not defined SL_DIR if exist "D:\AI\SnowLuma\index.mjs" set "SL_DIR=D:\AI\SnowLuma"
if not defined SL_DIR if exist "C:\SnowLuma\index.mjs" set "SL_DIR=C:\SnowLuma"
if not defined QQ_EXE if exist "C:\Program Files\Tencent\QQNT\QQ.exe" set "QQ_EXE=C:\Program Files\Tencent\QQNT\QQ.exe"
if not defined QQ_EXE if exist "D:\Program Files\Tencent\QQNT\QQ.exe" set "QQ_EXE=D:\Program Files\Tencent\QQNT\QQ.exe"

if not defined SL_DIR (
    echo [ERROR] 没找到 SnowLuma 目录。
    echo         用记事本打开 .env，把这一行改成你解压 SnowLuma 的目录：
    echo             SNOWLUMA_DIR=D:\SnowLuma
    echo         目录里要能看到 index.mjs 和 node.exe。
    if not defined AUTO_RUN pause
    exit /b 1
)
if not exist "%SL_DIR%\index.mjs" (
    echo [ERROR] "%SL_DIR%" 下面没有 index.mjs，SNOWLUMA_DIR 填错了。
    if not defined AUTO_RUN pause
    exit /b 1
)
if not exist "%SL_DIR%\node.exe" (
    echo [ERROR] "%SL_DIR%" 下面没有 node.exe。
    echo         请从 SnowLuma 的 GitHub Releases 下载完整包重新解压，不要只复制 index.mjs。
    if not defined AUTO_RUN pause
    exit /b 1
)

echo   SnowLuma : %SL_DIR%
if defined QQ_EXE echo   QQ       : %QQ_EXE%
echo.
echo   [1/2] 打开 QQ ...
if defined QQ_EXE (
    if exist "%QQ_EXE%" (
        start "" "%QQ_EXE%"
        rem 等 QQ 主进程起来再注入，太早会找不到窗口
        timeout /t 6 /nobreak >nul
    ) else (
        echo         [WARN] .env 里的 QQ_EXE 指向的文件不存在，跳过自动开 QQ。
    )
) else (
    echo         [WARN] 没配置 QQ_EXE，请你手动打开 QQ 并登录。
)
echo.
echo   [2/2] 启动 SnowLuma ...
echo         首次使用请在浏览器打开 http://127.0.0.1:5099 扫码登录。
echo         本窗口不要关，关了就断线。按 Ctrl+C 退出。
echo.
pushd "%SL_DIR%"
"%SL_DIR%\node.exe" "%SL_DIR%\index.mjs"
popd

echo.
echo [SnowLuma 已退出] 退出码 %ERRORLEVEL%
if not defined AUTO_RUN pause
