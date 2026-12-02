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
    echo  修复方法：在本项目打开命令行后执行
    echo    python -m venv .venv
    echo    .venv\Scripts\python.exe -m ensurepip --upgrade
    echo    .venv\Scripts\python.exe -m pip install -r requirements.lock.txt
    echo.
    echo  如果使用 uv 创建虚拟环境（uv venv .venv），它默认不带 pip，
    echo  上面的 ensurepip 步骤不能省略。
    echo.
    pause
    exit /b 1
)

REM ---- 2) 检查启动入口 ----
if not exist "%ENTRY%" (
    echo  [错误] 未找到启动入口文件：
    echo         %ENTRY%
    echo  请确认项目文件完整（run_server.py 不能删除或改名）。
    echo.
    pause
    exit /b 1
)

REM ---- 3) 检查核心依赖 ----
"%PY%" -c "import uvicorn, fastapi" >nul 2>&1
if not errorlevel 1 goto deps_ready

echo  [错误] 虚拟环境缺少核心依赖 uvicorn / fastapi。
echo.
echo  修复方法：在项目根目录执行
call :ensure_pip
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)
echo    "%PY%" -m pip install -r "%REQ%"
echo.
pause
exit /b 1

:deps_ready
REM ---- 3b) 检查外部命令（视频处理需要；缺失时提示，不阻断启动）----
set "MISSING="
where ffmpeg >nul 2>&1 || set "MISSING=!MISSING! ffmpeg"
where ffprobe >nul 2>&1 || set "MISSING=!MISSING! ffprobe"
where curl >nul 2>&1 || set "MISSING=!MISSING! curl"
if defined MISSING (
    echo  [提醒] 未找到外部命令：!MISSING!
    echo         这些命令供下载/处理视频使用；服务仍可启动，但外部视频会失败。
    echo         请安装后加入系统 PATH。
    echo.
)

REM ---- 4) HTTP 探测 /healthz：区分本服务与占用 8000 端口的其他程序 ----
"%PY%" -c "import sys,json,urllib.request,urllib.error;sys.excepthook=lambda t,v,tb: sys.exit(10 if (isinstance(v,urllib.error.URLError) and not isinstance(v,urllib.error.HTTPError)) else 20);d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2));sys.exit(0 if d.get('service')=='video-asr' else 20)"
set "HEALTH=!ERRORLEVEL!"
if "!HEALTH!"=="0" (
    echo  [提示] 检测到本服务已在运行，直接打开浏览器。
    start "" "%URL%"
    echo.
    echo  如需重启服务：请先关闭正在运行的服务窗口。
    echo.
    pause
    exit /b 0
)
if not "!HEALTH!"=="10" (
    echo  [错误] 端口 8000 已被其他程序占用，无法启动本服务。
    echo         占用程序不是视频信息提取台（/healthz 未返回 service=video-asr）。
    echo         请关闭占用 8000 端口的程序后重试。
    echo.
    pause
    exit /b 1
)

REM ---- 5) 启动服务 ----
echo  [信息] 正在启动本服务，请稍候...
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

REM ---- 子过程：优先使用已有 pip，缺 pip 时先 ensurepip ----
:ensure_pip
"%PY%" -m pip --version >nul 2>&1
if not errorlevel 1 exit /b 0
echo    "%PY%" -m ensurepip --upgrade
"%PY%" -m ensurepip --upgrade
if errorlevel 1 (
    echo  [错误] ensurepip 执行失败，请删除 .venv 后重新创建虚拟环境。
    exit /b 1
)
exit /b 0
