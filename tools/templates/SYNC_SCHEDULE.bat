@echo off
setlocal enabledelayedexpansion

:: DL Sentinel schedule push for Windows.
::
:: Run this ON THE SERVER, from the install, with the service STOPPED. It
:: applies the golden schedule in this folder's schedule\ directory to
:: sentinel_history.db: classes, no-school days, cancellations, meeting rooms
:: and outside destinations.
::
:: If somebody changed the schedule on this server since that export was
:: taken, this warns, shows what would be discarded, and asks whether to
:: overwrite the server anyway. Answering no changes nothing. Pass a
:: different install path as the first argument to sync an install
:: somewhere else.
title DL Sentinel Schedule Sync

cd /d "%~dp0"

set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=%CD%"

echo ===================================================
echo             DL SENTINEL SCHEDULE SYNC
echo ===================================================
echo.
echo   Install  : %TARGET%
echo   Schedule : %TARGET%\schedule
echo.

if not exist "python_embed\python.exe" (
    echo [ERROR] Embedded Python runtime not found in python_embed.
    echo Make sure every file was extracted from the ZIP, not just some.
    echo.
    pause
    exit /b 1
)

set "PLANLOG=%TEMP%\dlsentinel_schedule_plan_%RANDOM%.txt"
set "FORCE="

:: Dry run first: print the plan and write nothing, the same order the
:: upgrader and the fleet tools use. This is also where the stale check
:: runs. The output goes through a file so the stale case can be told
:: apart from a real failure; it is printed either way.
".\python_embed\python.exe" -u "tools\schedule_sync.py" --target "%TARGET%" > "%PLANLOG%" 2>&1
set "PLANRC=%errorlevel%"
type "%PLANLOG%"

if not "%PLANRC%"=="0" (
    findstr /L /C:"[STALE]" "%PLANLOG%" >nul
    if errorlevel 1 (
        del "%PLANLOG%" >nul 2>&1
        echo.
        echo [ERROR] The schedule plan could not be built. Nothing was changed.
        echo.
        pause
        exit /b 1
    )

    echo.
    echo ---------------------------------------------------
    echo [WARNING] The server's schedule has CHANGED since the
    echo schedule\ folder here was exported. Somebody edited the
    echo schedule on this server afterwards - the differences
    echo printed above are what pushing would throw away.
    echo.
    echo The safe answer is no: re-export the schedule, fold in
    echo the changes, and run this again.
    echo ---------------------------------------------------
    echo.
    set "OVERWRITE="
    set /p "OVERWRITE=Overwrite the server's schedule anyway? Type OVERWRITE to continue: "
    if /i not "!OVERWRITE!"=="OVERWRITE" (
        del "%PLANLOG%" >nul 2>&1
        echo.
        echo [CANCELLED] Nothing was changed.
        echo.
        pause
        exit /b 0
    )
    set "FORCE=--force"

    rem Re-run the dry run with --force so the plan itself is on screen
    rem before the apply confirmation below.
    echo.
    ".\python_embed\python.exe" -u "tools\schedule_sync.py" --target "%TARGET%" --force
    if errorlevel 1 (
        del "%PLANLOG%" >nul 2>&1
        echo.
        echo [ERROR] The schedule plan could not be built. Nothing was changed.
        echo.
        pause
        exit /b 1
    )
)

del "%PLANLOG%" >nul 2>&1

echo.
echo ---------------------------------------------------
echo Review the plan above. Stop the service first if it
echo is still running ^(STOP_DLSENTINEL.bat^). Retired
echo classes and rooms are kept, never deleted.
if defined FORCE echo This is a FORCED push over a changed server.
echo ---------------------------------------------------
echo.
set "CONFIRM="
set /p "CONFIRM=Type YES to apply the schedule, anything else to cancel: "
if /i not "!CONFIRM!"=="YES" (
    echo.
    echo [CANCELLED] Nothing was changed.
    echo.
    pause
    exit /b 0
)

echo.
".\python_embed\python.exe" -u "tools\schedule_sync.py" --target "%TARGET%" --apply !FORCE!
if errorlevel 1 (
    echo.
    echo [ERROR] The schedule was not applied. Read the message above; the
    echo database copy in %TARGET%\backups holds it as it was.
    echo.
    pause
    exit /b 1
)

echo.
pause
