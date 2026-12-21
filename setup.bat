@echo off
cd /d "%~dp0"
set "VPY=.venv\Scripts\python.exe"

if not exist "%VPY%" goto make
"%VPY%" -c "import sys" >nul 2>&1
if errorlevel 1 goto rebuild
goto deps

:rebuild
if exist ".venv" (
  echo [提示] 现有 .venv 不可用^(搬迁或损坏^)，正在重建...
  rmdir /s /q .venv >nul 2>&1
)

:make
echo [1/2] 创建虚拟环境...
python -m venv .venv
if errorlevel 1 (
  echo 未找到 Python, 请先安装 Python 3.10+ 并勾选 Add to PATH
  pause
  exit /b 1
)

:deps
echo [2/2] 安装依赖(国内镜像)...
".venv\Scripts\python.exe" -m pip install -q -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
if errorlevel 1 (
  echo 依赖安装失败, 请检查网络后重试
  pause
  exit /b 1
)
echo 依赖就绪
pause
