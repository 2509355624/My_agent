@echo off
chcp 65001 >nul
setlocal

rem 目的：让这台机器开机后自动用 gjl 登录进桌面，不再停在锁屏等人输密码。
rem 这样「断电/异常重启 → 服务自动起来」才成立：MyAgent启动控制台 是登录触发的。
rem 用法：双击本文件，UAC 点「是」，按提示输入开机密码（账户本来就没密码就直接回车）。

net session >nul 2>&1
if errorlevel 1 (
  echo 正在请求管理员权限...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b 0
)

echo ============================================================
echo  开启 Windows 自动登录（本地账户 gjl）
echo  这会写 4 个注册表值，并把「快速设置里的无密码选项」恢复出来
echo ============================================================
echo.

set "PWD="
set /p PWD=请输入开机密码（没有密码就直接回车）: 

reg add "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v AutoAdminLogon /t REG_SZ /d 1 /f
reg add "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v DefaultUserName /t REG_SZ /d gjl /f
reg add "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v DefaultPassword /t REG_SZ /d "%PWD%" /f
reg add "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device" /v DevicePasswordLessBuildVersion /t REG_DWORD /d 0 /f

echo.
echo 当前值：
reg query "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v AutoAdminLogon
reg query "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v DefaultUserName
echo.
echo 完成。请重启一次验证：正常应该直接进桌面，不再停在锁屏。
echo 如果重启后仍然停在锁屏，多半是密码没对上——再双击本文件重输一次。
echo 想撤销：把 AutoAdminLogon 改成 0 即可（或用 netplwiz 取消勾选）。
pause
