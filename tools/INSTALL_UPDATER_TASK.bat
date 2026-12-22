@echo off
:: DL Sentinel: let an agent upgrade this server (#551).
:: Double-click it once, as an administrator. Safe to run again.
:: It registers the "DL Sentinel Updater" scheduled task (SYSTEM, on demand,
:: no trigger) and writes updater\RUN_UPDATER.bat, which the task runs.
setlocal
title DL Sentinel - install the updater task
set "SELF=%~f0"
net session >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:SELF -Verb RunAs"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=[IO.File]::ReadAllText($env:SELF); Invoke-Expression $s.Substring($s.IndexOf('#PS'+'START'))"
echo.
pause
exit /b
#PSSTART
# Everything below is PowerShell, read by the line above. cmd never reaches it.
$ErrorActionPreference = 'Stop'
$Install   = 'C:\DLSentinel-Windows'
$TaskName  = 'DL Sentinel Updater'
$Service   = 'DL Sentinel'
$Dir       = Join-Path $Install 'updater'
$Launcher  = Join-Path $Dir 'RUN_UPDATER.bat'

function Good($text) { Write-Host "[OK]   $text" -ForegroundColor Green }
function Bad($text)  { Write-Host "[STOP] $text" -ForegroundColor Red }

try {
    Write-Host ''
    Write-Host 'DL Sentinel - install the updater task'
    Write-Host '======================================'
    if (-not (Test-Path (Join-Path $Install 'dl_sentinel.py')) -or
        -not (Test-Path (Join-Path $Install 'python_embed\python.exe'))) {
        Bad "No DL Sentinel install at $Install. Nothing was changed."
        exit 1
    }
    Good "Found the install at $Install"
    if (-not (Get-ScheduledTask -TaskName $Service -ErrorAction SilentlyContinue)) {
        Bad "The '$Service' task is missing. Run tools\INSTALL_BOOT_TASK.bat first."
        exit 1
    }
    Good "Found the '$Service' task the updater stops and starts"

    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    # The task's launcher lives in updater\, which upgrades never replace:
    # cmd reads a running .bat line by line, so it must not change under it.
    $bat = @'
@echo off
:: Written by tools\INSTALL_UPDATER_TASK.bat. Run by the "DL Sentinel Updater"
:: task; reads the request the service wrote and runs the updater.
setlocal
cd /d "%~dp0.."
set "INSTALL=%CD%"
set "LOG=%INSTALL%\updater\run_updater_log.txt"
set "REQCMD=%INSTALL%\staging\current_request.cmd"
if not exist "%REQCMD%" (
    echo %DATE% %TIME% no request at %REQCMD%>> "%LOG%"
    exit /b 2
)
call "%REQCMD%"
if /i "%UPDATER_MODE%"=="restore" (
    for %%D in (python_embed sentinel tools) do (
        robocopy "%INSTALL%\%%D" "%INSTALL%\updater\runtime\%%D" /MIR /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >nul
        if errorlevel 8 goto copyfail
    )
)
echo %DATE% %TIME% %UPDATER_MODE% starting>> "%LOG%"
"%UPDATER_PY%" "%UPDATER_SCRIPT%" --request "%UPDATER_REQUEST%" >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo %DATE% %TIME% %UPDATER_MODE% exit %RC%>> "%LOG%"
exit /b %RC%
:copyfail
echo %DATE% %TIME% could not copy the updater runtime>> "%LOG%"
exit /b 3
'@
    [IO.File]::WriteAllText($Launcher, ($bat -replace "`r?`n", "`r`n"))
    Good "Wrote $Launcher"

    $action    = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$Launcher`"" -WorkingDirectory $Install
    $settings  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName $TaskName -Action $action -Settings $settings -Principal $principal -Force | Out-Null
    $task = Get-ScheduledTask -TaskName $TaskName
    if ($task.Triggers.Count -ne 0) {
        Bad "The task has triggers; it must run on demand only. Tell Claude."
        exit 1
    }
    Good "Task '$TaskName' is set: runs as $($task.Principal.UserId), on demand only"
    Write-Host ''
    Write-Host 'Done. An agent can now upgrade this server outside class hours.'
    Write-Host 'If an upgrade ever leaves DL Sentinel down, run tools\RECOVER_DLSENTINEL.bat.'
} catch {
    Bad "$($_.Exception.Message)"
    exit 1
}
