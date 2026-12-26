@echo off
REM workbench-service.bat — 把科研工作台 8777 注册为 Windows 后台服务
REM
REM 前提：nssm.exe 已在 PATH（官网 https://nssm.cc/download，解压后把
REM       nssm.exe 放进 C:\Windows\System32 或任意 PATH 目录）。
REM
REM 用法：
REM   workbench-service.bat install   安装服务（只跑一次）
REM   workbench-service.bat start     启动
REM   workbench-service.bat stop      停止
REM   workbench-service.bat remove    删除服务
REM
REM 设计要点：
REM   - 用 nssm 包装 workbench.py --no-browser，控制台窗口不再常驻。
REM   - 日志落到 D:\科研工作台\logs\workbench-service.log（控制台输出重定向）。
REM   - 依赖 config.json 的 host 必须是 127.0.0.1（workbench.py 内置校验，
REM     非环回拒绝启动），不会对外暴露。
REM   - 开机自启（SERVICE_AUTO_START），失败自动重启（nssm 默认 3 次）。
REM
REM 安全：本脚本不做任何网络/防火墙/端口转发配置；如需外网访问请自行
REM       加反向代理，workbench.py 会拒绝非环回 host。

setlocal
set "WB_DIR=D:\科研工作台"
set "PYTHON=C:\Users\huawei\AppData\Local\Programs\Python\Python314\python.exe"
set "SERVICE_NAME=ResearchWorkbench"
set "LOG_DIR=%WB_DIR%\logs"
set "LOG=%LOG_DIR%\workbench-service.log"

if "%1"=="install" goto :install
if "%1"=="start" goto :start
if "%1"=="stop" goto :stop
if "%1"=="remove" goto :remove
echo 用法: %0 ^<install^|start^|stop^|remove^>
exit /b 1

:install
if not exist "%PYTHON%" (
    echo 错误: Python 不存在 %PYTHON%
    exit /b 1
)
if not exist "%WB_DIR%\workbench.py" (
    echo 错误: workbench.py 不存在 %WB_DIR%
    exit /b 1
)
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
nssm install "%SERVICE_NAME%" "%PYTHON%" "-I" "%WB_DIR%\workbench.py" "--no-browser" >nul 2>&1
if errorlevel 1 (
    echo 错误: nssm install 失败（nssm.exe 在 PATH 里吗？）
    exit /b 1
)
nssm set "%SERVICE_NAME%" AppDirectory "%WB_DIR%"
nssm set "%SERVICE_NAME%" AppStdout "%LOG%"
nssm set "%SERVICE_NAME%" AppStderr "%LOG%"
nssm set "%SERVICE_NAME%" Start SERVICE_AUTO_START
nssm set "%SERVICE_NAME%" DisplayName "科研工作台 (8777)"
nssm set "%SERVICE_NAME%" Description "科研工作台本地 HTTP 服务，开机自动运行。"
sc failure "%SERVICE_NAME%" reset= 0 actions=restart/60000/restart/60000//0
echo 服务 %SERVICE_NAME% 已安装。
goto :start

:start
net start "%SERVICE_NAME%" 2>nul || (
    echo 服务已启动或已是运行状态
    exit /b 0
)
echo 已启动。查看日志: type "%LOG%"
exit /b 0

:stop
net stop "%SERVICE_NAME%" 2>nul
echo 已停止。
exit /b 0

:remove
net stop "%SERVICE_NAME%" 2>nul
nssm remove "%SERVICE_NAME%" --confirm >nul 2>&1
echo 服务已删除。
exit /b 0
