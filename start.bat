@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [1/2] 安装依赖
python -m pip install -r requirements.txt
if errorlevel 1 goto fail

if "%HOST%"=="" set HOST=127.0.0.1
if "%PORT%"=="" set PORT=5000

echo [2/2] 启动：http://%HOST%:%PORT%
echo       按 Ctrl+C 停止
python app.py
goto end

:fail
echo.
echo 依赖安装失败：检查 Python 是否已安装并加入 PATH
pause

:end
pause
