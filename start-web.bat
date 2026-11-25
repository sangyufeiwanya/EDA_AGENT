@echo off
rem 此文件使用 GBK 编码并保留 CRLF，避免 cmd 切换代码页导致中文乱码。
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "RUN_DIR=%~dp0.local-run"
set "PID_FILE=%RUN_DIR%\web.pid"
set "PORT_FILE=%RUN_DIR%\web.port"
set "PORT=%~1"
if not defined PORT set "PORT=8420"

for /f "delims=0123456789" %%A in ("%PORT%") do set "PORT="
if not defined PORT (
    echo [EDA] 端口必须是数字，例如: start-web.bat 8421
    goto :fail
)

if not exist "%RUN_DIR%" mkdir "%RUN_DIR%" >nul 2>&1
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo [EDA] 未找到 .venv，请先在当前目录运行: uv sync --locked
    goto :fail
)

if exist "%PID_FILE%" (
    set "OLD_PID="
    for /f "usebackq delims=" %%P in ("%PID_FILE%") do set "OLD_PID=%%P"
    if defined OLD_PID (
        call :alive !OLD_PID!
        if not errorlevel 1 (
            set "RUNNING_PORT=!PORT!"
            if exist "%PORT_FILE%" for /f "usebackq delims=" %%P in ("%PORT_FILE%") do set "RUNNING_PORT=%%P"
            echo [EDA] Web 界面已在运行，PID=!OLD_PID!
            echo [EDA] 地址: http://127.0.0.1:!RUNNING_PORT!/
            if /I not "%EDA_NO_OPEN%"=="1" start "" "http://127.0.0.1:!RUNNING_PORT!/"
            goto :done
        )
    )
    del /q "%PID_FILE%" >nul 2>&1
)

for /f "tokens=5" %%P in ('netstat -ano -p tcp ^| findstr /R /C:":%PORT% .*LISTENING"') do (
    echo [EDA] 端口 %PORT% 已被 PID %%P 占用，请换一个端口: start-web.bat 8421
    goto :fail
)

del /q "%PID_FILE%" >nul 2>&1
echo [EDA] 启动 Web 界面，端口 %PORT% ...
start "EDA Agent Web" /min "%CD%\.venv\Scripts\python.exe" -m eda_agent.cli web --port %PORT% --pid-file "%PID_FILE%"
if errorlevel 1 (
    echo [EDA] 启动进程失败。
    goto :fail
)

set /a WAITED=0
:wait
if exist "%PID_FILE%" (
    netstat -ano -p tcp | findstr /R /C:":%PORT% .*LISTENING" >nul
    if not errorlevel 1 goto :ready
)
set /a WAITED+=1
if %WAITED% GEQ 60 goto :timeout
ping -n 2 127.0.0.1 >nul
goto :wait

:timeout
echo [EDA] 启动超时。请打开任务栏中最小化的 "EDA Agent Web" 窗口查看错误信息。
call :kill
goto :fail

:ready
set "PID="
for /f "usebackq delims=" %%P in ("%PID_FILE%") do set "PID=%%P"
> "%PORT_FILE%" echo %PORT%
echo [EDA] 已启动，PID=%PID%
echo [EDA] 地址: http://127.0.0.1:%PORT%/
echo [EDA] 停止: stop-web.bat
if /I not "%EDA_NO_OPEN%"=="1" start "" "http://127.0.0.1:%PORT%/"
goto :done

:alive
if "%~1"=="" exit /b 1
tasklist /FI "PID eq %~1" /NH 2>nul | findstr /R /C:" %~1 " >nul
exit /b %errorlevel%

:kill
if exist "%PID_FILE%" (
    for /f "usebackq delims=" %%P in ("%PID_FILE%") do taskkill /PID %%P /T /F >nul 2>&1
    del /q "%PID_FILE%" >nul 2>&1
)
exit /b 0

:done
if not defined EDA_NO_PAUSE echo %cmdcmdline% | findstr /I /C:"/c " >nul && pause
exit /b 0

:fail
if not defined EDA_NO_PAUSE pause
exit /b 1
