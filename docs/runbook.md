# Operator runbook
> **Private site data.** Keep real settings, schedules, logs, tutoring data and
> device snapshots in restricted storage. Any references below to keeping or
> committing these files mean a separate private site repository. The source
> tree and default packages contain examples only. Use --site-dir only for
> private Windows builds.


Procedures for the failures that actually happen, written for someone with five
minutes before a bell. Each starts with the fastest check.

`docs/how_to_use.md` is the feature guide. This is the "something is wrong" one.

---

## 0. The 30-second triage

In this order:

1. **`http://<server>:8090/healthz`** — 200 means the background threads are
   still ticking. 503 lists which one is not, in `problems`.
2. **`/board`** — is anything on air, and does any leg disagree with the poller?
3. **`/`** — the fleet counts under the tabs. `20 down` on the whole fleet is a
   network event, not 20 broken codecs.
4. **The alerts panel at the top of `/`** — one card per room with open
   alerts, worst first, and a column for class/system alerts; the last 24h of
   resolved ones under the expanded view (see §8). The
   log pane at the bottom has the same events as a scrolling stream.
   Read the whole header, not just the severity counts. Zero counts are not
   printed, so **a panel whose header reads only `3 rooms still failing,
   no open alert` is not all-clear** — those are the outlined cards: rooms
   broken right now with no open alert.

---

## 1. A room will not join, and the class starts in three minutes

**Open `/board` and find the class.** Read the leg row before doing anything.

| What the row says | What it means | Do this |
|---|---|---|
| `failed` · Detail `unreachable: …` · Poller `DOWN` | The codec is off the network. | **Do not re-dial** — it cannot work. Check the room's switch/PoE. Phone the school. |
| `failed` · Detail `rejected: … 486 Busy` | The codec answered and refused — usually already in another call. | **Re-dial** after checking the room is not in a another call. |
| `failed` · Detail `dialed but never connected` | The codec accepted the Dial and never reached the VMR. Usually SIP routing or a missing VMR. | Check the VMR exists on Pexip. Then **Re-dial**. |
| `retrying` · attempts 1 or 2 | Still working. It has up to 60 s per attempt. | **Wait.** Clicking Re-dial restarts the budget and can make it slower. |
| `connected` · Poller `DOWN` or `OK` (not `IN_CALL`) | The two views disagree. This is the "looks fine, class is black" case. | Trust the poller. **Drop** the room, then **Re-dial**. |
| `connected` · `not confirmed by Pexip` | The codec is in a call; Pexip cannot see the participant. | If the class is working, ignore it. If not, Drop + Re-dial. |
| `connected` · Quality `degraded (12.4%)` | Rooms are in; the media is not usable. | Nothing in the app fixes this. It is a network path problem — record the number and escalate. |

Several rows above assume Pexip is in the call. **If the class is held on an
outside bridge — a Partner College Zoom meeting — go to [§16](#16-a-partner-college-class-will-not-connect-and-there-is-no-pexip-to-ask)
instead**: there is no conference, no participant list and no dial-out, so the
checks that use them have nothing to read.

**"Pull in" (Pexip dials the room) only works if:**

- Pexip is configured, **and**
- the call is on one of our VMRs, not Zoom or another outside bridge, **and**
- the room has a `sip_uri`, **and**
- the room has `"auto_answer": true` — otherwise you are ringing a dark
  classroom.

The button does not infer this setting; check `sentinel_config.json`. A room
that is unreachable during a survey may lack this setting. Wait until
the codec is surveyed and `auto_answer` is set deliberately. Dial from the
codec's own UI instead, and re-run the `start_auto_answer_survey` job once the room
is back on the network.

**Last resort:** open the codec's own web interface. On `/` the IP in each row is
a link. Dial the VMR alias from the codec's own UI. That is what "Sentinel is not
required for a class to happen" means in practice.

---

## 2. A class did not start at all

**First: is the scheduler running?** `/healthz` → `components.scheduler`.

- `"alive": false` → the thread died. **Restart the service** (§4). Everything
  in flight is reclaimed from the call log.
- `"expected": false` → `"scheduling_enabled": false` in the config. Nothing is
  broken; nothing will ever dial.
- `"stale": true` → the thread is alive but throwing. Check the log pane for
  `Scheduler loop error: …`.

**Then: does the class exist?** `/schedule`, set the date, look at the calendar.

| Symptom | Cause | Fix |
|---|---|---|
| No block on the grid at all | Never materialized. Either the series ended, or the day is a no-school day for every district, or it was created more than 14 days out. | Check **No-School Days** for that date. Check the series' `End Date`. Saving the series re-materializes immediately. |
| Block is grey `cancelled`/absent, and the date is in **No-School Days** as `All` | A snow day for every district cancelled it. | **Deleting the day restores its classes** on the scheduler's next pass, within seconds. |
| Block is grey `cancelled` with a reason like `Southwood closed (Snow day)` | One district closed, and the class was left with fewer than two sites. | Delete that district's row in **No-School Days**; the class comes back at once. **Restore** on the block is refused for this case, on purpose. |
| Block runs, but a room is missing from it; the drawer says `closed — not dialled` | That room's district is closed today; the class runs with the rest. | Nothing is broken. Delete the district's row to put the room back. |
| Block is grey and marked `paused` | The series is paused — automated dialling, readiness checks, and missed alerts are suppressed. | On `/schedule`, click **Resume** on the series to restore automated dialling. |
| Block is red `missed` | The trigger never fired — the service was down across the window. | `/healthz` → `started_at`. The startup alert says how long it was gone. |
| Block is red `failed` | The dial ran and no room connected. | Click the block → the drawer lists each room's error. A `failed` class can also be ended from the board if legs hold calls. |
| Block is red `failed`, the alert says the external room **"is no longer registered"**, and no room shows an error | The dial never ran: the class points at a registry row that has gone. | [§16](#16-a-partner-college-class-will-not-connect-and-there-is-no-pexip-to-ask). No codec was called, so there is nothing to check at the rooms. |

---

## 3. The service is unreachable / the dashboard is blank

1. **Is the process running?** Task Manager → `python.exe`, or `Get-Process
   python`. Under the start-on-boot task it runs as SYSTEM, so look on the
   Details tab, and read `sentinel_log.txt` in the install for its output.
2. **Is it listening?** `curl http://127.0.0.1:8090/healthz` on the box itself.
   Working locally but not remotely is Windows Firewall — allow inbound TCP 8090.
3. **Did it fail to start?** Run `python dl_sentinel.py --check-config` to test configuration syntax and device settings.
4. **Wall display showing old data?** Every page shows a live freshness timestamp ("data as of…") and displays a red connection error banner (`#conn-error`) if contact with the Sentinel service is lost.
   The Schedule calendar stops a read after ten seconds, including a stalled
   response body. A current-day view retries on its next 15-second poll;
   for another date, use the date/view controls to retry the snapshot.
   Both class and closure reads must succeed before its timestamp advances.
   A failed detail read says **Call status unavailable**, not **not dialled**;
   close and reopen that class to retry. Changing dates or reopening a detail
   discards older responses. Other-date snapshots do not age into a false
   connection failure simply because they are historical.

---

## 4. Restarting the service

**Restarting is safe at any time, including mid-class.** On startup the service:

- reclaims in-flight calls from the call log with their real CallIds, so it can
  still hang them up;
- checks each restored room against its codec — still in the call (keep), gone
  (close out), unreachable (leave alone, teardown will try later);
- fires any `pending` class still inside its window;
- marks anything past its window `missed` and alerts;
- reports how long it was gone, from the last heartbeat it left behind.

On the server: `STOP_DLSENTINEL.bat`, then `START_DLSENTINEL.bat`, both in
the install. Both ask for administrator rights, because the start-on-boot
task (below) runs Sentinel as SYSTEM. STOP says "has stopped" only once
port 8090 is free. START runs the task, not a copy in its own window, and
reports once the dashboard answers. If Sentinel is already running, START
opens the dashboard and starts nothing.

Don't use Task Scheduler's **End** to stop it. End may stop only the
`RUN_AT_BOOT.bat` wrapper and leave Python running.

**Only one copy can run.** Sentinel claims port 8090 before it does
anything else, and a second copy refuses with "cannot listen on 0.0.0.0:8090"
and exits without touching the fleet. Before that guard, a second copy
polled, dialled and synced VMRs alongside the first.

**A stop can take up to two minutes** if a class is mid-dial — the dial threads
must finish. This looks like a hang. Wait before killing it.
`STOP_DLSENTINEL.bat` does not wait: it ends the process at once, and the
next start reclaims any call that was in flight.

The scheduler and maintenance loops are restartable, including across live
config changes. Their lifecycle is serialized: if a bounded stop times out,
the still-live thread remains registered and restart is deferred instead of
starting a duplicate loop. A later start is safe after that loop has actually
exited. Treat a `did not stop within …; restart is deferred` log line as a
slow pass to investigate, not permission to launch a second process.

### Starting on boot

For unattended startup, you can run Sentinel from a scheduled task named
`DL Sentinel`, registered by `tools\INSTALL_BOOT_TASK.bat`. The task:

- runs as SYSTEM, one minute after boot, with no time limit, so nobody has
  to log in and logging off does not stop it;
- runs `RUN_AT_BOOT.bat` in the install. The wrapper starts Python with the
  same arguments as `START_DLSENTINEL.bat`, writes the output to
  `sentinel_log.txt`, and first moves the previous run's log to
  `sentinel_log.prev.txt`. Upgrades keep all three files
  (`upgrade_install.PRESERVED`).

Since there is no window, `sentinel_log.txt`, `/healthz` and the dashboard's
build chip are how you tell whether it is up.

To repair or re-register the task, double-click `INSTALL_BOOT_TASK.bat`
again (it ships in the package's `tools\`). It asks for administrator rights,
and running it twice is safe. It changes nothing if another task, service
or startup entry already starts Sentinel. At the end it offers a reboot test,
but only outside weekdays 07:30-17:00 and only with no class in session.
Press Enter to skip the test.

### Applying a config change without restarting

Prefer this to a restart. The service reads `sentinel_config.json` once at
startup, so an edit — a corrected password, a new room, a renamed device — is
invisible to the running process until it is reloaded. A restart also stops
the polling and scheduling loops for its duration, and walks every device from
`PAUSED` to its real status on the first poll — which re-raises a **Device
DOWN** alert for every room that was already dead, since any transition into
DOWN pages and `DeviceState.status` defaults to PAUSED before the first poll.
Doing that during school hours re-pages the whole standing outage list.

A restart does **not** feed flap detection. `db.fleet.flap_transitions` discounts
every transition touching `PAUSED`, precisely because each device leaves it on
startup. An earlier version of this section said otherwise; that
has not been true since #125, and it is not a reason to avoid a restart.

Log in and send the session cookie plus CSRF value as shown in
[`configuration.md`](configuration.md), then call `POST /api/reload`. The
browser and direct API use the same authenticated-session contract.

- **400** means the file did not load. The body says why, and the running
  service is untouched — fix the file and try again.
- **200** returns what changed: devices added, removed, or edited (field names
  only), settings changed, any config warnings, and `needs_restart`. Check
  those lists against the edit you made. A pending restart is not an applied
  live setting.
- Every room that still exists keeps its status, uptime, and history. Nothing
  transitions because of the reload.
- Renaming a room is a delete plus an add: the new name starts with no
  history. Do renames during a maintenance window.

`/healthz` → `config` shows `loaded_at` versus the file's `file_mtime`, and
`stale: true` when someone has edited the file since the process read it — the
quickest way to answer whether the file was read. Its `needs_restart` lists
settings that were read but are still waiting for the operator to restart the service.

### Config-only changes (from the laptop, no restart)

The agent's way to change `sentinel_config.json` on the server without
logging in to it. It is applied at once, with the operator present; nothing is
scheduled. Signed with the deploy token, like §23.

1. `prepare_config_change(operations, description?)`. The operations are the
   ones `config_patches/` uses (`set`, `add_if_absent`, `remove`, `rename`,
   `upsert_device`, `remove_device`; `${laptop:...}` and
   `${generate:hex32}` work too). The server patches a copy of the live file
   and runs the install's own `--check-config` on it. It returns the diff
   (secrets masked), new warnings, `needs_restart` and a 30-minute `token`.
   Nothing on the server changes.
2. Show the operator the diff and `needs_restart`. No token means a flag stopped it
   (`config_error`, `no_change`, `unresolved_placeholder`,
   `upgrade_in_progress`); read it to him.
3. On his yes, `apply_config_change(token)`. The server refuses if the file
   changed since prepare (a pause written by the service counts; prepare
   again) or an upgrade is running. Otherwise it copies the file to
   `backups\config_<stamp>.json` (the last 20 are kept), writes the new one,
   checks it again and reloads it. If the check or the reload fails, the
   backup goes back and the reply says what failed.
4. Report what was applied, the backup name and the reload summary. If
   `needs_restart` is not empty, the change is on disk but those settings
   take effect only at the next restart, which the operator does: `web.secret_key`
   and `timezone`. Direct `POST /api/reload` reports the same `needs_restart`
   list and keeps their effective values unchanged. Stored UTC class instants
   are retained; the new timezone governs new expansion and local bookkeeping.

To undo, prepare and apply the opposite operations, or copy the backup back
and `POST /api/reload` at the server.

---

## 5. A backup failed

`/healthz` → `backup`. `stale: true` means the newest copy is over 48 h old, and
it appends to `problems` so the watchdog sees it too.

The maintenance thread retries every 5 minutes and re-alerts, deliberately: *a
backup that quietly stopped working is worse than none, because it is believed.*

Check, in order: free disk space; that the `backups\` directory inside the
install exists and is writable — `C:\DLSentinel-Windows\backups\` for the
portable package, `C:\DLSentinel\backups\` for a source install; and that
nothing has parked a file named `sentinel_history-<today>.db` there by hand
(the copy refuses to overwrite, and adopts an existing file for the day).

## 6. Restoring the database

Schedules and the call log are the only irreplaceable data. Poll history rebuilds
itself.

1. Stop the service.
2. Rename `sentinel_history.db` to `sentinel_history.db.bad`. **Do not delete
   it** — it may still be readable.
3. Copy `backups\sentinel_history-YYYY-MM-DD.db` to `sentinel_history.db`.
4. Start the service.

Backups are taken with `VACUUM INTO` to a hidden staging file. Maintenance
checks SQLite integrity and required history/schedule tables, flushes the
file, then publishes the completed copy without overwriting an existing
target. Each published copy is self-contained. The newest 14 verified
copies are kept, always including the current pass's copy even after a clock
correction. Unverified files do not displace valid restore points.

> **Note on WAL mode**: DL Sentinel operates SQLite in Write-Ahead Logging (WAL)
> mode (`PRAGMA journal_mode=WAL`), which generates `sentinel_history.db-wal` and
> `sentinel_history.db-shm` sidecar files alongside the main database file. If copying
> or moving the database manually while the service is stopped, ensure sidecar files
> are included or cleaned up. Restoring from a `VACUUM INTO` backup file produces a
> single self-contained database file, so backup/restore procedures are unaffected.

You lose everything after that backup's 03:00: that day's polls (regenerate),
that day's call log entries (gone), and any schedule change made since (re-enter).

**If a nightly rollup fails:** maintenance keeps the raw polls, events and
all existing nightly backups. It retries on its next five-minute pass,
including after a restart; completed days stay done and an incomplete day
is recomputed from its retained raw rows. The first catch-up day is persisted
before work starts, so it cannot move forward while a failure is unresolved.
`last_backup` records a verified copy; `last_maintenance_date` is recorded only
after rollup and retention finish. A backup file's existence alone does not
authorize pruning: maintenance opens it read-only, checks SQLite integrity
and confirms the required history and schedule tables. An invalid existing
file is moved to a unique `recovery-*` name, preserving its bytes, and a new
copy is attempted. A completed hidden `.pending` copy is verified and
published after restart; a partial one is retained under `recovery-*` before
retry. A publication or disk failure raises **Database Backup Failed** and
blocks history pruning. A removed completed copy is recreated even when
that day's rollup already finished. Failed backup-retention deletion leaves
the maintenance marker incomplete and is retried on the next pass. Normal retention
resumes only after catch-up succeeds. Do not compact or discard recovery
copies while **Daily Rollup Failed** remains unresolved.

Schedule apply publishes a backup directory only after both its database
and reviewed plan are written, checked and flushed. Only a committed apply
may prune older copies, and only verified database-plus-plan directories
count toward the ten-copy retention limit. Invalid copies are retained.
The next apply moves abandoned hidden `.schedule_apply_*` staging into a
visible `recovery-*` directory. Its prior apply outcome is unknown; no old
plan is applied automatically. Failed-copy evidence is retained there too.
Inspect the database and plan before using a recovery copy, and remove
unneeded recovery evidence only after investigation. These names are excluded
from automatic retention and from the health check's latest usable backup.
All backup operations assume the supported single Sentinel service writer;
do not run another service against its database/backup directory.

**How big is it?** `get_db_stats` (`GET /api/db-stats`) lists every table's
rows and bytes, largest first, plus the free pages and the WAL file. It
reads on its own read-only connection, so it never holds up the service;
on a 1 GB file allow a few seconds. `method: estimate` means this SQLite
has no `dbstat` table and the bytes are estimated from row counts. Pruned
rows leave free pages that new rows reuse: the file stops growing but does
not shrink. The nightly backups are compacted copies, so a backup's size is
what the live file would be after a `VACUUM`; the service never runs one
itself, because it locks the database for its whole length.

### One attended compaction after retention pruning

Retention is **30 days of raw polls**. The next
normal nightly maintenance pass backs up, rolls up, then prunes to that
window. Daily reporting rollups and the call log remain; event retention
is still 400 days, and closings fetch/body retention is still 90/30 days.
Do not compact before that pass if the aim is to reclaim its freed pages.
Check the maintenance log for a successful backup and no rollup failure.
If rollup failed, preserve the backup and investigate before proceeding.

Compaction is a separate, attended operation **after classes and tutoring,
with the operator present**. It is never part of startup, a live config change or
an upgrade. Allow a maintenance window for the database checks, backup and
`VACUUM`; their duration depends on the installed disk and file size.

1. While Sentinel is still available, record the running build,
   `get_db_stats`, `/healthz`, and `get_upgrade_status`. Confirm no class is
   on air, no fleet job is running and no upgrade is pending or running.
   Wait for an active updater to finish; do not kill it or clear its journal
   to make this procedure proceed. Keep the latest normal backup too.
2. Open **PowerShell as Administrator on the server**. Set the install and
   port to the actual deployed values. Create a new evidence directory:

   ```powershell
   $ErrorActionPreference = 'Stop'
   $Install = 'C:\DLSentinel-Windows'
   $Port = 8090
   $Evidence = Join-Path $Install ('backups\compact_' + (Get-Date -Format 'yyyyMMdd_HHmmss'))
   New-Item -ItemType Directory -Path $Evidence | Out-Null
   $Python = Join-Path $Install 'python_embed\python.exe'
   $Database = Join-Path $Install 'sentinel_history.db'
   $Backup = Join-Path $Evidence 'before-compaction.db'
   $Helper = Join-Path $Install 'tools\compact_database.py'
   ```

3. In Task Scheduler, record which tasks are enabled, then disable the
   `DL Sentinel` boot task, the `DL Sentinel Updater` task, and the watchdog
   task if one is installed. The watchdog's task name is site-defined;
   inspect its action for `tools\watchdog.py` rather than guessing a name.
   Disable any other configured restart mechanism for this install too.
   Save the names and previous enabled states in `$Evidence\tasks.txt`.
   Record the current launch method and port so they can be restored exactly.
   Disabling a task does not stop an instance already running. Let a running
   watchdog finish its single check, and confirm the updater is idle.
4. Verify the process owning the actual service port before stopping it.
   The supplied STOP launcher checks the listener identity on port 8090.
   For manual maintenance, verify the configured port and process first.

   ```powershell
   $ListenerPids = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
       Select-Object -ExpandProperty OwningProcess -Unique)
   foreach ($ListenerPid in $ListenerPids) {
       $Owner = Get-CimInstance Win32_Process -Filter "ProcessId=$ListenerPid"
       if ($Owner.ExecutablePath -ine $Python -or
           $Owner.CommandLine -notmatch '(^|[\\\s"])dl_sentinel\.py([\s"]|$)') {
           throw "Port $Port belongs to another process. Nothing has been stopped."
       }
   }
   foreach ($ListenerPid in $ListenerPids) {
       Stop-Process -Id $ListenerPid -Force
       Wait-Process -Id $ListenerPid -Timeout 10 -ErrorAction SilentlyContinue
   }
   if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
       throw 'The service port is still listening. Stop here.'
   }
   Get-CimInstance Win32_Process | Where-Object {
       $_.CommandLine -match 'dl_sentinel\.py|watchdog\.py|remote_upgrade\.py'
   } | Select-Object ProcessId, Name, ExecutablePath
   Get-ScheduledTask -TaskName 'DL Sentinel', 'DL Sentinel Updater' |
       Select-Object TaskName, State
   ```

   Stop here if a listed process belongs to this install, either task is
   running or queued, or another database viewer/CLI has the file open.
   Do not kill an unrelated process. Do not delete the database's `-wal`
   or `-shm` files: they may hold committed data not yet in the main file.
5. Check free space on the database, backup and Windows temporary-file
   volumes. The helper conservatively requires room for a full backup plus
   twice the database size for compaction, with a 64 MiB margin on each
   involved volume. Run its read-only preview and retain the result:

   ```powershell
   & $Python $Helper --db $Database --backup $Backup |
       Tee-Object -FilePath (Join-Path $Evidence 'before.json')
   if ($LASTEXITCODE -ne 0) { throw 'Preview failed. Keep Sentinel stopped and investigate.' }
   ```

   The result contains integrity status, layout fingerprint, table row
   counts, logical file size and free-page bytes. It prints no row values
   or configuration. A source-checkout `sentinel_history.db`, missing file,
   existing backup name or insufficient disk space is refused.
6. With those checks complete and the operator ready, run the same helper with the
   two explicit apply flags:

   ```powershell
   & $Python $Helper --db $Database --backup $Backup --apply --service-stopped |
       Tee-Object -FilePath (Join-Path $Evidence 'after.json')
   if ($LASTEXITCODE -ne 0) { throw 'Compaction failed. Keep Sentinel stopped and investigate.' }
   ```

   `--service-stopped` is the operator's attestation, not process detection.
   The helper also takes and retains an exclusive SQLite lock; a competing
   reader or writer prevents apply. That lock does not replace the process
   checks, since a stopped or idle process could try to open the database
   later. It makes a SQLite backup including committed WAL data, verifies
   its integrity/layout/counts, then runs `VACUUM` and checkpoints the WAL.
   Final integrity, layout and row counts must match the original; only
   size and free pages should change. No rows are pruned by this helper.
   It keeps the backup if compaction fails and never restores automatically.
7. Confirm `backup_verified: true`, both integrity checks `ok`, identical
   before/after layout and row counts, and record `bytes_reclaimed`. Keep
   `before-compaction.db` and both JSON files. If any check fails, leave the
   service stopped and preserve all files for diagnosis. An incomplete
   backup is explicitly labelled unverified in the error. Only use a
   verified backup for a restore: first move the current main database and
   any matching WAL/SHM files together into an evidence subdirectory, then
   copy the standalone verified backup to the original database path.
   Do not overlay a restored main file onto old WAL/SHM files.
8. Restore only the tasks that were previously enabled, using `tasks.txt`,
   then start Sentinel by its recorded launch method. For the standard
   8090 install with an enabled boot task, use `START_DLSENTINEL.bat`.
   If that task was disabled, leave it disabled and use the site's manual
   launch command; for a custom port, use its configured launcher rather
   than the default-port START script. Follow the checks in §3 and §23,
   using the actual port. Confirm the same
   build, healthy expected workers, fleet count, schedule and paused-room
   state. Record `get_db_stats` after restart and verify the watchdog's next
   normal pass. Do not place a test class or change a codec merely to check
   compaction. If the service fails to start, stop and use the retained
   evidence; do not repeatedly restart it or overwrite the backup.

The lock and WAL-backup behavior follow SQLite's
[exclusive locking mode](https://www.sqlite.org/pragma.html#pragma_locking_mode)
and [VACUUM](https://www.sqlite.org/lang_vacuum.html) contracts. The helper is
tested on scratch databases; the attended run verifies the actual Windows
task setup, disk headroom and elapsed time.

---

## 7. Class times are wrong by an hour, or a class fired at the wrong time

**Check the host clock first.** Class times are computed from it, and it is the
only input nothing else validates.

The scheduler watches wall clock against a monotonic clock and logs a jump
over 120 s or a tick that overslept by 4×. Those land in the log pane and as
`clock_jump` / `scheduler_oversleep` events (visible in the **Errors & Failures**
report).

Keep NTP running: `w32tm /query /status`, `w32tm /resync`.

**If the clock is right and times are still an hour out**, check `timezone` in
`sentinel_config.json`. An unrecognised zone name raises a `ConfigError` during configuration load or `--check-config`.

DST itself is handled: class times are stored as resolved UTC instants expanded
through the configured zone, so 09:00 stays 09:00 across a transition.

New call-session/leg and occurrence completion timestamps carry UTC offsets.
Room-history dates and displayed call times use the configured zone, including
its offset at the recorded instant. Legacy host-local timestamps are retained:
without a recorded offset, the old host timezone and repeated DST hour cannot
be recovered. History keeps their recorded date and labels the timezone unknown;
reports count recorded connections but leave precise timing/duration unknown.
This does not rewrite raw fleet polls/events or their historical daily rollups.

Far-end first-check delays, repeat intervals and alert grace use elapsed process
time. A restored legacy connection with no known instant starts its first-check
delay when observed by the monitor; it is not silently assigned today's offset.
A new connection restarts the check and alert grace. This preserves the Zoom
matching/evidence policy while preventing a wall-clock jump from skipping or
repeating elapsed intervals.

---

## 8. Alerts

**Alerting is in-app only, by policy** — no email, no Teams, and nothing to
configure. Do not "fix" the absence of an SMTP block; it is deliberate
(in-app alerting spec §2). Alerts live on the **alerts panel** at the top of
`/`:

- Hidden when nothing is active **and** nothing is failing unalerted. It is
  **one card per room**, critical rooms first: the room, its IP, and
  one line per problem, repeats folded (`Device DOWN ×3  08:15–08:26`). Alerts
  about no room — a teardown that failed, packet loss across a class, the
  service itself — sit in a **Classes & system** column. Drift and feedback
  alerts carry no device (so a reboot cannot auto-clear them) but go on their
  room's card anyway, matched by the room name their message starts with.
  Collapsed, the panel shows one row of cards and says `+N more`; click the
  header to see everything.
- The header counts rooms: `2 rooms critical · 1 room warning · 1
  class/system`. A room that is DOWN/WARN with no open alert stays as an
  **outlined card** ("Still DOWN. It has no open alert…") and is counted as
  `N rooms still failing, no open alert`. It stays until the room recovers.
- **Acknowledging:** **✓ Ack room (N)** on a card acks everything that room
  has open; **✓ Ack** on a class/system card acks that one; **✓ Ack
  everything** in the header acks the lot. None of them asks first — an ack
  hides an alert, it does not change anything on a codec. Device-scoped alerts
  — Device DOWN, Unregistered, Codec Diagnostic Error, Flapping —
  resolve themselves when the device comes back, marked `auto — recovered`.
- **An ack is a snooze, not a fix.** If the device is still DOWN or WARN 60
  minutes later (`ALERT_RERAISE_MIN`), one **Device still failing** alert
  re-raises — critical if the room is DOWN, warning if WARN — and the message
  says when it was acked. Re-acking restarts the hour. Only the device
  actually recovering ends it. Expect these during a long outage: a room down
  all week re-raises hourly within school hours.
- **Flapping** raises one warning alert on the transition that sets the flag
  (three qualifying deaths inside `FLAP_WINDOW_MIN = 60`). It does not re-page
  while hysteresis holds the flag for `FLAP_CLEAR_QUIET_MIN = 15`. A room that
  is flapping *and* unregistered alerts as **unregistered** only — the more
  specific fault wins. The flag now means what it says: since #278/#280 a
  codec's boot sequence is discounted (a recovery from a DOWN lasting
  `FLAP_BOOT_RECOVERY_MIN = 10` minutes or more is not evidence), so a
  power-cycle is a legitimate response and will not re-trip the flag by
  itself. What counts is the room *dying* repeatedly — treat it as a
  power/network fault in the room, not as a codec to reboot again.
- A core-switch drop taking a whole school down is one card per room — each
  room is its own thing to check — and **Ack everything** clears it in one
  click once you know it is the switch.
- The expanded view ends with **recently resolved (24h)** — the overnight
  story: what fired, and whether it self-cleared or someone acked it.
- Alerts survive a service restart; all alerts, including open ones, are deliberately deleted after 30 days (by design).
  Same data from the API: `GET /api/alerts`; open counts on `/healthz` under
  `alerting.active`.

**If an alert you expected is missing:**

- Device up/down alerts are gated on `school_hours` (`07:30-15:30` by default).
  A codec dying at 16:00 is silent. There is no day-of-week gate, so weekend
  events inside those hours do alert. Recovery is *not* gated: a codec coming
  back at 07:00 clears its panel entries immediately.
- Class alerts raise once per occurrence — the condition persists until acted
  on, so the panel is the reminder, not repeats.
- A `flapping` chip on the dashboard with no Flapping alert means another warn
  reason claimed the room first (unregistered, codec diagnostics, slow
  response, auth failed): only one reason is assigned per device, and
  `flapping` is assigned last.
- `slow response` and `auth failed` raise no alert at all — dashboard chip
  only, by design as of today.
- The weekly and monthly digests are not alerts and never appear on the
  panel: they are HTML files in `reports/` (weekly Fridays after 16:00,
  monthly on the 1st at 06:00), pruned to the newest 12 of each. The log
  pane notes each write; a failed write raises a `Report Write Failed`
  alert.

---

## 9. The watchdog

`tools/watchdog.py` is the outside witness — a dead service cannot report its own
death. Run from Task Scheduler on a 5-minute repeat.

**Portable package install** (`C:\DLSentinel-Windows`). There is no system
Python on that machine — the runtime ships inside the package, so the
scheduled task must call it by path or the task fails silently every five
minutes and the witness is not watching:

```
C:\DLSentinel-Windows\python_embed\pythonw.exe C:\DLSentinel-Windows\tools\watchdog.py --url http://127.0.0.1:8090/healthz
```

`pythonw.exe` rather than `python.exe` so nothing flashes a console window
every five minutes while someone is logged on. Set **Start in** to
`C:\DLSentinel-Windows`, so `watchdog_state.json` lands beside the config
rather than in `system32`.

**Source install** (`C:\DLSentinel`, system Python on PATH):

```
python C:\DLSentinel\tools\watchdog.py --url http://127.0.0.1:8090/healthz
```

Edge-triggered: silent on one failed check, it fires after two consecutive
failures, reminds at most hourly, and notes the recovery. State lives in
`watchdog_state.json` next to the config.

The watchdog returns a nonzero exit code when unhealthy. Restarting the watchdog task repeats the check. Service recovery needs a separate action or operator intervention. When the watchdog fires it writes the alert straight into
`sentinel_history.db` out of process (critical `DL Sentinel Is Down`, info
`DL Sentinel Recovered`), so the outage is sitting on the alerts panel the
moment the service is back up to show it.

To test it: stop the service and run the watchdog twice by hand — the second
run exits 1, and after a restart the panel shows the outage.

---

## 10. Pexip dial-out routing

Since #338 dial-out **is** the normal path: at the bell Pexip rings each room's
`sip_uri` into the class VMR and the codec auto-answers. The class board shows
"Pexip dial-out" on every such leg. A room without a `sip_uri`, or with
`auto_answer` off, is a readiness blocker before the bell and a failed leg at
it — there is no quiet fall-back to the codec dialling in.

**Rollback, no restart:** from a laptop with the MCP adapter, call
`set_dial_direction` with `"codec"`; or, with the bearer token,

```
POST /api/settings/dial-direction   {"direction": "codec"}
```

From the next class the scheduler starts, rooms dial in as they did before,
and Pexip dial-out goes back to being the fallback, the class board's
**Pull in**, and the probe in §11. The override is stored in the database, so
it survives a restart, and the dashboard shows *rooms dial in (override)*
under the tabs while it is set. Clear it with `"config"` (MCP) or `null` (API) to
return to the file's value. Setting `"dial_direction": "codec"` in
`sentinel_config.json` and restarting still works, and is what to do if the
API is unreachable.

The direction is frozen onto each session at the bell, so **a class already on
air keeps the direction it started with** — through the switch and through a
restart. To move one room that is failing right now, use **Re-dial via codec**
on its board row.

### How it is wired

Inventory your own registrations, system locations, call-routing priorities
and outbound gateways. Check dial-out by SIP alias using the preflight tools.
An IP address can match an unintended external gateway. The examples below
illustrate possible rule priorities. Use the values from your own equipment.

### The tools, and which of them ring a classroom

| Tool | Rings a room? | What it is for |
|---|---|---|
| `tools/pexip_routing_report.py` | **No — GETs only.** Safe during the school day. | Inventory of the dial-out plane: does `system_location` exist on the node, which rules match, which codecs are registered right now. `--match "<dest>"` predicts the rule for a destination without dialling. |
| `tools/pexip_dialout_preflight.py` | **YES.** Dry-run without `--apply`. | The room probe — see §11. The only thing that can move a room to `verified`. |

The preflight refuses to run while anything is live on the node, and hangs
up what it starts. (`tools/pexip_dialout_probe.py`, the one-time routing-
mode decision gate, was retired once the question it settled was settled —
it lives in git history if the question ever reopens.)

### What the board is telling you

Readiness is **tri-state**, and the three states are not a severity scale:

- **`blocked`** — something disqualifying was *observed*. A fact. Act on it.
- **`unproven`** — nothing disqualifying was found. **This is the resting state
  of a perfectly healthy fleet** and is not an alert condition. It is not the
  same as ready.
- **`verified`** — a real dial-out to that room connected within the last 7
  days. Nothing promotes a room to this passively.

The class-level green light keys off `ready` ("no blocker was observed"), which
is a different question from `dialout_state`. **Green never means reachable.**

### Symptom table

| What you see | What it means | Do this |
|---|---|---|
| Dial refused, `HTTP 400 "A node or system location must be specified."` | `pexip.system_location` is empty. | Set it. Config validation now blocks startup on this whenever a room is dial-out eligible, so seeing it means an older config or a hand-edited one. |
| Dial refused with a 400 naming the location | The location is set but is not one this node has. | `python3 tools/pexip_routing_report.py` lists the node's real locations. Copy one exactly. |
| Dial **accepted** — Pexip returns a `participant_id` — and no participant ever appears | Compare `xConfiguration SIP ListenPort` and routing with a known working room. | Confirm your local baseline and test changes only on an approved idle room. |
| The codec rings and nobody joins | Auto-answer is off on that codec. | Check `AutoAnswer Mode` at the codec, then set `auto_answer` in the config to match and re-run the `start_auto_answer_survey` job. |
| Refused, or the board says `no live registration on Pexip` | Stale or orphaned registration. Pexip holds no live registration for that alias, and a rule with called device `registration` can only reach an alias Pexip currently holds. | Check the codec is **powered on** first — this is the common summer case. If it is on and still absent, its registration is stranded on a node this deployment no longer has; re-register it. |
| A room dialled by IP leaves the building | Rule #150 matched before #50. | Dial the alias (`18115@example.org`), never the IP. |

---

## 11. Checking whether Pexip can actually ring a room

The board's green light means *nothing is known to be wrong*. It does not mean
the rooms are reachable, because nothing short of dialling one can establish
that. A registered endpoint may still fail an incoming call. Test only with
permission in a room that is free.

To find out for real:

```bash
python3 tools/pexip_dialout_preflight.py --room "East High School DL Room 1" --conference YOUR_VERIFY_ALIAS
```

Replace `YOUR_VERIFY_ALIAS` with a current VMR alias intended for the probe;
there is no default. That is a **dry run** and prints what it would dial.
Add `--apply` to place the call.

**It rings the room.** Before `--apply`:

1. Check the room is empty. The tool cannot do this for you — it checks
   whether the codec is *in a call*, which is not the same as unoccupied.
2. Expect the phone-call experience: the room's screen wakes and it answers.
   The call lasts a second or two and is hung up automatically.

It refuses to run if anything is live on the Pexip node, or if the room's own
codec reports a call. The result is recorded, and the class board's readiness
for that room moves to `verified` for the next 7 days, after which it lapses
back to `unproven` — a room that worked last week is not evidence about today.

Only `stuck` and `no_participant` mark the room `blocked`: Pexip accepted the
dial and the room then failed to answer. `refused` and `error` describe the
request or the probe, not the room — check Pexip and the probe detail before
blaming the codec.

---

## 12. Things that look broken and are not

| What you see | Why |
|---|---|
| A room reads `dial-out not verified` | Normal, and the default — the `unproven` state of §10. It means nobody has probed that room recently, not that anything is wrong. See §11. |
| A room reads `no live registration on Pexip` | Real, and actionable without probing. Either the codec is powered off (common over the summer), or its registration is stranded on a Pexip node that no longer exists — check the codec is on first, then its SIP registration. Pexip refuses a dial to such a room outright. |
| A room reads `WARN unregistered` all day | Check whether your call routing requires registration. Some deployments dial meeting rooms directly without registering. |
| `not confirmed by Pexip` on a Zoom call | Correct. Pexip is not in that call and is deliberately never asked about it. |
| A class on an external room shows no `pexip_verified` on any leg, ever | Correct, and permanent for a *direct* class — the board says *"Leg is connected; the bridge is not ours to verify against"*. The codec reporting it is in the call is the whole of the available evidence. A **bridged** class does verify, because it has a real VMR. See §16. |
| A class on an external room is never checked for `VMR … missing on Pexip` at T-10 | Correct for a direct class: no conference of ours was ever meant to exist, so the check is *skipped*, not passed. The room-side checks (DOWN, busy, in config) all still run. |
| A VMR sits in the VMRs panel with **0** classes after a class was switched from bridged to direct | Correct. The conference was really declared, so the row stays and is retired by hand through the ordinary path. The number is never reissued — the conference may still exist on Pexip. |
| `Media Quality` report says "No data" | Pexip is not configured, so packet loss was never measured. That is **not** the same as "no problems", and the report says so. |
| Rooms with `"monitor": false` show **n/a** uptime | Correct. Their availability is not being measured, so reporting zero would claim an outage that was never observed. |
| A retired class still appears in reports | Correct. Soft delete keeps history; retired series still show in historical ranges. |
| Two counts disagree between `Class Delivery` and `Usage Minutes` | Different denominators by design: delivery counts *occurrences*, usage counts *legs* including ad-hoc Connect Now calls that no class scheduled. |
| A room reads `left near end of class` and was not re-dialled | Correct. In the last 5 minutes before a class ends (including an Extend), nothing is re-dialled: a room powered off from its panel before the bell stays off rather than being woken again mid projector cool-down. A room still `retrying` then is left for the bell. Press **Re-dial** if you do want it back. |

One that **was** broken, before 2.5.0: a class that has completed still
listed in the sessions at the bottom of `/`, reading `FAILED` with one leg
still `retrying`. A room caught mid-re-dial at the bell was hung up but its
leg was never closed, so the session never read as over. Teardown now
closes every leg. On an older build a restart clears it — the session is
stored as `failed`, which startup does not reload — and nothing was left in
a call.

---

### Why is it DOWN? Read the Error line before you drive anywhere

Click a DOWN room to open **Details**. Under `Current status` there is now an
`Error:` line carrying the exception the connect actually raised. It separates
faults that used to look identical from the dashboard:

| Error line | What it means | Do this |
|---|---|---|
| `TimeoutError: timed out` | **Nothing** is answering at that address. Dead hardware, powered off, wrong VLAN, or the room was re-IP'd. | Check PoE/switch port first. If `Last seen: never`, suspect the configured IP, not the codec. |
| `ConnectionRefusedError: …` | **Something is answering** at that address and refusing the port. The address is live; the codec software or its HTTP/SSH port is not. | The IP is probably wrong (another device now holds it) or the codec's web service is off. Do not send a technician for a dead PSU. |
| `Error:` line absent, status `PAUSED` | Monitoring is switched off for that room. Not a failure. | Nothing. Resume it from the row if that is wrong. |

Pair this with `Last seen` in the same popup: a room that has **never**
answered a poll and refuses connections is almost certainly a wrong IP rather
than dead hardware. Three rooms sat at `uptime_7d: 0` for a week in August 2026
and the effort to tell "retired hardware" from "re-IP'd" was spent ruling out
causes the poller already knew.

---

## 13. Escalation

When the app cannot fix it, the fallback ladder is:

1. **Dial from the codec's own web UI** — every room can do this; the VMR alias
   is on the class card.
2. **Use the district's alternate calling procedure** if manual dialing fails.
3. **Phone bridge**, per the district's own plan. Out of scope for this system.

Nothing DL Sentinel does is required for a class to happen. That is the design,
and it is what makes a restart safe at 08:58.

---

## 14. Codec configuration drift

The service reads every codec's configuration each evening from 18:00, with
two hourly retries for rooms that did not answer, and on **Check now** on the
Configs tab (`how_to_use.md` §6a; MCP `start_codec_config_check`). Each read
is recorded in its history and raises or resolves the `Config drift` alerts
against the `codec_configs/` baseline that shipped in the package. The
Configs tab shows when each room was last backed up and last confirmed
unchanged, and diffs any two configs, two rooms included. Reads are GETs on
the agent job runner; a 409 on Check now means another job is running.
`tools/snapshot_codec_configs.py --check-drift` still does the same
comparison from a laptop against the repository's copy. Drift alerts remain
detection-only; they never auto-repair. Deliberate ListenPort and HttpFeedback
repairs, and any other `xConfiguration` value (`prepare_codec_config` /
`apply_codec_config`), are separately available through the typed agent
prepare/apply routes. Apply re-reads the room, rejects a stale plan, saves a
before-state JSON file under `backups/agent-writes/`, and verifies the result
by reading it back; ListenPort and HttpFeedback also refuse a busy or
unreadable room, while a setting write goes ahead in a call unless
`skip_in_call` is set. See `agent_mcp.md`; there is no generic codec command
endpoint.

A setting changed on purpose this way still differs from the committed
baseline, so the next drift check raises `Config drift` for it; the apply
result lists those rooms under `baseline`. To keep the change, re-snapshot
those rooms and commit the files: `start_codec_config_snapshot` with the rooms
returns each one's `snapshot_file`, which also covers rooms the operator
workstation cannot reach with `tools/snapshot_codec_configs.py`. To undo it, run
`prepare_codec_config` with the apply result's `rollback` and apply that plan.
To look at a codec without a laptop, `read_codec` reads any `/Status` or
`/Configuration` location through the node.

A change to `SIP ListenPort` can include a site-specific message from
`fleet_policy.listenport_warning` in the drift alert and Configs diff.
The default message is empty. Review the actual change against your
approved baseline before making a repair. Check that the room is free
and verify dial-out after a change (§11).

---

## 15. Upgrading to a new package

**Do not extract a new package over the install.** The package ships
`sentinel_config.json`, and the service writes that same file back whenever
you toggle a device's monitor flag on the dashboard. Extracting over the top
reverts every toggle made since the package was built, and it does it
silently. `sentinel_history.db` — the only copy of the fleet's history — sits
in the same directory.

Use the new package's `UPDATE_GUIDE.txt` for the complete sequence. A new installation follows [the first-run guide](one_pager.md) instead.

1. Record the installed version, build, active device count and paused rooms. Finish calls, stop the service with `STOP_DLSENTINEL.bat` in the install and verify you can restore the current code, configuration and database.
2. In PowerShell in the **newly extracted package**, run the plan below. Check the target, replacements, preserved files and old version. The command assumes the standard installation path.

   ```powershell
   .\python_embed\python.exe tools\upgrade_install.py --target "C:\DLSentinel-Windows" --backup-db
   ```

3. When ready, repeat the command with `--apply` appended. This writes immediately. The tool backs up the config and, with `--backup-db`, the database under `backups\upgrade_<timestamp>\`. The interactive `UPGRADE_DLSENTINEL.bat` omits the database backup. Keep a separate copy of the previous code.
4. Review new settings before restarting. **Public packages contain fictional settings.** Ignore sample device differences. Never copy the sample config or apply patches using example values. For an approved private package only, see the section below.
5. Run the [offline checks](one_pager.md#5-check-before-starting) in the install. Start once with `START_DLSENTINEL.bat`. Check the dashboard build and timestamp against the package, `/healthz`, login, device count, paused rooms, schedule and `release_checks.md`. A source ZIP build can have no Git commit ID.

### Before switching versions

Check the [upgrade boundaries](upgrade_boundaries.md) and rehearse recovery.
Archive the installed configuration and a verified database backup privately.
Confirm that no call is active, and keep the previous build available.

### The config is kept, which means new settings are not added

Review the [configuration reference](configuration.md) and supply site-specific values for any new settings. Do this before the restart in step 5.

**Only with a verified private site package**, you can preview pending patches in PowerShell from the new package. Replace `2.16.0` with the version recorded before upgrading and adjust the target path.

```powershell
.\python_embed\python.exe tools\apply_config_patches.py --target "C:\DLSentinel-Windows" --from-version 2.16.0
```

The helper takes missing site values from the new package's configuration. Inspect the masked changes and resolve any missing inputs. Append `--apply` to write after approval. For a planned device replacement see `UPGRADE_WITH_CONFIG_CHANGE.txt`. A replacement can re-enable paused rooms.

### The schedule is kept too, and pushing it is a separate step

The active schedule lives in the preserved database. A private site package can replace exported files in `schedule/` and baselines in `codec_configs/` on disk. A standard package ships neither. Schedule edits normally use the API. For a planned offline change only, see §17 and `UPGRADE_WITH_SCHEDULE_CHANGE.txt`. Keep exports in restricted storage.

---

## 16. A Partner College class will not connect, and there is no Pexip to ask

Every other class-failure procedure here leans on the Management Node —
participant lists, conference state, dial-out. A class held **directly** on
somebody else's bridge has none of that: no conference of ours exists, so
there is nothing to query and nothing to pull a room in with. Every
Partner College class is held this way: each room dials the class's Partner College Zoom meeting
itself, so the instructor sees every room as its own participant.
What is left is enough, and it is this:

- **the dial string**, shown in full;
- **the codec's own call state**, from the poller and from the codec's web UI;
- **the leg rows and their error text** on `/board`;
- **the invite Partner College sent.**

Work in that order.

### 1. Compare what was dialled against the invite

This is the primary diagnostic, and usually the whole of it. The dial string
is shown **in full — meeting ID, passcode and host key** — in the *Dials*
column of the **External rooms** panel on `/schedule`, in the log pane, in
alerts and in the call log. On the board, the class's chip carries the room's
*name*; hover it and the tooltip says what each room dials.

That is deliberate. It used to be truncated to the meeting ID because the
dashboard is a wall display; #291 reversed that, because the passcode and the
host key are the only parts of the string that are ever wrong, and hiding them
hid the fault. Read them against the mail.

Two ways a string is wrong and still looks perfectly healthy:

- **The dots.** An empty field keeps its separator, so a host key with *no*
  passcode is `12345678901...123456@zoomcrc.com` — three dots. Written with
  two, the host key is read as a passcode: a real address, dialled
  successfully, that waits in a lobby nobody opens. On a meeting hosted on
  our Zoom account the far-end check (§21) shows this on the class board;
  on a partner's meeting nothing can see it.
- **The fields swapped.** A passcode typed where the host key goes is the
  mistake the paste-and-confirm step exists to catch, and the reason to look
  at the four parts rather than the one string.

If the string is wrong, there is no edit on `/schedule`, on purpose: add the
right string as a **new** external room, repoint the class, and delete the
old row. Over MCP, `update_external_destination` (`PATCH
/api/external-destinations/<id>`) repoints the existing row in place, and
every class that dials it takes the new string from its next bell.

### 2. Read the alert, because two of them mean "nobody dialled anything"

| Alert | What actually happened | Do this |
|---|---|---|
| **Class Failed to Start**, saying the external room the class is scheduled on (named by its id) *"is no longer registered"* | The series points at a registry row that has gone. The class **was not dialled at all** and **no room was called**. | Nothing to check at the rooms. Point the series at a registered external room, or at a VMR, on `/schedule`. To rescue the period, dial the bridge from each codec's own UI. |
| **Class Bridge Not Dialled** | A *bridged* class whose registry row vanished, or one running with no `pexip` block. The rooms **did** join the VMR; nobody dialled the far end. | The class half works and can be finished by hand: dial the bridge into the conference from the Management Node. Then repoint the series, or with no Pexip make it direct so each room dials the far end. |
| **Class Failed to Connect** / **Class Degraded** on an external class | Ordinary codec legs failed, exactly as on a VMR class. | §1's table still applies to the leg rows — everything in it that does not involve Pexip. |

A registry row cannot go missing through the app: deleting a registered
external room is **refused while an active class dials it**, and the refusal
names the classes. Seeing either of the first two alerts means the database
was edited around Sentinel, or the row went between materialization and the
bell.

### 3. Read the legs — they are ordinary codec legs

Retry at the bell, mid-class re-dial and end-of-period hangup all work on a
direct class, because the legs are the same codec legs as anywhere else. So
`unreachable:` still means the codec is off the network, `rejected:` still
means it answered and refused, and **Re-dial**, **Drop**, **Extend** and
**End class** all work.

`dialed but never connected` means something different here. On a VMR class it
points at SIP routing or a missing VMR; on a direct class the codec reached
the far end's gateway and never got into the meeting, which is what a wrong
passcode or host key looks like — go back to step 1. It is also what a meeting
that has not been started by its host looks like, so confirm with Partner College that
the professor is in.

**"Pull in" is disabled**, with *"external bridge call"* as the reason. It is
not a fault and there is no substitute: nothing but the room itself can get
the room into that meeting. A codec that cannot dial out is dialled from its
own web UI — the IP on `/` is a link, and the string to dial is in the
External rooms panel.

### 4. Decide whether it is us or them

One codec, one manual dial of the exact same string from its own web
interface, is the whole test. If that fails too, the string or the far end is
at fault and no amount of re-dialling from the board will change it — call
Partner College. If it works and Sentinel's dial did not, the difference is in the room's
leg row, not in the meeting.

### 5. What the board can and cannot tell you afterwards

- **No leg on a direct class is ever `pexip_verified`.** The board says *"Leg
  is connected; the bridge is not ours to verify against"*. That is
  definitional, not a fault: the codec reporting it is in the call is the
  whole of the available evidence. There are no packet-loss figures for the
  same reason.
- **Readiness is room-side only.** DOWN, busy and not-in-config are still
  checked at T-10; `VMR … missing on Pexip` is skipped, because no conference
  of ours was ever meant to exist. A green light on a direct class says even
  less than usual.
- **History survives the registry.** Each session froze the string it actually
  dialled, so the call log still answers "what did this class dial last
  Tuesday" after the room row has been deleted and replaced. That is the
  record to compare against when a class that worked all term stops.

If none of that resolves it, §13's ladder is unchanged — the class can always
be run by dialling the bridge from the codecs themselves.

---

## 17. Pushing a schedule change

For the normal online procedure, use
[How to use §5a](how_to_use.md#5a-the-schedule-in-private-storage).
It covers export, review, dry-run, stale-fingerprint refusal and applying to
the running service. [Agent MCP](agent_mcp.md) documents the typed tools.
Refresh and commit `schedule/` from production after every schedule change.

What follows is the **offline fallback**: the service is down, or the
schedule is travelling inside a package anyway.

The schedule — classes, no-school days, per-class cancellations, meeting
rooms and outside destinations — lives as rows in `sentinel_history.db`.
That file is the fleet's only history, it is gitignored, and it will never
ship in a package. So the schedule travels as files instead: five CSVs plus
`EXPORTED_FROM.json`, in `schedule/` in private storage and in explicitly selected site builds.

The round trip is seven steps. Steps 1-5 end with a reviewed commit and a
package; steps 6 and 7 happen on the server during a maintenance window.

1. **Export the live schedule from the server.**

   ```
   python_embed\python.exe tools\schedule_sync.py --export
   ```

   Run that in the install; it writes the six files into
   `C:\DLSentinel-Windows\schedule\`. From a laptop on the district network
   you can take the same export over HTTP instead — `--url` with `--export`,
   or `http://<server>:8090/api/schedule/export` in a browser, which
   downloads `schedule.zip`.

2. **Drop the files into the private site repo and diff them.** `git diff schedule/`
   is the review. The CSVs are byte-stable — the same schedule exports
   identically every time — so anything the diff shows is a real change
   somebody made on the server.

3. **Reconcile deliberately.** Keep the server's change, or overwrite it,
   row by row. This is the only step with judgement in it.

4. **Commit the reviewed files.** The repo records the proposed change, and
   `schedule/EXPORTED_FROM.json` records the fingerprint of the server
   state it was taken from.

5. **Cut a private package** (`python tools/package_windows.py --site-dir PATH_TO_PRIVATE_FOLDER`). It copies
   `schedule/` in beside `sentinel_config.json` and stamps the export's date
   and fingerprint into `UPGRADE_WITH_SCHEDULE_CHANGE.txt`.

6. **Deploy the package as usual** — §15, unchanged. The upgrade replaces
   code and the `schedule/` files. It does not touch the database, so the
   schedule the server is *running* is still the old one at this point.

7. **Apply, on the server, with the service stopped.** Run
   `SYNC_SCHEDULE.bat` **from the install**, not from the extracted package:
   it uses the install's own `schedule/` — the copy step 6 just replaced —
   and the install's database. It prints a plan and writes nothing until you
   type `YES`. Then run `START_DLSENTINEL.bat`.

Step 7 is deliberately separate from step 6, and separate from Pexip. It
writes rows to SQLite and nothing else. New meeting rooms land as `pending`
and are provisioned on the Management Node by the materialize pass the
service runs at startup.

### The drift refusal, and what to do about it

`EXPORTED_FROM.json` carries a fingerprint of the server state the export
came from. Before it plans anything, the sync recomputes that fingerprint
from the live database. If it differs, somebody changed the schedule on the
server between step 1 and step 7 — added a class, cancelled a date, retired
a room — and none of that is in the files you are about to push.

It prints a unified diff of the live export against the files, refuses, and
writes nothing.

The refusal is the feature. The fix is upstream: re-export (step 1), diff
(step 2), reconcile (step 3), commit, and cut a new package. Do not reach
for `--force` because a message appeared.

`--force` applies anyway and **discards every schedule change made on the
server since the export was taken, including classes added there.** It is
for the case where you have read the diff and decided the repo is right.

### What the apply does and does not delete

- A class in the files that the server does not have is **created**. One
  whose key matches a retired class is **reactivated**.
- A class the server has that is **absent from the files is retired**, never
  deleted. `active = 0`: it stops running, and its call history stays,
  because `occurrences` join back to the class for the room and the name.
- A meeting room absent from `rooms.csv` is retired the same way — and the
  conference is **left on the Management Node**. The sync prints those
  aliases. Delete them by hand in Pexip if the room is genuinely gone; the
  offline apply never talks to Pexip.
- An outside destination absent from `outside_destinations.csv` is removed,
  unless a class still names it — in which case the plan refuses before
  writing anything.
- A no-school day absent from `no_school_days.csv` is removed and its
  classes come back. A row's `district` is blank for every district, or one
  district's name (§18); a name that is not a district in the config is
  refused.

The apply refuses outright, before the first write, if any class it would
change is on air, if a `rooms.csv` alias collides with a retired room's, or
if the files contain duplicate keys or unknown room names.

### The backup it takes

Before the first write, `--apply` copies `sentinel_history.db` to
`C:\DLSentinel-Windows\backups\schedule_apply_<timestamp>\` and writes the
rendered plan beside it as `apply_report.txt`. To undo an apply: stop the
service, copy that database back over `sentinel_history.db`, start it again.
`--no-backup-db` skips the copy; there is rarely a reason to.

### First deployment: bootstrapping the golden source

There is no `schedule/` in the private site repo until somebody takes that first export,
and a package built before then simply ships without one — the note reads
"no schedule shipped" and `SYNC_SCHEDULE.bat` has nothing to apply. Do not
hand-write the files to get started. The order is:

1. Upgrade the server to a package that contains `tools/schedule_sync.py`
   (§15).
2. Start the service and let it run one materialize pass.
3. Export (step 1 above). The export backfills a stable `key` for every
   class that does not have one yet and stores it, so a second export
   produces exactly the same file.
4. Commit `schedule/` to the repo. From here the round trip above applies.

For the by-hand procedure as it ships to the operator, see
`UPGRADE_WITH_SCHEDULE_CHANGE.txt` in the root of any extracted package.

## 18. A snow day (one district, or every district)

Follow [How to use: Holidays and snow days](how_to_use.md#holidays-and-snow-days).
Preview the affected classes before saving; **All** closes every district.
An on-air class is left alone. Delete the closure row to reopen the district;
restoring one occurrence cannot override a closure.

For a **delayed opening**, pick the district and fill in **Delayed until**
with the time school starts: 08:00 plus the delay (a 2-hour delay is 10:00).
Classes starting before it run without the district; classes starting at or
after it run as scheduled. If the delay turns into a closure, add the same
district and date again with **Delayed until** blank: it replaces the delay.

For MCP, use `preview_exception_day` then the reviewed `add_exception_day`
(with `until` for a delay); see [Agent MCP](agent_mcp.md). Refresh and commit the resulting schedule.

---

## 19. Tutoring monitor

The **Tutoring** tab (`/tutoring`, #375) watches the Zoom tutoring sessions
imported from the tutoring coordinator's CSV (`docs/how_to_use.md` §5b). It is
independent of the DL classes: nothing on it can make a codec dial, nothing on
it raises an alert, and nothing in §1–§18 affects it. A status only colours a
card. So nothing here is ever urgent the way a class at the bell is; it is a
record of whether tutoring happened.

For statuses, variances, CSV layout and importing, use
[How to use §5b](how_to_use.md#5b-tutoring--the-zoom-tutoring-sessions).
Unknown means unavailable evidence, not an attendance finding. Variances are
labels, not alerts; use final report figures when quoting attendance.
The sections below cover credentials and operational failures.

### "Zoom API not configured"

The normal state until a Zoom Server-to-Server OAuth app exists. The banner
says so, every session in or past its time reads Unknown, nothing is flagged
as a variance, and **Sentinel makes no Zoom calls at all**. Sessions in that state are not finalised: once
credentials are in place the monitor goes back up to a week and fills in past
sessions from Zoom's report.

To set it up:

1. **Grant the role permission** (a Zoom account Owner or Admin): Zoom web
   portal → **User Management → Roles** → the role that will build the app →
   **Role Settings → Advanced features** → tick **Server-to-Server OAuth app**
   (View and Edit) → Save. Without it the app type is greyed out in the
   Marketplace.
2. **Create the app**: <https://marketplace.zoom.us> → **Develop → Build App
   → Server-to-Server OAuth App**. Name it "DL Sentinel tutoring monitor".
3. **Copy the credentials** from App Credentials: Account ID, Client ID,
   Client Secret.
4. **Add scopes.** Read-only, admin-level. The granular names below are what
   the monitor needs as researched; **confirm the exact names in the app
   builder's scope picker**, which is the authority:
   - Dashboard meeting and participant reads — e.g.
     `dashboard:read:meeting:admin` and
     `dashboard:read:list_meeting_participants:admin` (live: has it started,
     how many are in it)
   - Past meeting instances — `meeting:read:list_past_instances:admin` (which
     instances ran; also how "not on our account" is told apart)
   - Report meeting and participant reads — e.g. `report:read:meeting:admin`
     and `report:read:list_meeting_participants:admin` (the durable record)

   No write scope, no user scope, no recording scope.

   A scope added **after** Sentinel has a token is not in that token. Zoom
   answers code 4711 (*does not contain scopes*), which stays on the banner
   until the token expires (within the hour) and Sentinel fetches a new one
   carrying the scope. No reload is needed; a restart picks it up at once.
5. **Activate** the app (Activation tab). An inactive app's token request is
   refused.
6. **Put them in `sentinel_config.json`**, as the top-level `zoom` block:

   ```json
   "zoom": {"account_id": "…", "client_id": "…", "client_secret": "…"}
   ```

   then reload (§4, *Applying a config change without restarting*). The reload
   summary lists `zoom` under `settings_changed`; the banner goes at the
   next tick. A config that still has them inside `tutoring` as
   `tutoring.zoom` loads with a deprecation warning (ignored when a
   top-level `zoom` block exists); move the object to the top level, keys
   unchanged (`docs/configuration.md`, `zoom`).

### Verifying a new Zoom setup

Import a short test session and confirm Waiting → Live → Completed. After the
report arrives, compare its start, end, distinct joined count and time together
with Zoom's usage report. Also check an unused meeting ID and a meeting hosted
outside the account. Unknown with a network or credential error is a setup
problem; it says nothing about whether tutoring occurred.

### When it goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| Banner: *Last Zoom error: Zoom refused the S2S token request (HTTP 400: Invalid client_id or client_secret)* | Wrong credentials, or the app is not activated | Re-copy the three values; activate the app; reload |
| *Zoom API error: … does not contain scopes …*, or HTTP 403 | A scope is missing | Add it in the app builder (step 4); no reload needed |
| *Zoom unreachable: …* | No route or proxy from the server to Zoom | Network: allow HTTPS out to `zoom.us`, `api.zoom.us` |
| Banner: *Zoom asked Sentinel to slow down* | HTTP 429 — the account-wide Dashboard budget is spent | It resumes by itself at the time shown. If it recurs, raise `tutoring.poll_interval_sec` and reload |
| A session at the wrong time of day | The AM/PM rule read the sheet differently from what was meant (7–11 AM, 12 and 1–6 PM) | Write `am`/`pm` in that cell and re-import; the preview's Resolved column shows the reading |
| Statuses never move past Scheduled | `tutoring.enabled` is `false` (the banner says so), or the monitor thread has stopped | Set `enabled: true` and reload; otherwise check the event log for *Tutoring monitor started* / *loop error* and restart (§4) |
| The wrong week was imported | — | **Remove** it under *Imported weeks*, or import the right file over it (a commit replaces whole weeks) |

---

## 20. Zoom meeting scheduling

The `zoom_create_meeting` and `zoom_get_meeting` MCP tools create a
room-safe Zoom meeting under a teacher's account and read one back
(`docs/agent_mcp.md`, "Setting up a Zoom meeting for a class"). They use the
same S2S app as the tutoring monitor, from the `zoom` block
(`docs/configuration.md`, "zoom").

### Turning it on

The tutoring app is read-only, so the tools fail with *does not contain
scopes* (code 4711) until it has these scopes. In <https://marketplace.zoom.us> → **Manage** → the app →
**Scopes**, add (confirm the exact names in the scope picker):

- `meeting:write:meeting:admin` — create a meeting under a user
- `meeting:read:meeting:admin` — read a meeting back
- `user:read:user:admin` — check the host is Licensed and active

Add them **before the first call** if you can. A token carries only the
scopes the app had when it was issued, so a call made before the scopes were
added keeps answering *does not contain scopes* until that token expires
(within the hour). No reload is needed; a restart picks them up at once.

**First live test**, in an approved test room: create a
one-off for a few minutes from now under a licensed test user, register its
`crc` as an external room, book a one-off class on it, and leave the host out
of the meeting. The room should join at the bell (join before host) and show
Connected. Then `zoom_get_meeting` should show the same settings, with no
warnings.

### When it goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| *Zoom API not configured* (503) | The `zoom` block is empty or incomplete | §19 steps 1–6; reload |
| *does not contain scopes* (502, code 4711) | A scope above is missing, or was added after the token was issued | Add it; it takes effect when the token expires (within the hour), or at once after a restart |
| *is a Basic Zoom user* | The host has no license | Assign one in User Management, or create it under a licensed colleague |
| *No Zoom user … on our account* | Misspelled, or they sign in to another organisation's Zoom | Check the address; Partner college/Partner meetings stay pasted CRC strings |
| A warning such as *waiting_room is True* | An account or group setting is locked and overrode the request | Unlock it for that user's group in Zoom (Account / Group Settings), then recreate the meeting; or admit the room by hand on the day |
| *no numeric room passcode* warning | Zoom returned a passcode but no `h323_password` | The room will be prompted. Recreate it, or turn off the passcode requirement for that group |
| The room dials and sits in a lobby | The teacher's group forces "only authenticated users" or e2ee | Same as the warning row: fix the group setting, recreate |

---

## 21. Zoom far-end check

To move an existing class onto a direct Zoom destination, use the Schedule
page's **Move a class to Zoom** controls. The [migration runbook](zoom_migration.md)
covers review, retained resources, rollback and recovery after an uncertain
create. Set the outside-participant flag from the actual attendees, including
false for a meeting containing only our rooms.

For a class whose rooms dial a Zoom address (`…@zoomcrc.com`), green on the
board means only that the room's call to Zoom is up. A room parked at "waiting
for the host to start this meeting", or held in a waiting room, is just as
green. The far-end check asks Zoom's Dashboard API whether each such
room is actually **in** the meeting, a couple of minutes after it connects
and every two minutes while the class runs. It never dials or hangs up.

It needs the `zoom` block (§19). To tell our meetings from partners' it
reads the meeting itself, with `meeting:read:meeting:admin` (one of the §20
scopes). Without that scope it falls back to the past-instance list, and a
meeting that has never run on our account gets no badge. Settings are the
`far_end` block ([configuration](configuration.md#far_end)).

### What the badge means

| Badge on the room | What Zoom says | What to do |
|---|---|---|
| *In the Zoom meeting* (grey) | The room is a participant, in the meeting | Nothing |
| *Room in the Zoom waiting room* | The room is a participant, held in the waiting room | Ask the host to admit it, or to turn the waiting room off for this meeting |
| *Zoom meeting not started* | The meeting is ours and not live: the room is almost certainly at "waiting for the host" | Check the teacher is on, and that the meeting they started is the one in the class's external destination |
| *Room not in the Zoom meeting* | The meeting is live, and no SIP/H.323 caller in it could be this room | Check the dial string and passcode (§16); the room may be in another meeting or a lobby |
| No badge | No verdict (below) | Nothing; it is not a finding |

The board shows a warning badge at once. It becomes an in-app alert (warning,
scoped to the room and the class) only once it has lasted
`far_end.alert_after_min` (default 5 minutes), since a teacher may simply be a
few minutes late. One alert per room per kind per class. It resolves itself
when Zoom has the room in the meeting, the room's leg drops, or the class
ends. A codec poll going back to In Call does not resolve it.

### When there is no badge

- **The meeting is not on our Zoom account.** Partner colleges, Partner and other partner
  meetings are invisible to our API, always. That is scope, not a failure.
  The event log does not mention it. Up to 2.11.0 the check asked the
  past-instance list, which answers for partner meetings too, so Partner College
  classes showed a false *Zoom meeting not started*; 2.12.0 asks the
  meeting itself.
- **Zoom is not configured**, or Zoom could not be read. An API error leaves
  the last answer standing; the event log has the error once.
- **The room could not be told apart** from other SIP/H.323 callers in the
  meeting (see matching, below).
- **A Pexip-dialled Zoom site** (a VMR class with a Zoom far end) is checked
  the same way; there it is Pexip that sits in the waiting room. Its alert has
  no room, so it is the operator's to acknowledge.

### How a room is recognised

Zoom lists each participant with a device type, its SIP URIs and a name. A
room is matched when a SIP/H.323 participant's URI has the same user part as
the room's `sip_uri`, or its name equals the room's name. A room not matched
that way is matched by elimination: no SIP/H.323 caller left means *not in
the meeting*; exactly as many unknown callers as unmatched rooms, all in the
same state, means that state; anything else gives no verdict.

How a Zoom CRC caller actually presents is not yet confirmed. Until it is,
the first time in a class that a room is matched only by elimination (or not
at all), the event log lists the meeting's SIP/H.323 callers as
`status=… uris=… name=…`, so the rule can be corrected from real data. Those
callers are room systems; nothing about people is logged.

### Live test with an approved room

Use a test meeting on the configured Zoom account and an approved room, out of
class time, with a one-off direct Zoom class on a free slot. Three cases:

1. **Meeting not started.** The room dials before the host starts it. After
   about two minutes the board shows *Zoom meeting not started*; after five
   more an alert.
2. **Waiting room on.** Start the meeting with the waiting room on. Expect
   *Room in the Zoom waiting room*.
3. **Host present.** Admit the room. Within two minutes the badge turns to
   *In the Zoom meeting* and any alert resolves.

Read the event log for the `SIP/H.323 callers` line: that is the answer to
how a CRC caller presents, and whether the matching rule needs a change.

## 22. Closings watcher (shadow)

The closings watcher reads the public school-closings listings around
the clock and says, as **info** alerts, what Sentinel *would* do. It never
closes a district, cancels a class or touches a call. Acting stays by hand.

**Sources.** The watcher defaults to off. Configure a private closings
profile before enabling shadow mode. Valley News and Metro TV are decision feeds,
NWS provides context and school site popups provide confirmation. Review
district names and vendor permissions for your own area.

**Reading a listing.** Only reviewed exact names count
(`sentinel/closings/names.py`). A listing is a clear verdict (would close / would delay / would
dismiss early) only when the whole district is named with no qualifier, no
"final decision by" wording, and a date that agrees. Anything else is
*needs review*. A listing first seen after noon means the next school day,
except an early dismissal seen before its time, which means that day;
"Closed on Friday" means Friday. A delay of N hours lists the classes
starting before 08:00 + N.

**Alerts** (info, in-app): `Closings (shadow): <District> would close Fri
11/13` with the source text, when it was first seen, before or after 07:45,
and the occurrence ids it would cancel or trim. Also: needs review, a
listing that disappeared, a district site popup mentioning a closing, a
source failing 3 times in a row during the morning window (DNS, TLS or
connect errors usually mean the web filter or firewall is blocking it), a
Metro TV page Sentinel could not read, and a Metro TV directory missing one of our
names.

A `tls` failure saying `CERTIFICATE_VERIFY_FAILED ... unable to get local
issuer certificate` is a missing root, not the filter: Python reads only
the roots Windows has already cached. Sentinel ships the roots Valley News
and Metro TV need in `sentinel/trust_roots.py` (2.12 on); if a source moves to
another CA, add its root there (from the Mozilla bundle, with its SHA-256
fingerprint), never turn verification off.

**Acting on one.** Each would-close or would-delay alert ends with the
no-school day to enter. For a closure: `add_exception_day` with the district
(preview first). For a delay: the same with the `until` the alert names
(08:00 plus the delay, or the time a "Delayed until" notice gives), or the
**Delayed until** box under No-School Days.

**After a deploy.** `closings_fetch_now`, then `get_closings_health`: the
Valley News and Metro TV sources should read `ok_empty` or `ok_entries`, and
`directory_missing` should be empty (or null with a `directory_note` on a
storm day, when a quiet county page lists no directory). Check the log for
"Closings watcher (shadow) started".

**Turning it off.** Add `"closings": {"mode": "off"}` to
`sentinel_config.json` and reload the config. `"shadow"` turns it back on.

**Replay.** `get_closings_timeline(date)` gives, per district, the first
sighting per source, every status change, each verdict with its time and
deadline label, what Sentinel actually did that day (closures, exception
day, cancellations), and the recorded truth; plus near-miss names and
source gaps between 18:00 the evening before and 08:15. Record what each
district actually decided with `record_closing_truth` (include districts
that stayed open). `get_closings_fetch(id)` returns a stored raw response.
Raw responses are kept 30 days (each source's newest for good) and the
fetch log 90; sightings, verdicts and truth are kept for good. The
clock Metro TV prints on every page and the NWS feed's `updated` stamp are
replaced with `[time]` before a body is stored, so an unchanged page is
stored once.

## 23. Optional agent-driven upgrades

For ordinary manual upgrades, see §15. The optional upgrade API requires an authorized operator, separate deployment credentials and Windows scheduled tasks. Review the [upgrade boundaries](upgrade_boundaries.md) before enabling it.

The running service never replaces
itself. It stages and dry-runs the package, then starts the scheduled task
**"DL Sentinel Updater"** (SYSTEM, on demand only), which runs
`tools/remote_upgrade.py` from the staged package: back up the code and
database while the service is still running (sqlite backup API on its own
connection, integrity-checked and hashed), stop the service, copy
`sentinel_config.json` (after the stop, since pauses write to it while it
runs), swap the code with `upgrade_install.py`, apply the release's config
patches (`config_patches/`), run `--check-config`, start the service, and
wait for `/healthz` to report the new build with every thread ticking. The
service is down only for the swap and start, not the backup. Any
failure after the swap restores the code and config and starts the old
build. The database is restored only if the new build changed its layout
(tables, columns, indexes): the live one is compared with the backup copy,
and when they match it is kept, so nothing written since the backup is
lost. When the layout changed, or cannot be read, the backup copy goes back
(stale `-wal`/`-shm` removed). A rolled-back upgrade raises a
**critical** "Upgrade Rolled Back" alert a few seconds after the old build
passes its health check: the updater writes the result only then, so the
restored build keeps looking for it after start-up.

Tested in CI by **upgrade-e2e**: every change to the upgrade code, the
installers or the packager runs a real install, upgrade and drill on a
Windows runner under the shipped scheduled tasks
([developer guide](developer_guide.md#tests)).

### One-time setup

1. Configure the [boot task](#starting-on-boot) on the standard Windows installation. Generate a separate signing key on a private console with `.\python_embed\python.exe -c "import secrets; print(secrets.token_hex(32))"`. Set the server's `web.deploy_token` and supply the same value privately to the adapter as `DL_SENTINEL_DEPLOY_TOKEN`. Keep it distinct from API credentials. Restart during a maintenance window.
2. As administrator, run `tools\INSTALL_UPDATER_TASK.bat` on the server. It registers the DL Sentinel Updater task and writes `updater\RUN_UPDATER.bat`.
3. Rehearse an upgrade and rollback on a disposable Windows installation using synthetic data before authorizing a real upgrade. See [upgrade testing](developer_guide.md#tests).

### Cutting a release

1. Build a reviewed package locally. Keep private site packages on trusted storage.
2. Verify the included manifest and checksums against the approved build.
3. Place it in local dist/ or configure an approved DL_SENTINEL_RELEASE_REPO.
4. Obtain operator approval for the chosen version.

### The procedure (what the agent does)

1. Review the expected package source. Preparation uses the local `dist/` build by default.
   If DL_SENTINEL_RELEASE_REPO is configured, the adapter first looks up the
   release using GITHUB_TOKEN, GH_TOKEN or gh auth token. It downloads the zip and manifest into `dist/github/<version>/`
   (kept, so a second prepare does not download again), and checks the
   zip's size and sha256 against the manifest and that `build_info` names
   the version and the tag's commit and is not dirty. A release that fails
   those checks is refused, not swapped for `dist/`. If GitHub cannot be
   reached (the asset downloads come from
   `release-assets.githubusercontent.com`, which the work network may
   block) or has no such release, it falls back to the laptop's `dist/`,
   built from the tag with `tools/package_windows.py`. The result's
   `package.source` says which (`github` or `laptop dist`, with a
   `fallback_reason`). Verify the adapter can reach the service over your approved management network.
2. Snapshot: `/healthz`, `get_fleet_status` (summary and DOWN/WARN list),
   `export_schedule` fingerprint, `list_alerts` counts and criticals,
   `list_jobs`.
3. `upgrade_prepare(version)`. **Stop and ask the operator if any flag is set**,
   quoting it. Otherwise the operator's instruction is the go-ahead. Tell the operator what
   `db_layout.changed` says: `true` means this release changes the
   database layout (a failed upgrade would then put back the backup copy
   of the database), `false` that it does not, `null` that one of the
   builds predates the fingerprint. It is information, not a flag.
4. `upgrade_apply(token)`; poll `get_upgrade_status` every 10 s for up to
   10 minutes (it reads `reachable: false` while the service restarts).
5. Check: build and commit are the target, threads ticking, no room newly
   DOWN (other changes reported, not failed), schedule fingerprint
   unchanged, no new critical alerts, the MCP token still works, and every
   step in the package's `release_checks.md`.
6. Report: the version and time, health, what was checked, backups kept
   and pruned. Then `export_schedule` and commit if anything changed.

| Flag | Meaning | What to do |
|---|---|---|
| `outside_window` | A class is on air, starts within 30 min, or today's classes are not over | Wait for `next_open`, or the operator says to go anyway (`allow_outside_window`) |
| `downgrade` | Not newer than the running version | Use `upgrade_rollback` for going back |
| `dirty_build` | Built from uncommitted code | Rebuild from the tag |
| `config_error` | The patched config fails `--check-config` | Fix the patch; nothing was changed |
| `config_new_warning` | The patched config adds a warning | Read it to the operator |
| `unresolved_placeholder` | A patch needs a value the laptop's config lacks | Add it to the laptop config, prepare again |
| `disk_short` | Under DB × 2 + 500 MB free | Free space on the server |
| `task_missing` | "DL Sentinel" or "DL Sentinel Updater" is not installed | One-time setup above |
| `fleet_job_running` | A reboot/config job is running | Wait for it |
| `upgrade_in_progress` | An earlier upgrade's journal still says running | Read `get_upgrade_status`; see "Clearing a stuck journal" below |

### Upgrade window

Open from the end of the day's last class (one-offs included; cancelled
and paused classes do not count) until 07:00 the next morning, and all day
on a day with no classes, as long as no class is on air or starts within
30 minutes. Tutoring is not a constraint (by design). Settings: the
`upgrade` block ([configuration](configuration.md#upgrade)).

### Backups and pruning

Each upgrade leaves `backups\upgrade_<stamp>_<from>-to-<to>\`: `code\`,
`sentinel_config.json`, `sentinel_history.db`, `manifest.json`,
`journal.json` and `updater_log.txt`. `manifest.json` reads `complete:
true` only once the config copy is in; it also records the database's
layout fingerprint, the config's sha256, the database and `-wal` sizes
before the copy, and how long each part took.

A **refused** run changed nothing, so its backup payload (`code\`, the
database and config copies, the manifest) is deleted at once; its
`journal.json` and `updater_log.txt` stay. An incomplete backup (refused
or interrupted) is listed by `list_upgrade_backups` with `incomplete:
true` and `kept: false`, never takes a `keep_versions` slot, and cannot be
rolled back to. After a **successful** upgrade the updater keeps the
complete backups of the last two versions (`upgrade.keep_versions`),
deletes older ones and old staged packages, and deletes the payload of
older incomplete ones (their journals stay). It never touches the nightly
`sentinel_history-*.db` copies or `schedule_apply_*` backups. A failed
upgrade prunes nothing.

### Reading the journal

`get_upgrade_status` returns the last journal: one entry per step with its
status and a detail line. The steps are `preflight`, `backup` (hot; its
detail gives the database and `-wal` sizes and the seconds for the code
copy, database copy, integrity check and hash), `stop`, `backup config`,
`swap`, `config`, `start`, `health` and `prune`. A refusal at `backup`,
`stop` or `backup config` ends `refused` with the old build running and
nothing changed. After a rollback the `restore` detail says `database
kept: layout unchanged` when the live database stayed.

If the updater itself died part way, the next updater run finds the
journal still `running` and settles it first. If the swap had started, it
restores that backup (keeping the database when its layout is unchanged)
and the journal ends `rolled_back`. If not, nothing had been changed: it
makes sure the service is running and ends the journal `refused`. Either
way the new request is refused and must be made again.

After a rollback the upgrade's own steps keep what
happened to them: the one that failed reads `failed` with the reason, the
ones that never ran read `skipped`, and the old build coming back is three
further steps, `restore`, `start (restored)` and `health (restored)`. The
`stop` step says how the service stopped: `stopped (pid N, by ending task
"DL Sentinel")` when the scheduled task was running it, `stopped (pid N)`
when it had been started by hand and was killed, `was not running` only
when nothing was listening.

### Clearing a stuck journal while the service is reachable

A journal still marked `running` blocks new API upgrades and rollbacks.
If the updater died and the service is reachable, this can now be cleared
from the laptop without the server console:

1. Read `get_upgrade_status` and show the operator the build, journal id and unfinished
   steps. Clearing is an administrative action, not recovery. If a swap was
   interrupted, inspect the running build and health and decide whether a
   separate rollback is needed.
2. Only when the operator says to, call `upgrade_clear_journal(upgrade_id, reason)`
   with that exact id and the reason for clearing it. It refuses if the
   updater process holds its lock, if the scheduled task is running or
   queued, or if task state cannot be established (including a missing task).
   There is no force option. A mismatched id or already finished journal is
   also refused; read status again.
3. Read back the result. The journal ends `cleared`, which means only that
   the journal block was removed. No files were restored, no rollback or
   restart happened, and the tool did not verify service health. The original
   journal is saved beside it as `journal.before-clear.json`; all step
   records, logs and backup payloads remain. Future successful upgrades still
   follow the normal backup-retention policy.
4. Inspect the build and health before separately requesting another upgrade
   or `upgrade_rollback`. A cleared journal will not be automatically recovered
   by the next updater run.

During the code swap, a held file is retried up to four times, with waits of
0.25, 0.5 and 1 second. Copy errors inside a directory get the same bound.
Retries finish a partially copied new directory without repeating the backup
step or replacing the saved old build. If attempts run out, the upgrade follows
its existing rollback path and records any restoration failure.

### Rolling back on purpose

`list_upgrade_backups`, then `upgrade_rollback(backup_id)`: the same
updater restores that backup (code, config **and database**: anything
written since that upgrade is lost) and health-checks the old build. It
always restores the database, whatever its layout (by design), and
only ever picks a complete backup.

### If DL Sentinel is down after an upgrade (`failed_down`)

Both the new build and the restored old one failed their health check.
At the server console, as administrator, run
`C:\DLSentinel-Windows\tools\RECOVER_DLSENTINEL.bat` (optionally with a
backup id). It runs from a copy in `%TEMP%`, restores the newest complete
backup, starts the service and reports. Then read the journal under
`backups\` and `updater\run_updater_log.txt`, and §3.

Codec configuration history retains timestamp offsets from imported manifests
and normalizes aware values to UTC. New reads and filesystem fallback dates use
UTC. Existing naive manifest/database timestamps remain unchanged: they record
wall text without a recoverable historical zone or DST fold. Two legacy fields
retain their prior wall-text ordering; that is not an exact elapsed-time claim.
When one imported field is naive and the existing field is aware (or vice versa),
Sentinel does not guess which is newer or overwrite the existing observation.
A new successful read establishes current UTC evidence. A failed read stays
unread through that transition; it does not become a baseline match.

### Clock evidence and elapsed service health (2.16.0)

Heartbeat completion, process uptime and the age of the last poll outcome use
an in-memory monotonic clock. Wall-clock corrections and daylight-saving
transitions do not change those elapsed ages. A heartbeat on disk is evidence
about the previous process, not proof that a thread in the current process has
completed a pass. The normal startup grace still applies; after it, missing
current-process completion is unhealthy.

New heartbeat and dial-out-probe timestamps carry UTC offsets. Restart downtime
compares their actual UTC instants, including offsets on older aware values.
A naive legacy heartbeat has no recorded historical zone or DST fold, so its
elapsed age is unknown. Sentinel logs that limitation instead of inventing a
"Sentinel Was Down" duration, including mixed known/unknown stale heartbeats.
Legacy naive successful dial-out probes no longer establish a fresh verification;
a new probe can establish it. Historical rows are not rewritten.

Daily maintenance date/hour bookkeeping uses the configured timezone, which
requires restart to change. HTTP feedback checks use monotonic elapsed time while running and a UTC marker
across restarts. A legacy, invalid or future marker triggers one fresh check,
then the normal interval applies. Backup age uses filesystem mtime as a UTC
instant. These changes do not alter raw-poll or open-alert retention policy.

## 24. Zoom status feed (room connector)

The Zoom status watcher reads Zoom's public status page every five
minutes and watches one component, **Zoom Conference Room Connector**: the
service rooms use to join Zoom meetings. It is off unless the config has a
`zoom_status` block (`docs/configuration.md`).

**What it raises.** While Zoom shows the connector as anything but
operational (degraded performance, partial or major outage, maintenance),
one **info** alert, *Zoom status: room connector not operational*, quoting
Zoom's status and any open incident that names the connector. It is raised
once per outage: a later change (degraded to major outage) is a log line,
a restart does not raise it again, and acknowledging it keeps it quiet
until the outage ends. When Zoom shows the connector operational again, the
alert resolves itself ("recovered").

**What to do with it.** It is context, not a fault in Sentinel. If a Zoom
class will not connect while it is open, the cause is probably on Zoom's
side: check the class board's far-end badges (§21) before touching the
room. Zoom's own page has the detail: `https://www.zoomstatus.com`.

**Unknown is not "fine".** A failed fetch, an unreadable page or a status
word Sentinel does not know is *unknown*: logged ("Zoom status: ... unknown")
when it starts and when its reason changes, and nothing else. It never
raises an alert, never resolves one, and never counts as operational. A
long run of unknown usually means the server cannot reach the internet
address in `zoom_status.url` (a firewall or web filter).

**Not in /healthz.** The watcher has no heartbeat and is not a health
component, so Zoom's trouble never turns `/healthz` 503 or fails an
upgrade's health check.

**On and off.** Add `"zoom_status": {}` to `sentinel_config.json` and
reload the config; the log says "Zoom status watcher started (every 300s)".
`"zoom_status": {"enabled": false}`, or removing the block, and a reload
stops it. Stopping it leaves an open alert as it is; resolve it by hand.

---

## 25. Upgrading Pexip (the Management Node and Conferencing Nodes)

This is Sentinel's side of a Pexip upgrade. Follow Pexip's own upgrade
path for the versions involved.

**Before the window (any day that week):**

1. Sentinel runs 2.17.0 or later. That release sends every dial with
   `streaming: false`, keeps a new VMR's id (Pexip answers a create with an
   empty 201 and the id only in `Location`), and clears a PIN with `""`.
2. `start_pexip_smoke_check` (read-only), then `get_job`. Expect `pass`.
   Keep the result: its `registrations`
   row is the figure to compare with afterwards.
3. `start_pexip_smoke_check` with `write: true`. This creates, edits and deletes
   one temporary VMR (`dl-sentinel-smoke-<hex>`, tag `dl-sentinel-smoke`).
   No class or managed room is touched.
4. Check that nothing in the window needs Pexip. Use `list_occurrences` for the day;
   a bridged class, or any dial-out fallback, needs it.

**During the window.** Do nothing in Sentinel. While the Management Node is down, VMR
reconciliation fails and raises *VMR Reconciliation Failed*. Readiness treats Pexip
as unknown ("do not check"), so it does not block rooms. If the node comes back
listing none of the VMRs Sentinel created, Sentinel raises *VMR
Reconciliation Skipped* and recreates nothing (`_listing_lost_every_vmr`).
That is the node still settling, not real deletions. Run the smoke check again.

**After each step, and after the last:**

1. `start_pexip_smoke_check` (read-only). The `versions` row must show
   every node on the target. A mixed set means nodes are still upgrading.
   Any `fail` row means stop. Read its `detail` and `data`:
   - `schemas` fails: a field Sentinel relies on is gone.
   - `dial_request` fails: the dial body no longer fits the schema.
   - `filters` fails: the node refuses a filter Sentinel sends.
   - `managed_vmrs` fails: VMRs are missing.
   - `registrations` fails: no room is registered on a configured node.
   A `warn` on `schemas` lists relied-on fields whose type, default or
   choices changed; read `data.diffs` before the next class.
2. `start_pexip_smoke_check` with `write: true`. Optionally add a
   `dial_destination` that the operator names, such as a test endpoint or an idle room
   outside class time. That dials it into the temporary VMR and hangs up,
   which proves the dial command end to end. An unanswered dial is a
   `warn`, not a failure: the command being accepted is the test.
3. Compare `registrations` with the pre-upgrade run. Rooms that dropped
   to "only elsewhere" register against a node address that is not in
   `configuration/v1/worker_vm`, and readiness will not count them.
4. Once the upgrade is accepted, commit the new baseline. Write the job's
   `schema_snapshot` into `sentinel/pexip_schema_baseline.py` (`SCHEMAS`, with
   `PEXIP_VERSION` set to the `versions` string) and ship it in the next
   release. Until then, every run reports the 30.1 → new differences under
   `schemas`. That is expected and is a `pass` unless a relied-on field changed.

**On the first school day after the upgrade,** watch the first Pexip-verified dial
(`get_log`, the board): a `connect_time` on the leg is the signal Sentinel
uses. If dial-outs are refused, `get_log` shows the node's HTTP 400 body.
Quote it to the operator; the dial body is `sentinel/pexip.py:dial_body`.
