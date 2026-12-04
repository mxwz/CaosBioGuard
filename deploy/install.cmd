@echo off
REM Windows 一键部署：建 venv -> 装依赖 -> 自检 -> 可选开机自启（设置里也能开关）。
REM 用法：deploy\install.cmd            部署 + 自检
REM       deploy\install.cmd --deps     首次部署，顺便装依赖
REM       deploy\install.cmd --autostart 部署并开启开机自启
setlocal
cd /d "%~dp0.."

set "DEPS=0"
set "ARGS="
:parse
if "%~1"=="" goto run
if /I "%~1"=="--deps" (
  set "DEPS=1"
) else (
  set "ARGS=%ARGS% %~1"
)
shift
goto parse

:run
if not exist ".venv\Scripts\python.exe" (
  echo [venv] 创建 .venv
  py -3 -m venv .venv || python -m venv .venv
)
set "PY=.venv\Scripts\python.exe"
if "%DEPS%"=="1" (
  "%PY%" "deploy\install.py" --install-deps%ARGS%
) else (
  "%PY%" "deploy\install.py"%ARGS%
)
endlocal
