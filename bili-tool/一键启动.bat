@echo off
cd /d "%~dp0"
title BiliFetch 一键启动
if not exist ".venv\Scripts\python.exe" call setup.bat
%SystemRoot%\System32\netstat.exe -an | %SystemRoot%\System32\findstr.exe /C:":8765" | %SystemRoot%\System32\findstr.exe /C:"LISTENING" >nul
if not errorlevel 1 (
  echo [OK] 本地服务已在运行
  goto show
)
echo 正在启动本地服务...
set BILIFETCH_NO_OPEN=1
start "BiliFetch 服务" /min ".venv\Scripts\python.exe" bilidl.py serve
ping -n 4 127.0.0.1 >nul
:show
if /i "%~1"=="nobrowser" goto help
start "" http://127.0.0.1:8765/
:help
echo.
echo   控制台地址 : http://127.0.0.1:8765/
echo   素材目录   : D:/素材       (可在页面里随时改)
echo.
echo   首次安装浏览器插件(只需一次):
echo     1) 地址栏打开 edge://extensions
echo     2) 打开左下角 [开发人员模式]
echo     3) 点 [加载解压缩的扩展], 选择本目录下的 extension 文件夹
echo   之后点工具栏的 BiliFetch 图标即可一键下载
echo.
if /i "%~1"=="nobrowser" exit /b 0
ping -n 9 127.0.0.1 >nul
