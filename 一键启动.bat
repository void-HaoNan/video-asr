@echo off
setlocal EnableExtensions EnableDelayedExpansion
title 视频信息提取台 - 一键启动

set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
set "ENTRY=%ROOT%run_server.py"
set "REQ=%ROOT%requirements.lock.txt"
set "URL=http://127.0.0.1:8000"

echo.
echo  ============================================================
echo    视频信息提取台 - 一键启动
echo  ============================================================
echo.

REM ---- 1) 检查虚拟环境 ----
if not exist "%PY%" (
    echo  [错误] 未找到项目虚拟环境：
    echo         %PY%
    echo.
    echo  修复方法：在本目录打开命令行，依次执行
    echo    python -m venv .venv
    echo    .venv\Scripts\pip install -r requirements.lock.txt
    echo.
    pause
    exit /b 1
)

REM ---- 2) 检查启动入口 ----
if not exist "%ENTRY%" (
    echo  [错误] 未找到启动入口文件：
    echo         %ENTRY%
    echo  请确认项目文件完整（run_server.py 不应被移动或删除）。
    echo.
    pause
    exit /b 1
)

REM ---- 3) 检查核心依赖 ----
"%PY%" -c "import uvicorn, fastapi" >nul 2>&1
if errorlevel 1 (
    echo  [错误] 虚拟环境缺少核心依赖 uvicorn / fastapi。
    echo  修复方法：在本目录执行
    echo    "%PY%" -m pip install -r "%REQ%"
    echo.
    pause
    exit /b 1
)

REM ---- 3b) 检查外部命令（视频处理需要，缺失时提示但不阻断启动）----
set "MISSING="
where ffmpeg >nul 2>&1 || set "MISSING=!MISSING! ffmpeg"
where ffprobe >nul 2>&1 || set "MISSING=!MISSING! ffprobe"
where curl >nul 2>&1 || set "MISSING=!MISSING! curl"
if defined MISSING (
    echo  [提醒] 未找到外部命令：!MISSING!
    echo         这些是下载/解析视频所需；服务仍可启动，但处理视频会失败。
    echo         请安装后加入系统 PATH。
    echo.
)

REM ---- 4) 检测端口是否已有服务 ----
"%PY%" -c "import socket,sys;s=socket.socket();s.settimeout(0.5);sys.exit(0 if s.connect_ex(('127.0.0.1',8000))==0 else 1)" >nul 2>&1
if not errorlevel 1 (
    echo  [提示] 检测到服务已在运行，直接打开浏览器。
    start "" "%URL%"
    echo.
    echo  如需重启：请先关闭正在运行的服务窗口。
    echo.
    pause
    exit /b 0
)

REM ---- 5) 启动服务 ----
echo  [信息] 正在启动服务，请稍候...
echo  [信息] 启动后会自动打开浏览器：%URL%
echo  [信息] 本窗口会显示运行日志；关闭窗口或按 Ctrl+C 即可停止服务。
echo.
start "" /min powershell -NoProfile -Command "Start-Sleep -Seconds 4; Start-Process '%URL%'"

"%PY%" "%ENTRY%"
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo  [错误] 服务异常退出，退出码：%RC%
    echo  请查看上方日志。常见原因：
    echo    1) 端口 8000 被其他程序占用
    echo    2) config.json 配置有误或缺少模型文件
    echo    3) 依赖版本不匹配
    echo  排查命令： "%PY%" "%ENTRY%"
) else (
    echo  [信息] 服务已正常停止。
)
echo.
pause
exit /b %RC%
