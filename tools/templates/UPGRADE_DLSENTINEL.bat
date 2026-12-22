@echo off
setlocal enabledelayedexpansion

:: DL Sentinel in-place upgrader for Windows.
::
:: Run this from the NEWLY EXTRACTED package. It upgrades the install at
:: C:\DLSentinel-Windows, keeping that machine's sentinel_config.json,
:: sentinel_history.db, and reports. Pass a different path as the first
:: argument to upgrade an install somewhere else.
title DL Sentinel Upgrader

cd /d "%~dp0"

set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=C:\DLSentinel-Windows"

echo ===================================================
echo               DL SENTINEL UPGRADER
echo ===================================================
echo.
echo   New package : %~dp0
echo   Install     : %TARGET%
echo.

if not exist "python_embed\python.exe" (
    echo [ERROR] Embedded Python runtime not found in python_embed.
    echo Make sure every file was extracted from the ZIP, not just some.
    echo.
    pause
    exit /b 1
)

:: Dry run first: print the plan and write nothing, the same order the
:: fleet tools use. Nothing is touched until the prompt below is answered.
".\python_embed\python.exe" -u "tools\upgrade_install.py" --target "%TARGET%"
if errorlevel 1 (
    echo.
    echo [ERROR] The upgrade plan could not be built. Nothing was changed.
    echo.
    pause
    exit /b 1
)

echo.
echo ---------------------------------------------------
echo Review the plan above. Stop the service first if it
echo is still running ^(STOP_DLSENTINEL.bat^).
echo ---------------------------------------------------
echo.
set "CONFIRM="
set /p "CONFIRM=Type YES to upgrade, anything else to cancel: "
if /i not "!CONFIRM!"=="YES" (
    echo.
    echo [CANCELLED] Nothing was changed.
    echo.
    pause
    exit /b 0
)

echo.
".\python_embed\python.exe" -u "tools\upgrade_install.py" --target "%TARGET%" --apply
if errorlevel 1 (
    echo.
    echo [ERROR] The upgrade did not complete. Read the message above; the
    echo backup in %TARGET%\backups holds the config as it was.
    echo.
    pause
    exit /b 1
)

echo.
pause
