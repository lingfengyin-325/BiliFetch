@echo off
cd /d "%~dp0"
title BiliFetch 一键启动

if not exist ".venv\Scripts\python.exe" call setup.bat
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 call setup.bat

set "PY=.venv\Scripts\python.exe"
set "SVCURL="

call :probe
if defined SVCURL (
  echo [OK] 本地服务已在运行
  goto :show
)

echo 正在启动本地服务...
set BILIFETCH_NO_OPEN=1
start "BiliFetch 服务" /min "%PY%" bilidl.py serve

rem 最多等 20 秒就绪：只认 /api/ping 身份，端口可能已从 8765 顺延
for /l %%i in (1,1,20) do (
  call :probe
  if defined SVCURL goto :show
  ping -n 2 127.0.0.1 >nul
)
echo 服务启动超时，请查看最小化窗口里的日志
set "SVCURL=http://127.0.0.1:8765/"
goto :help2

:show
if /i "%~1"=="nobrowser" goto :help
start "" "%SVCURL%"

:help2
:help
echo.
echo   控制台地址 : %SVCURL%
echo.
echo   首次安装浏览器插件(只需一次):
echo     1) 地址栏打开 edge://extensions
echo     2) 打开左下角 [开发人员模式]
echo     3) 点 [加载解压缩的扩展], 选择 extension 或 extension-standalone 文件夹
echo   之后点工具栏的 BiliFetch 图标即可一键下载
echo.
if /i "%~1"=="nobrowser" exit /b 0
ping -n 9 127.0.0.1 >nul
exit /b 0

:probe
set "SVCURL="
for /f "usebackq delims=" %%u in (`"%PY%" bilidl.py url 2^>nul`) do set "SVCURL=%%u"
exit /b 0
