@echo off
chcp 936 >nul
title 标签清洗工作台
setlocal
set "PORT=8770"
netstat -ano | findstr "127.0.0.1:%PORT%" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
  echo 工作台已在运行，直接打开浏览器: http://127.0.0.1:%PORT%
  start "" "http://127.0.0.1:%PORT%"
  timeout /t 3 >nul
  exit /b
)
set "PYEXE="
python -c "import sys" >nul 2>&1
if not errorlevel 1 set "PYEXE=python"
if not defined PYEXE if exist "%USERPROFILE%\Anaconda3\python.exe" set "PYEXE=%USERPROFILE%\Anaconda3\python.exe"
if not defined PYEXE if exist "%USERPROFILE%\anaconda3\python.exe" set "PYEXE=%USERPROFILE%\anaconda3\python.exe"
if not defined PYEXE if exist "%USERPROFILE%\Miniconda3\python.exe" set "PYEXE=%USERPROFILE%\Miniconda3\python.exe"
if not defined PYEXE if exist "%USERPROFILE%\miniconda3\python.exe" set "PYEXE=%USERPROFILE%\miniconda3\python.exe"
if not defined PYEXE (
  echo [错误] 没找到可用的 Python 3。
  echo 请安装 Python 3 并勾选 "Add Python to PATH"，或安装 Anaconda / Miniconda。
  echo 下载: https://www.python.org/downloads/
  pause
  exit /b 1
)
echo 已找到 Python: %PYEXE%
echo.
echo   ============================================
echo     标签清洗工作台  启动中
echo   ============================================
echo   访问地址: http://127.0.0.1:%PORT%
echo   首次启动会自动扫描 raw/ 并生成索引、接触表、识别任务与初稿台账。
echo   用完直接关闭本窗口即可停止服务。
echo   同一时间只开一个窗口（脚本自带端口检测，不会启动第二个实例）。
echo.
"%PYEXE%" "%~dp0app.py"
pause
