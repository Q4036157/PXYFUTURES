@echo off
setlocal
chcp 65001 >nul

set "ROOT=%~dp0.."
set "BACKEND=%ROOT%\backend"
set "FRONTEND=%ROOT%\frontend"
set "PYTHON=%BACKEND%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%LocalAppData%\Programs\Python\Python312\python.exe"

if not exist "%PYTHON%" (
    echo 未找到 Python 环境: %PYTHON%
    pause
    exit /b 1
)

echo 正在启动智能期货开发与远程体验环境...
echo - 后端端口: 127.0.0.1:3022
echo - 前端端口: 127.0.0.1:3021 (路径 /futures-app/)
echo 说明: 手动启动不会触发 30 分钟无人自动关闭，关闭各自窗口即可停止。
echo.

start "[手动开发] 智能期货后端 (3022)" cmd /k "cd /d ""%BACKEND%"" && set ""PYTHONPATH=%BACKEND%;%BACKEND%\.venv\Lib\site-packages"" && set ""PYTHONUTF8=1"" && set ""PYTHONIOENCODING=utf-8"" && ""%PYTHON%"" -X utf8 -m uvicorn app.main:app --host 127.0.0.1 --port 3022"

start "[手动开发] 智能期货前端 (3021)" cmd /k "cd /d ""%FRONTEND%"" && set ""VITE_DEV_PORT=3021"" && set ""VITE_API_PROXY_TARGET=http://127.0.0.1:3022"" && set ""VITE_BASE_PATH=/futures-app/"" && set ""VITE_API_BASE_URL=/futures-app/api"" && set ""PXY_SHARED_HMR=true"" && set ""VITE_HMR_PATH=__vite_hmr"" && call npm.cmd run dev -- --host 127.0.0.1 --port 3021 --strictPort"

exit /b 0
