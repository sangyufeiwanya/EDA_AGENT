@echo off
rem 此文件使用 GBK 编码并保留 CRLF，避免 cmd 切换代码页导致中文乱码。
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "RUN_DIR=%~dp0.local-run"
set "PID_FILE=%RUN_DIR%\web.pid"
set "PORT_FILE=%RUN_DIR%\web.port"
set "PORT=%~1"
if not defined PORT if exist "%PORT_FILE%" for /f "usebackq delims=" %%P in ("%PORT_FILE%") do set "PORT=%%P"
if not defined PORT set "PORT=8420"

if not exist "%PID_FILE%" (
    echo [EDA] 没有找到由 start-web.bat 启动的运行记录。
    call :port_hint
    goto :done
)

set "PID="
for /f "usebackq delims=" %%P in ("%PID_FILE%") do set "PID=%%P"
if not defined PID (
    del /q "%PID_FILE%" >nul 2>&1
    echo [EDA] 运行记录为空，已清理。
    goto :done
)

call :alive !PID!
if errorlevel 1 (
    echo [EDA] PID !PID! 已退出，清理过期记录。
    del /q "%PID_FILE%" >nul 2>&1
    del /q "%PORT_FILE%" >nul 2>&1
    goto :done
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
 "$c = (Get-CimInstance Win32_Process -Filter 'ProcessId=!PID!').CommandLine; if ($c -match 'eda_agent|eda-agent') { exit 0 } else { exit 1 }"
if errorlevel 1 (
    echo [EDA] PID !PID! 不是本项目的 Web 服务，已取消，避免误杀其他进程。
    echo [EDA] 可手动确认: tasklist /FI "PID eq !PID!"
    del /q "%PID_FILE%" >nul 2>&1
    del /q "%PORT_FILE%" >nul 2>&1
    goto :fail
)

echo [EDA] 停止 Web 界面，PID=!PID! ...
taskkill /PID !PID! /T /F >nul 2>&1
if errorlevel 1 (
    echo [EDA] 无法结束 PID !PID!，请检查权限后重试。
    goto :fail
)

for /l %%I in (1,1,20) do (
    call :alive !PID!
    if not errorlevel 1 (
        ping -n 2 127.0.0.1 >nul
    ) else (
        goto :stopped
    )
)
echo [EDA] 进程仍在退出中，请稍后重新运行 stop-web.bat。
goto :fail

:stopped
del /q "%PID_FILE%" >nul 2>&1
del /q "%PORT_FILE%" >nul 2>&1
echo [EDA] 已停止。
goto :done

:alive
if "%~1"=="" exit /b 1
tasklist /FI "PID eq %~1" /NH 2>nul | findstr /R /C:" %~1 " >nul
exit /b %errorlevel%

:port_hint
for /f "tokens=5" %%P in ('netstat -ano -p tcp ^| findstr /R /C:":%PORT% .*LISTENING"') do (
    echo [EDA] 端口 %PORT% 仍被 PID %%P 监听；若不是本项目启动，请勿结束该进程。
    exit /b 0
)
echo [EDA] 端口 %PORT% 上没有监听进程。
exit /b 0

:done
if not defined EDA_NO_PAUSE echo %cmdcmdline% | findstr /I /C:"/c " >nul && pause
exit /b 0

:fail
if not defined EDA_NO_PAUSE pause
exit /b 1
