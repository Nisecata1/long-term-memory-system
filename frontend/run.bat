@echo off
setlocal
chcp 65001 >nul

set "FRONTEND_DIR=%~dp0"
if "%FRONTEND_DIR:~-1%"=="\" set "FRONTEND_DIR=%FRONTEND_DIR:~0,-1%"
for %%I in ("%FRONTEND_DIR%\..") do set "ROOT_DIR=%%~fI"
set "PYTHON_EXE=%FRONTEND_DIR%\.venv\Scripts\python.exe"

title 长期记忆网页客户端

if not exist "%PYTHON_EXE%" goto :missing_venv

set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "AUTO_SHOW="
set "PAUSE_ON_ERROR="
if "%~1"=="" set "AUTO_SHOW=--show"
if "%~1"=="" set "PAUSE_ON_ERROR=1"

pushd "%ROOT_DIR%"
if errorlevel 1 goto :chdir_failed

"%PYTHON_EXE%" -B -m frontend %AUTO_SHOW% %*
set "EXIT_CODE=%ERRORLEVEL%"
popd

if "%EXIT_CODE%"=="0" exit /b 0
if "%EXIT_CODE%"=="-1073741510" exit /b %EXIT_CODE%
echo.
echo [错误] 前端服务未能正常启动或异常退出（退出码：%EXIT_CODE%）。
if defined PAUSE_ON_ERROR pause
exit /b %EXIT_CODE%

:missing_venv
echo [错误] 未找到前端独立虚拟环境："%PYTHON_EXE%"
echo 请在项目根目录 "%ROOT_DIR%" 执行以下命令创建虚拟环境并安装依赖：
echo     python -m venv frontend\.venv
echo     .\frontend\.venv\Scripts\python.exe -m pip install -r frontend\requirements.txt
echo.
pause
exit /b 1

:chdir_failed
echo [错误] 无法切换到项目根目录："%ROOT_DIR%"
if defined PAUSE_ON_ERROR pause
exit /b 1
