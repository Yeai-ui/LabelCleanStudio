@echo off
chcp 936 >nul
title 开始新批次 - 标签清洗工作台（兜底脚本）
setlocal
set "ROOT=%~dp0"
set "TS=%date:~0,4%%date:~5,2%%date:~8,2%_%time:~0,2%%time:~3,2%%time:~6,2%"
set "TS=%TS: =0%"
set "DEST=%ROOT%历史批次\%TS%"
echo.
echo   【推荐】在平台的「② 规则与引擎」点「这是新数据 · 新建批次」。
echo   那个入口会按批次隔离归档，并让你选新规则档案 / 新引擎。
echo.
echo   本脚本只是兜底：把整个 work\ 与 output\ 整体移动归档，不删除任何文件。
echo   归档后请用平台新建批次（不要手动改 config.json 的 active_batch）。
echo   请先关闭正在运行的工作台窗口。
echo.
set /p OK=确认整体归档? 输入 Y 回车继续，其他键取消:
if /I not "%OK%"=="Y" (echo 已取消，未做任何改动。 & pause & exit /b)
if not exist "%DEST%" mkdir "%DEST%"
move "%ROOT%work" "%DEST%\work" >nul 2>&1
if errorlevel 1 (echo 归档 work 失败，可能服务仍在运行，请先关闭工作台窗口。 & pause & exit /b)
move "%ROOT%output" "%DEST%\output" >nul 2>&1
mkdir "%ROOT%output" 2>nul
echo.
echo   完成。旧数据已归档到 历史批次\%TS%\
echo   现在请启动工作台，在平台里点「新建批次」并选好规则档案。
echo.
pause
