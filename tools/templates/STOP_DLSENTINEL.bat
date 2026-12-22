@echo off
setlocal
title Stop DL Sentinel Service
set "SELF=%~f0"

:: On a server with the start-on-boot task (tools\INSTALL_BOOT_TASK.bat),
:: DL Sentinel runs as SYSTEM, and only an elevated prompt may end a SYSTEM
:: process. Ask for administrator rights up front instead of reporting
:: "Access is denied" afterwards.
net session >nul 2>&1
if errorlevel 1 (
    echo [INFO] Asking Windows for administrator rights to stop DL Sentinel...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:SELF -Verb RunAs"
    if errorlevel 1 (
        echo [ERROR] Not stopped: administrator rights were refused.
        pause
        exit /b 1
    )
    exit /b 0
)

cd /d "%~dp0"
set "PYTHONUTF8=1"
".\python_embed\python.exe" -X utf8 "tools\stop_service.py" --install "%~dp0." --port 8090
if errorlevel 1 (
    echo [ERROR] DL Sentinel was not safely stopped. Read the reason above.
    pause
    exit /b 1
)
echo Start it again with START_DLSENTINEL.bat.
timeout /t 5
