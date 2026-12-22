@echo off
setlocal enabledelayedexpansion
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

:: DL Sentinel Portable Launcher for Windows
title DL Sentinel Service

cd /d "%~dp0"
set "SELF=%~f0"
set "TASK=DL Sentinel"

echo ===================================================
echo               DL SENTINEL LAUNCHER
echo ===================================================
echo.

:: Never start a second copy: it would poll, dial and sync alongside the
:: first. DL Sentinel itself refuses to start on a port that is taken; this
:: says so before anything is launched, and shows the running one instead.
netstat -aon | findstr ":8090" | findstr "LISTENING" >nul
if not errorlevel 1 (
    echo [INFO] DL Sentinel is already running on port 8090. Not starting a second copy.
    echo [INFO] Opening the dashboard. To restart it, run STOP_DLSENTINEL.bat first.
    start "" http://localhost:8090
    echo.
    timeout /t 10
    exit /b 0
)

:: A server with the start-on-boot task (tools\INSTALL_BOOT_TASK.bat) runs
:: DL Sentinel from that task: as SYSTEM, in the background, through logoffs.
:: There, starting it means running the task, not a copy in this window.
set "BOOT_TASK="
if exist "RUN_AT_BOOT.bat" set "BOOT_TASK=1"
schtasks /query /tn "%TASK%" >nul 2>&1
if not errorlevel 1 set "BOOT_TASK=1"
if defined BOOT_TASK goto :start_task

:: Ensure configuration file exists
if not exist "sentinel_config.json" (
    if exist "sentinel_config.example.json" (
        echo [INFO] Initializing default sentinel_config.json...
        copy "sentinel_config.example.json" "sentinel_config.json" >nul
    ) else (
        echo [WARNING] sentinel_config.json not found!
    )
)

:: Check for embedded Python
if not exist "python_embed\python.exe" (
    echo [ERROR] Embedded Python runtime not found in python_embed directory.
    echo Please make sure all files were extracted properly from the ZIP archive.
    echo.
    pause
    exit /b 1
)

echo [INFO] Starting DL Sentinel service on http://localhost:8090 ...
echo [INFO] Do not close this command window while using DL Sentinel.
echo.

:: Launch web browser after a brief delay
start "" cmd /c "timeout /t 2 >nul & start http://localhost:8090"

:: Start DL Sentinel using embedded Python. Output is mirrored to
:: sentinel_log.txt so errors survive the window closing.
".\python_embed\python.exe" -X utf8 -u "%~dp0dl_sentinel.py" --host 0.0.0.0 --port 8090 2>&1 | ".\python_embed\python.exe" -X utf8 -u -c "import sys; f=open('sentinel_log.txt','w',encoding='utf-8'); exec('for l in sys.stdin:\n sys.stdout.write(l); sys.stdout.flush(); f.write(l); f.flush()')"

echo.
echo [INFO] DL Sentinel has stopped. Details above and in sentinel_log.txt.
echo.
pause
exit /b 0


:start_task
:: The task runs as SYSTEM; running it needs an elevated prompt.
net session >nul 2>&1
if errorlevel 1 (
    echo [INFO] This server starts DL Sentinel from the "%TASK%" scheduled task.
    echo [INFO] Asking Windows for administrator rights to run it...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:SELF -Verb RunAs"
    if errorlevel 1 (
        echo [ERROR] Not started: administrator rights were refused.
        pause
        exit /b 1
    )
    exit /b 0
)

schtasks /query /tn "%TASK%" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] RUN_AT_BOOT.bat is in this folder, but there is no "%TASK%" scheduled task.
    echo         Run tools\INSTALL_BOOT_TASK.bat to put the task back, or delete
    echo         RUN_AT_BOOT.bat to run DL Sentinel in a window instead.
    echo.
    pause
    exit /b 1
)

for /f "tokens=1,* delims=:" %%a in ('schtasks /query /tn "%TASK%" /v /fo list ^| findstr /b /c:"Task To Run"') do echo [INFO] The task runs:%%b
echo [INFO] Starting the "%TASK%" scheduled task...
schtasks /run /tn "%TASK%"
if errorlevel 1 (
    echo [ERROR] Windows would not run the task. Read the message above.
    pause
    exit /b 1
)

:: Up means the dashboard answers. It only does once the service has
:: started, so a copy that dies on a config error never reads as running.
echo [INFO] Waiting for the dashboard to answer...
for /l %%i in (1,1,90) do (
    powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 -Uri 'http://127.0.0.1:8090/healthz' | Out-Null; exit 0 } catch { if ($_.Exception.Response) { exit 0 }; exit 1 }"
    if not errorlevel 1 goto :task_up
    timeout /t 1 /nobreak >nul
)
echo.
echo [ERROR] DL Sentinel did not answer within a few minutes.
echo         Read sentinel_log.txt in the install folder for the reason.
echo.
pause
exit /b 1

:task_up
echo.
echo [OK] DL Sentinel is running in the background under the "%TASK%" task.
echo      Dashboard: http://localhost:8090
echo      Closing this window does not stop it. STOP_DLSENTINEL.bat does.
echo.
pause
exit /b 0
