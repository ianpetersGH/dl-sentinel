@echo off
:: DL Sentinel: put back the last good version after an upgrade left the
:: service down (#551). Double-click it. Optional argument: a backup id
:: (backups\upgrade_...); default is the newest complete one.
:: It runs from a copy in %TEMP%, because the restore replaces tools\.
setlocal
title DL Sentinel - recover
set "SELF=%~f0"
net session >nul 2>&1
if errorlevel 1 (
    if "%~1"=="" (
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:SELF -Verb RunAs"
    ) else (
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:SELF -ArgumentList '%~1' -Verb RunAs"
    )
    exit /b
)
if /i not "%~2"=="--from-temp" (
    copy /y "%SELF%" "%TEMP%\RECOVER_DLSENTINEL.bat" >nul
    "%TEMP%\RECOVER_DLSENTINEL.bat" "%~1" --from-temp "%~dp0.."
    exit /b
)
set "BACKUP=%~1"
if "%BACKUP%"=="" set "BACKUP=latest"
pushd "%~3"
set "INSTALL=%CD%"
popd
set "RT=%INSTALL%\updater\runtime"
echo Recovering DL Sentinel at %INSTALL% from backup: %BACKUP%
for %%D in (python_embed sentinel tools) do (
    robocopy "%INSTALL%\%%D" "%RT%\%%D" /MIR /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >nul
    if errorlevel 8 (
        echo [STOP] Could not copy %%D to %RT%. Nothing was changed.
        pause
        exit /b 3
    )
)
"%RT%\python_embed\python.exe" "%RT%\tools\remote_upgrade.py" --install "%INSTALL%" --restore "%BACKUP%"
echo.
echo The journal and log are under %INSTALL%\backups\restore_*.
pause
