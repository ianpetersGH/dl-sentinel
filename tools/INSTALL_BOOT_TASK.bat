@echo off
:: DL Sentinel: start automatically when the server boots.
:: Double-click it. Safe to run more than once. See the notes in the script.
setlocal
title DL Sentinel - start on boot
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
$TaskName  = 'DL Sentinel'
$Port      = 8090
$OurName   = 'dl[ _-]?sentinel'             # not plain "sentinel": SentinelOne etc.
$Launcher  = Join-Path $Install 'RUN_AT_BOOT.bat'
$NoRebootFrom = [TimeSpan]'07:30:00'   # weekdays: classes, then tutoring to 17:00
$NoRebootTo   = [TimeSpan]'17:00:00'

function Say($text)  { Write-Host $text }
function Good($text) { Write-Host "[OK]   $text" -ForegroundColor Green }
function Bad($text)  { Write-Host "[STOP] $text" -ForegroundColor Red }

try {
    Say ''
    Say 'DL Sentinel - start on boot'
    Say '==========================='

    # 1. Is this the right machine?
    if (-not (Test-Path (Join-Path $Install 'dl_sentinel.py')) -or
        -not (Test-Path (Join-Path $Install 'python_embed\python.exe'))) {
        Bad "No DL Sentinel install at $Install. Nothing was changed."
        exit 1
    }
    Good "Found the install at $Install"

    # 2. Does something else already start it? There is no single-instance
    #    guard, so two starters could mean two schedulers. Refuse, change nothing.
    $found = @()
    foreach ($t in Get-ScheduledTask) {
        if ($t.TaskName -eq $TaskName) { continue }
        foreach ($a in $t.Actions) {
            $line = "$($a.Execute) $($a.Arguments)"
            if ($line -match 'dl_sentinel\.py|START_DLSENTINEL|RUN_AT_BOOT') {
                $found += "Scheduled task '$($t.TaskName)': $line"
            }
        }
    }
    foreach ($s in Get-CimInstance Win32_Service) {
        if ("$($s.Name) $($s.DisplayName) $($s.PathName)" -match $OurName) {
            $found += "Windows service '$($s.Name)': $($s.PathName)"
        }
    }
    foreach ($c in Get-CimInstance Win32_StartupCommand) {
        if ("$($c.Name) $($c.Command)" -match $OurName) {
            $found += "Startup entry '$($c.Name)': $($c.Command)"
        }
    }
    if ($found.Count -gt 0) {
        Bad 'Something else already starts DL Sentinel. Nothing was changed:'
        $found | ForEach-Object { Say "       $_" }
        Say '       Send this list to Claude before going further.'
        exit 1
    }
    Good 'Nothing else starts DL Sentinel'

    # 3. The launcher. Keeps startup errors and tracebacks in sentinel_log.txt,
    #    and the previous run's in sentinel_log.prev.txt.
    $bat = @'
@echo off
cd /d "%~dp0"
if exist sentinel_log.txt move /y sentinel_log.txt sentinel_log.prev.txt >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
".\python_embed\python.exe" -X utf8 -u "%~dp0dl_sentinel.py" --host 0.0.0.0 --port 8090 > sentinel_log.txt 2>&1
'@
    Set-Content -LiteralPath $Launcher -Value $bat -Encoding ASCII
    Good "Wrote $Launcher"

    # 4. The task: SYSTEM, so nobody has to log in; one minute after boot, so the
    #    network is up; no time limit, or Windows kills it after three days.
    $action    = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$Launcher`"" -WorkingDirectory $Install
    $trigger   = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = 'PT1M'
    $settings  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null

    $task = Get-ScheduledTask -TaskName $TaskName
    if ($task.Settings.ExecutionTimeLimit -ne 'PT0S') {
        Bad "The task has a time limit ($($task.Settings.ExecutionTimeLimit)). Tell Claude before rebooting."
        exit 1
    }
    Good "Task '$TaskName' is set: runs as $($task.Principal.UserId), one minute after boot, no time limit"

    # 5. The test is a real reboot, and it only happens when it is safe.
    $now = Get-Date
    $weekday = $now.DayOfWeek.ToString() -notin 'Saturday', 'Sunday'
    if ($weekday -and $now.TimeOfDay -ge $NoRebootFrom -and $now.TimeOfDay -lt $NoRebootTo) {
        Say ''
        Say 'Setup is finished, but it is too early to reboot: classes and tutoring'
        Say 'run until 17:00. Sentinel is still running, untouched.'
        Say 'Run this file again after 17:00 to do the reboot test.'
        exit 0
    }

    $listener = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    if ($listener.Count -gt 0) {
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 5
            $detail = "$($health.components.scheduler.detail)"
            if ($detail -notmatch '^0 class') {
                Bad "A class is in session ($detail). Not rebooting. Run this again later."
                exit 0
            }
            Good 'No class is in session'
        } catch {
            Say "[WARN] Could not read Sentinel's health: $($_.Exception.Message)"
        }
    }

    Say ''
    Say 'Ready for the reboot test. This stops Sentinel and restarts the server now.'
    Say 'Do not log back in afterwards. Wait 3 minutes, then ask Claude to check it.'
    $answer = Read-Host 'Type REBOOT to go ahead, or press Enter to stop here'
    if ($answer -cne 'REBOOT') {
        Say 'Not rebooting. The task will take over at the next boot.'
        exit 0
    }

    foreach ($l in $listener) { Stop-Process -Id $l.OwningProcess -Force -ErrorAction SilentlyContinue }
    Restart-Computer -Force
}
catch {
    Bad "Failed: $($_.Exception.Message)"
    exit 1
}
