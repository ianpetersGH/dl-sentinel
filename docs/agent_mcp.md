# Agent broker and laptop MCP adapter
> **Private site data.** Keep real settings, schedules, logs, tutoring data and
> device snapshots in restricted storage. Any references below to keeping or
> committing these files mean a separate private site repository. The source
> tree and default packages contain examples only. Use --site-dir only for
> private Windows builds.


DL Sentinel exposes a named, typed HTTP broker for automation and a small MCP
stdio adapter that runs on an operator laptop. The production host runs only
the existing Flask service. It does not run an AI agent or MCP server.

## Start the laptop adapter

The adapter is optional. From a source download, copy `.mcp.example.json` into your client's local configuration. Set the working directory to the source root and point `command` at the absolute path of your virtual environment's Python executable. Set `DL_SENTINEL_BASE_URL` and `DL_SENTINEL_TOKEN` through the client's environment. Use a named token with only the required scopes. Keep credentials out of source control, command history and client configuration files.

| Server | Base URL |
|---|---|
| Sandbox on this computer | `http://127.0.0.1:8088` with the temporary printed bearer token |
| Windows launcher on this computer | `http://127.0.0.1:8090` |
| Bare application on this computer | `http://127.0.0.1:8080` |

Loopback always means the computer running the adapter. For another server, use its approved management URL. Both the template and the adapter default to loopback port 8090. Explicit `--base-url` takes precedence over the environment. For a manual stdio session, run `python tools/sentinel_mcp.py` from the activated environment. The process waits for an MCP client. Verify the target with a read before requesting any changes.

## Fleet reads

Six read-only pass-throughs over the endpoints the dashboard itself uses
(#284). They are what makes "read current state before making a mutation"
followable: before them the typed surface could schedule a class and reboot a
codec but could not name a single device, and every fleet read went around the
adapter to raw HTTP, losing its authentication, its error translation and the
argument checking in `call_tool`.

| Tool | Endpoint | Returns |
|---|---|---|
| `get_fleet_status` | `GET /api/status` | Every device, plus `summary`, poll interval and school hours |
| `get_device` | `GET /api/device/<name>` | One device with uptimes, sparkline, 30-day scorecard and events |
| `get_room` | `GET /api/room/<name>` | The single-room troubleshooting view: the device payload, 30 days of the room's own call legs, and the config block |
| `list_alerts` | `GET /api/alerts` | Active and recently resolved alerts, severity counts, `unalerted_failing` |
| `get_sweep` | `GET /api/sweep` | Problem devices grouped by school |
| `get_log` | `GET /api/log` | The last 100 lines of the in-memory service log |
| `get_db_stats` | `GET /api/db-stats` | The database's size: per table rows, `bytes` (table plus its indexes), `table_bytes`, `index_bytes`, largest first; `page_size`, `page_count`, `freelist_count`, `file_bytes`, `free_bytes`, `wal_bytes`, `method` |

`get_fleet_status` also carries `dial_direction`: who dials the rooms at
the next bell, and whether that is the config file or a runtime override.
`get_dial_direction` returns just that block.

`get_device` and `get_room` take `name` and percent-escape it into the path,
so ordinary room names with spaces — `South Pinehurst DL Room 1` — work as
typed. An unknown name is the endpoint's 404, surfaced as a tool error.

`get_fleet_status` takes an optional `status` filter, one of `OK`, `IN_CALL`,
`WARN`, `DOWN`, `PAUSED` or a list of them, because the usual question is
"which rooms are down" and the unfiltered answer is every device in the fleet
with sixteen fields each. The filter narrows the `devices` list only:
`summary` still describes the whole fleet, and the response carries
`status_filter` to say the list was narrowed. An unrecognised status is an
error rather than an empty list.

Pick the narrowest read that answers the question. `get_sweep` is the
everything-not-healthy summary grouped by school; `get_fleet_status` with a
filter is the same population with the full per-device detail; `get_room` is
the one to reach for before `prepare_listenport` or `prepare_reboot`, since
`config.auto_answer` and `config.protocol` appear in no other read and decide
whether a dial-out can work at all.

`list_alerts` is the durable record. Read `unalerted_failing` alongside
`counts`: acknowledged alerts leave the panel while the room stays broken, so
zero counts do not mean a healthy fleet. `get_log` is the volatile
counterpart — an in-memory ring, lost on restart, useful for what just
happened and never as evidence of what happened yesterday.

`get_db_stats` answers "what is making the database big". It reads
on a second, read-only connection, so it never blocks the service, and may
take a few seconds on a large file. With SQLite's `dbstat` table the bytes
are exact (`method: dbstat`); without it they are row counts times the
average length of each table's newest rows (`method: estimate`, with a
`note`), close enough to rank the tables. `free_bytes` is space pruning
has freed inside the file, which new rows reuse.

These are reads. Pausing a device, acknowledging an alert and reloading config
remain browser-session operations and have no tools; see the authentication
boundary below.

## Scheduling tools

The typed scheduling surface is:

- `list_series`, `get_series`, `create_series`, `update_series`,
  `copy_series`, `retire_series`, `pause_series`, `resume_series`
  (`unpause_series` is the same call)
- `list_occurrences`, `get_occurrence`
- `cancel_occurrence`, `uncancel_occurrence` — call off (or restore) one
  class on one date; `get_occurrence` returns the reason as `cancel_reason`.
  A class a district closure cancelled is refused by `uncancel_occurrence`
  (HTTP 409); `remove_exception_day` with that district restores it
- `list_exceptions`, `preview_exception_day`, `add_exception_day`,
  `remove_exception_day` — no-school days. Each takes an optional `district`
  (a device `school` value; `list_exceptions` returns them as `districts`).
  Left out, or "All", the day shuts every district. A district's day leaves
  its rooms out of every class that date and cancels a class left with fewer
  than two sites; a real far end counts only when
  `outside_participant_expected` is true. A Zoom bridge holding only our
  rooms does not add a site.
  `preview_exception_day` writes nothing and returns `cancelled` and
  `trimmed` class lists — call it first and show the result.
  `until` ("HH:MM", with a district only) makes it a delayed opening: only
  classes starting before `until` lose the district's rooms. A
  2-hour delay is `until` 10:00 (08:00 plus N hours).
- `list_vmrs`, `create_vmr`, `update_vmr`, `delete_vmr`
- `list_external_destinations`, `create_external_destination`,
  `update_external_destination`, `delete_external_destination`
- `import_schedule_dry_run`, `import_schedule_commit`
- `export_schedule` — the whole schedule as the six files the repo keeps it in
- `apply_schedule` — the five CSVs, edited, applied to the running server
- `get_dial_direction`, `set_dial_direction` — who dials the rooms at the bell
 , see below

CSV commit requires the exact `csv_text` reviewed by dry-run and the returned
`confirm_token`. The adapter builds the multipart request locally.

## The schedule as files

`export_schedule` takes no arguments and returns
`{"files": {...}, "metadata": {...}}` from `GET /api/schedule/export?format=json`
— five CSVs (classes, no-school days, cancellations, meeting rooms, outside
destinations) plus `EXPORTED_FROM.json`, as text. It is the whole schedule
every time: a subset could not be diffed against the copy committed in the
repo, and that diff is the only reason the format exists.

`metadata` carries `exported_at`, `source_host`, `sentinel_version` and a
`fingerprint` — the SHA-256 of the five CSV bodies. The same database exports
byte-identically every time, which is what makes both the diff and the
fingerprint trustworthy.

`apply_schedule` is the other direction: it sends the five CSVs to
`POST /api/schedule/apply`, which plans and writes them against the running
service — no files copied to the server, no service stop. Arguments:

- `files` — `{filename: csv text}`, all five CSVs. The whole schedule, always:
  a class, room or destination absent from the files is retired.
- `base_fingerprint` — `metadata.fingerprint` from the export the files were
  edited from. If the live schedule has moved since, the call fails with
  HTTP 409, `"stale": true` and a unified `diff`, and writes nothing. Omit it
  to skip the check.
- `force` — apply despite a stale base, discarding what the diff shows.
- `dry_run` — return the plan and write nothing.

There is no confirm token and no school-hours guard. The planner itself
refuses (HTTP 422, with `errors`) if a class it would change is on air, or the
files do not validate. A write that stops part way is HTTP 500, naming the
backup to restore from. A successful apply copies the database to
`backups/schedule_apply_<stamp>/` first, deletes retired rooms' conferences on
Pexip inline, triggers a materialize pass so new rooms are provisioned, and
returns `plan`, `counts`, `notes`, `backup`, and the schedule as it now stands
(`files` + `metadata`) — write those into the private site repo's `schedule/` and commit, so
the repo stays a record of production.

For a single change the granular tools are simpler: `create_series`,
`update_series`, `create_vmr` and so on. `update_vmr` (`vmr_id`, `name`, and
optionally `pin` / `host_view` / `guest_view`; the alias is immutable) and
`update_external_destination` (`destination_id`, `destination`; the name is the
identity and does not change) edit in place, so every series keeps pointing at
the same id.

`tools/schedule_sync.py --apply` remains as the offline fallback for when the
service is down (`docs/runbook.md` section 17).

## Who dials the rooms at the bell

Since #338 Pexip dials each room into the class VMR by default (`dial_direction`
in `sentinel_config.json`, default `pexip`; `codec` is the old behaviour, the
room dialling in). `set_dial_direction` is the rollback that needs neither a
file edit nor a restart:

- `set_dial_direction {"direction": "codec"}` — from the next class the
  scheduler starts, rooms dial in. Persisted; survives a restart.
- `set_dial_direction {"direction": "pexip"}` — the reverse. Refused when no
  `pexip` block is configured.
- `set_dial_direction {"direction": "config"}` — clear the override, so the
  file's value applies again.
- `get_dial_direction` — `{"effective", "source", "config", "override",
  "pexip_configured"}`;
  `source` is `override` or `config`. `get_fleet_status` carries the same
  block, and the dashboard shows it, marked when overridden.

It applies to the **next** class the scheduler starts. A class on air keeps the
direction it was placed with, so it will not rescue a room that is failing
right now; that is the class board's per-room **Re-dial via codec**, which has
no MCP tool. Read `get_dial_direction` before and after, and say in the report
which classes are still on air under the old direction.

## Classes on somebody else's bridge

A class can be held on an external bridge — a professor's Zoom meeting, a
partner's SIP room — instead of one of our VMRs. The registry names
them, so a class points at `College SOC 150A` rather than at a retyped dial
string.

`create_external_destination` takes `name` and `destination`: paste the
finished dial string. A `zoomcrc.com` address is checked against Zoom's own
field rules and stored in canonical form, so the same meeting registered twice
in different notations is one row. Anything else is validated loosely, because
the registry is general. A duplicate name is refused; the name is unique
whatever its case, since it is what CSV and DL Junction rows resolve by.

`delete_external_destination` takes `destination_id` and is **refused while an
active class still dials the room** — an error naming those classes, not a
silent repoint of next Tuesday's lesson. Retire or repoint them first. A
meeting that moves is `update_external_destination` instead, which keeps the
id and the name. There is deliberately **no prepare/apply pair and no job**:
these are ordinary scheduling writes against DL Sentinel's own database, not a
fleet operation that touches a codec or the Management Node.

`create_series` and `update_series` gained `external_destination_id` and
`external_mode`, and `vmr_alias` is **no longer unconditionally required**: an
external class has no alias of its own. Pass **exactly one** of `vmr_alias` and
`external_destination_id`. The server refuses both and neither with an HTTP
400 that names the two fields; the adapter passes the call through and keeps
no copy of the rule. An existing call that passes
`name`, `vmr_alias`, `start_time`, `end_time` and `participants` behaves
exactly as it always has and creates an ordinary VMR class.

`outside_participant_expected` is an optional boolean on create/update and
is returned by series, copies and occurrence reads. Send `false` when moving
a room-to-room class onto a Zoom bridge with no actual outside participant.
Meeting ownership alone does not decide this. Missing creates retain legacy
external=true/VMR=false defaults; missing edits retain the existing value.
The field survives export/import, district-closure and delay previews, and
materialization. It does not change an external destination's registry kind.

`external_mode` is `direct` by default **on a create**: every codec dials the
bridge itself and no VMR is provisioned. On an `update_series`, omitting it
means *keep the mode the class already has* — a field you did not send never
changes a class, so an ordinary edit cannot silently unbridge one. `bridged` provisions the class VMR as usual and has
Pexip dial the bridge out into it. A bridged class needs a real alias and the
body cannot carry one, so **the server allocates it** — read it back from
`list_series` rather than assuming one. A bridged class's room also shows up in
`list_vmrs`, named after the class — whether the server allocated the number or
the class was converted from an ordinary VMR class onto an external room. The
number stays claimed for good, so an edit that moves the class off it never
frees it for another class. A direct
class stores an empty `vmr_alias`; that is not a broken row, it is what tells
the materializer there is no conference to build.

Two classes on one external room at overlapping times conflict and are refused,
exactly as two classes on one VMR alias are.

## Setting up a Zoom meeting for a class

For an existing VMR or bridged class, use the
[reviewed migration tools](zoom_migration.md#api-and-mcp): prepare, inspect the
exact plan, then apply only after the operator's approval. A newly created
meeting returns a second review before switching the class. Preserve uncertain
results for reconciliation; never repeat a create. List/status and rollback
tools retain the history and identify meetings left for deliberate cleanup.

When someone asks for a Zoom meeting with a DL room connected,
`zoom_create_meeting` creates the meeting under their Zoom account and returns
everything the rest of the job needs. The whole job:

1. `zoom_create_meeting` with `host_email`, `topic`, and either `date`,
   `start_time` and `end_time` for a one-off, or `recurring: true` for a
   term-long class. Show the operator what you are about to create first: it puts a
   meeting on a teacher's Zoom calendar.
2. Read `warnings`. Each one is a room-safe setting Zoom did not apply as
   asked (an account lock, usually), or a missing room passcode. The meeting
   exists either way. Tell the operator before pointing a class at it.
3. `create_external_destination` with the returned `crc` as `destination`.
4. `create_series` with `external_destination_id`, the rooms and the times.
5. Draft (do not send) the email to the requester with `join_url` and
   `passcode`.

A host who is not on the configured Zoom account, is not Licensed, or is not active is refused
before anything is created: a room cannot join a meeting whose host is
unlicensed. Meetings on another organisation's account (a partner college, Partner) are out of
reach; those stay as pasted CRC strings.

`zoom_get_meeting` with a `meeting_id` reads any meeting on the configured Zoom account back in
the same shape, warnings included. Use it to check a meeting someone made by
hand before a class is pointed at it.

The tools answer "Zoom API not configured" (HTTP 503) until the app has the
meeting scopes (`docs/runbook.md` §20). Neither tool is a fleet job: no
`get_job` polling.

## Tutoring sessions

The Tutoring tab is a separate schedule of Zoom tutoring sessions,
imported from the tutoring coordinator's CSV and watched through the Zoom API.
It shares nothing with the DL classes above: no series, occurrence, room,
exception day or alert is involved, and nothing here dials anything.

- `list_tutoring_sessions(date?, week?, status?, variance?)` — one day
  (`date`, `YYYY-MM-DD`), one week (`week`, any date in it), or the current
  week when neither is given. `status` is one state or a list of them:
  `scheduled`, `waiting`, `live`, `completed`, `late_start`, `not_started`,
  `unknown`. `variance` is one variance code or a list of them —
  `no_meeting`, `late_start`, `early_end`, `short_together` — or `"any"` for
  every session with at least one flag; with `status` too, both must match.
  An unknown status or variance is an error, not an empty list. Each session
  carries its `course` and the student's `district` (`""` when the sheet
  named none); the tab calls it "Math - Southwood". The reply
  carries `monitor` — whether Zoom is configured, the last error, any
  rate-limit backoff, and the variance thresholds (`late_start_grace_min`,
  `early_end_grace_min`, `min_together_pct`).
- `get_tutoring_session(session_id)` — one session, with its anonymous
  join/leave `segments` (two timestamps each; no participant identity exists
  anywhere to return).
- `import_tutoring_schedule_dry_run(csv_text, summary?)` /
  `import_tutoring_schedule_commit(csv_text, confirm_token)` — the same pair as
  the schedule import. The dry run writes nothing and returns every session
  with its resolved 24-hour time beside the cell it came from (`source`,
  `rule`), the errors (each naming its row) and warnings, and per week what a
  commit would add, keep and remove. Show the operator that, and commit when the operator says
  so, passing the exact `csv_text` and the returned `confirm_token`. A commit
  replaces the file's weeks; sessions matching an existing one keep what was
  observed about them. A header `start,TO,end,...` is a date range whose
  blocks repeat weekly (from the current week on), and a `Days Off:` row
  removes dates (`docs/how_to_use.md` §5b) — so a year's schedule is one
  header per student, not a week per header. For such a file pass
  `summary: true`: the thousands of sessions are left out, and each entry in
  `courses` carries its resolved week (`pattern`), `from`/`to`,
  `first_date`/`last_date` and session count, which is what to show the operator. The
  year's file is kept as `schedule/tutoring/<year>.csv`; change the schedule
  by editing it and importing all of it, then commit the file.

Each session's `state` and `state_detail` say what is known; `unknown` with
"Zoom API not configured" is the normal answer until the Server-to-Server
OAuth app exists, and is not a fault. What each state means is in
`docs/runbook.md` §19. Removing an imported week is a browser-session action
on the tab and has no tool.

Each session also carries `variances` — where the meeting departed from the
schedule, as a list of `{code, label, minutes, text}` (plus `pct` on
`short_together`), judged by the server — and the figures behind them:
`scheduled_min`, `end_early_min`, `together_sec`, `together_min`,
`together_pct`. Quote the `text`s rather than recomputing them. They are
flags, not states, and raise no alert. `scheduled`, `waiting` and `unknown`
sessions never carry one, so while Zoom is not configured an empty list
means **no Zoom data**, not "nothing went wrong" — say that, not "no
variances". Until a session is `final` the figures come from live polling
(an end up to one poll late; time together under-counted if the meeting was
restarted); the report replaces them. The definitions are in
`docs/api.md` ("Tutoring") and `docs/runbook.md` §19.

## Closings watcher (shadow)

The closings watcher reads public school-closings listings and
reports what Sentinel would do. It never changes the schedule. See the
runbook §22.

- `get_closings_health()` — per source: last fetch and success, consecutive
  failures, last error class (`dns`, `tls`, `timeout`, `connect`,
  `http_<status>`, `parse`), last change, parse state, and for Metro TV any of
  our names missing from the county directory. Also mode and pass times.
- `closings_fetch_now()` — one pass over every source now; returns the
  health snapshot. The post-deploy proof the server reaches the sources.
  Refused (409) when the watcher is off.
- `list_closing_sightings(date?, district?, source?, include_unmatched?)` —
  listings, newest first; unmatched names only with `include_unmatched`.
- `list_closing_decisions(from?)` — the current verdict per district and
  school date, with the impact (occurrence ids it would cancel or trim).
- `get_closings_timeline(date?)` — the replay report for one school date.
- `get_closings_fetch(fetch_id)` — one stored raw response. Bodies are
  kept 30 days (each source's newest always) and fetch rows 90, so an
  older fetch reads back with `body: null` or not at all.
- `record_closing_truth(date, district, decision, detail?, heard_at?,
  heard_from?)` — what a district actually decided (`open`, `closed`,
  `delayed`, `early_dismissal`, `remote`). Writes one row and nothing else.

## Upgrading prod

Signed with the deploy token (`--deploy-token`, `DL_SENTINEL_DEPLOY_TOKEN`,
or `web.deploy_token` in the repository's `sentinel_config.json`), not the
API token; without one these six and the two config-change tools refuse,
and the rest work. The
procedure the agent follows is the runbook's §23.

- `upgrade_prepare(version?, package_path?, allow_downgrade?)`: when DL_SENTINEL_RELEASE_REPO is set and a version is supplied, downloads that tag's release package from GitHub (token from
  `$GITHUB_TOKEN`, `$GH_TOKEN` or `gh auth token`; cached in
  `dist/github/<version>/`) and checks its size, sha256, version, commit
  and clean build; a release that fails a check is refused. If GitHub is
  unreachable or has no such release, it uses the laptop's
  `dist/DLSentinel-Windows.zip` instead, as does an explicit
  `package_path`. `package.source` in the result is `github` or `laptop
  dist`, with `fallback_reason` when it fell back. It refuses a dirty build
  or the wrong version either way, then stages and dry-runs the package
  on the server. Returns the plan, the config changes
  (masked), new config warnings, the window, disk, `flags` and a one-use
  `token` (30 min). Any flag means stop and ask the operator. It also returns
  `db_layout` (`running`, `package`, `changed`): whether this release
  changes the database layout, `null` when a build predates the
  fingerprint. It is not a flag; report it to the operator.
- `upgrade_apply(token, allow_outside_window?)`: the go-ahead. 202; the
  backup runs with the service up, then it is down for the swap and
  start while the updater works.
- `get_upgrade_status()`: the journal and updater log; `{"reachable":
  false}` while the service is restarting.
- `list_upgrade_backups()`: upgrade backups and which are kept. An
  `incomplete` one (a refused or interrupted run, journal only) is never
  kept and cannot be rolled back to.
- `upgrade_rollback(backup_id, allow_outside_window?)`: put a backup back.
- `upgrade_clear_journal(upgrade_id, reason)`: clear the current stuck
  `running` journal, only after reading `get_upgrade_status`, showing the operator
  the unfinished steps, and getting his go-ahead. Pass its exact
  `upgrade_id` and a reason (1 to 500 characters). The signed admin route
  is `POST /api/admin/upgrade/clear`. It refuses an active updater process,
  a queued/running scheduled task, and missing or unknown task status.
  Returns the journal with state `cleared`; it does not restore files,
  roll back, restart the service or verify health. The original journal
  is saved as `journal.before-clear.json`; steps, logs and backups remain.
  Inspect the running build and health before any separate upgrade or rollback.

## Config-only changes

Also signed with the deploy token. Applied live with no restart, with the operator
present; the runbook's §4 *Config-only changes* has the procedure.

- `prepare_config_change(operations, description?)`: `operations` is a list
  of `config_patches/` ops (`{"op": "set", "path": "far_end.alert_after_min",
  "value": 7}`, `upsert_device`, ...). Dry-runs them on a copy of the live
  config with the install's `--check-config`. Returns `config_diff`
  (masked), `check_config`, `needs_restart` (settings a reload cannot
  apply), `flags` and a one-use `token` (30 min; none when a flag stops it).
  Writes nothing.
- `apply_config_change(token)`: the go-ahead. Refuses (409) if the file
  changed since prepare or an upgrade is running. Backs the file up to
  `backups\config_<stamp>.json`, writes it, checks it, reloads it, and puts
  the backup back on any failure. Returns `applied`, `backup`, `reload` and
  `needs_restart`.

## Fleet tools and jobs

These are the reads that go out and touch equipment, so they run as jobs
rather than answering inline like the fleet reads above. They are
`start_codec_config_snapshot`,
`start_auto_answer_survey`, `start_pexip_routing_report`,
`start_pexip_capture`, `start_pexip_smoke_check` and `start_crestron_probe`.
A start returns HTTP 202
data containing a job id. Poll with `get_job`; `list_jobs` returns the active
job and recent history.

`start_pexip_smoke_check` checks the Pexip Management Node before and after
an upgrade (runbook §25). With no arguments it is read-only. It checks:

- node versions;
- every resource Sentinel uses against the committed 30.1 schema baseline
  and against the bodies Sentinel sends (the dial's `streaming` included);
- declared filters;
- a five-per-page conference listing, which forces pagination;
- live participant fields;
- managed VMRs and their stored ids;
- rooms registered on configured nodes;
- `system_location`, routing rules and history.

`write: true` adds a temporary VMR (`dl-sentinel-smoke-<hex>`, never a
managed tag). It is created (the id must come back), given a PIN that is then
cleared, deleted, and confirmed gone. `dial_destination` needs `write` and
dials that alias into the temporary VMR, then hangs up. It rings a real
endpoint, so use only one the operator named.

The result has `verdict` (`pass`, `warn` or `fail`, the worst row), `versions`
and `checks`, one row per check with `status`, `detail` and `data`. It also
has `schema_snapshot`, the live schemas in baseline form, which is what to
commit once an upgrade is accepted. A refused login or an unreachable node
stops the pass after the first row, with `stopped` saying which.

`list_jobs` lists summaries, not results: each completed job's id,
operation, status, times, error type and message, `result_size` (its
result's length in JSON characters), `result_lengths` (the length of each
list or object in it), and its `ok`, `summary` or `counts` as `result_ok`,
`result_summary`, `result_counts` when the result has them and they are
small. Newest first, at most `limit` (default 20). `operation` and `status`
(`succeeded` or `failed`) narrow the list; `total_completed` and `matched`
say how many were retained and how many matched. `get_job` returns one job's
full result. `full: true` puts the full results back in the list, which can
run to megabytes; it is rarely what you want. The adapter trims on its own
side too, so the listing is small even from a server older than these
arguments.

`get_job` returns the whole job by default, and that is what a prepare/apply
pair needs: pass the plan on exactly as it came. Two options make a large
result readable. `summary: true` drops the result body and gives the same
summary a listing does; use it while polling a job whose result is big
(a fleet config snapshot runs to megabytes). `rooms: [...]` keeps, in every
list of per-room rows in the result, only those rooms' rows, and adds
`result_filter` (`kept` and `dropped` per list, `not_found` for a name that
matched no row). A row's room is its `room`, `device_name` or `name`;
everything else in the result is untouched. A filtered plan is for reading
only: an apply tool needs the unfiltered job. Both are applied by the
adapter as well, so they work against a server older than them.

Only one fleet job runs at a time. A second start returns 409 while one is
active. The latest 20 completed jobs are retained in process memory. Restarting
DL Sentinel clears job state. There is deliberately no cancellation endpoint.

The codec snapshot result includes the complete flattened setting list and raw
configuration XML returned by each codec, and a `history` summary: the
snapshot is also recorded in the codec config history and raises or resolves
`Config drift` alerts, as the nightly read does (see "Codec configs" below). The AutoAnswer survey includes live
and configured values. The Pexip report returns routing rules, locations,
proxies, registrations, devices, and outbound history. Crestron accepts
controller inventory records but sends only the fixed read-only CTP command
allowlist.

## Codec configs

The Configs tab's data, read-only towards codecs:

- `list_codec_configs` returns one row per codec room: `status`
  (`matches`, `drifted`, `different_codec`, `unread`, `never_read`,
  `no_baseline`, `paused` — the monitor flag is off, so the nightly read
  skips it) and its `status_text`, `last_read_ok` (backed up),
  `last_confirmed_unchanged`, `last_changed`, `last_attempt`, `last_error`,
  `baseline_set_at`, `baseline_source`, `drift_count`, `device_change`,
  `firmware_change`, the latest firmware and serial, and for an unread room
  `last_good_status`. It also returns the nightly schedule and the latest
  check job.
- `get_codec_config_history` (`room`) returns that row and the room's
  versions, newest first, each with how many settings changed from the one
  before.
- `diff_codec_config` (`a`, `b`, optional `show_all`) compares two configs.
  A reference is a version id from the history, `baseline:<room>` or
  `latest:<room>`; the two may be different rooms. Differences come grouped
  by section as `changed`, `removed` (only in A) and `added` (only in B),
  each with full `xConfiguration` lines. Settings that move by themselves,
  and added/removed settings when the firmware differs, are hidden and
  counted unless `show_all`. `notes` carries the ListenPort warning and any
  serial or firmware difference.
- `start_codec_config_check` (optional `rooms`, default every monitored
  codec room; a paused room is read only when named) starts a read as a
  job; poll `get_job`. Its result counts rooms read,
  drifted, on a different codec and unread, and the alerts raised or
  resolved.

An unread room is never reported as unchanged or drifted: its status is
`unread` (or `never_read`), and its last good version is kept. There is no
tool to accept a baseline yet; a new baseline is a re-snapshot and commit in
`codec_configs/`, shipped in the next package. `start_codec_config_snapshot`
helps with that from the node: each readable room's row carries
`snapshot_file` (`path`, `text`), the exact file
`tools/snapshot_codec_configs.py` would write. Commit it as is. That is how a
room the operator workstation cannot reach gets a new baseline.

## Reading a codec through the node

`read_codec` (`room`, `location`, optional `raw`) is one read-only getxml
of one room, sent from the Sentinel node. It reaches every room the node
does, including rooms the operator workstation cannot reach, so codec
diagnosis no longer needs `tools/dev/codec_get.py` on a laptop.

- `location` is a getxml location under `/Status` or `/Configuration` only:
  node names and numeric indexes, e.g. `/Status/HttpFeedback`,
  `/Status/Diagnostics`, `/Status/SIP/Registration`,
  `/Configuration/HttpFeedback`. Anything else (`/Command`, `/web/...`, a
  query string) is a 400.
- It answers inline (not a job, no `get_job`): `lines` in the codec's own
  form (`xStatus HttpFeedback 1 Status: Failed`, `xConfiguration ...`),
  plus `product`, `version`, `protocol`, `latency_ms`. `raw: true` adds the
  XML (`xml`, cut at 200,000 characters with `xml_truncated`). An empty
  answer is `lines: []` with a `note` that nothing is there right now
  (`/Status/Call` on an idle codec); that is not an error. An error
  document (a location the software lacks) comes back with a `note` saying
  so; a room that does not answer is a 502 naming the error.

## Changing a codec setting

`prepare_codec_config` / `apply_codec_config` change any `xConfiguration`
value on explicitly named rooms, the way a setting such as `HttpFeedback
TlsVerify: Off` would otherwise be changed by hand on each codec. They follow the same prepare/apply contract
as the pairs below.

`prepare_codec_config` input:

- `rooms` (required): exact device names. There is no whole-fleet default.
- `settings`: `{path: value}` for every room, e.g.
  `{"HttpFeedback TlsVerify": "Off"}`. Several at once are fine.
- `room_settings`: `{room: {path: value}}`, adding to or overriding
  `settings` for one room. Every room needs at least one setting from
  either. This is what a rollback uses.
- `allow_risky`: see below.

A path is written the way the `codec_configs/` baselines write it, without
the value: `HttpFeedback TlsVerify`, `Conference AutoAnswer Mode`,
`Video Output Connector 2 MonitorRole`. A leading `xConfiguration` is
ignored, so a baseline line's path pastes straight in, and TC7's
everything-indexed form (`Conference 1 AutoAnswer 1 Mode 1`) is accepted
too. Name an index where a section has several instances. Password-type
settings are refused: a codec reads them back as `***`, so the write could
never be verified.

The prepare job reads each room once (the narrowest getxml covering the
settings, falling back to the whole `/Configuration`) and writes nothing.
Its result has a row per readable room: `product`, `version`, `in_call`,
`action` (`write` or `none`), and per setting `current`, `desired` and
`status`:

- `change`: will be written. `unchanged`: already the desired value (case
  is ignored: codec enumerations store their own case).
- `not_supported`: this room's software has no such setting (TC7 has no
  `HttpFeedback` configuration at all). The rest of the room still goes.
- `needs_index`: a section with several instances here; the `detail` lists
  them. `not_a_setting`: the path names a section, not a value.

A room that cannot be read is an entry in `errors`, not a failed job.
`summary` counts rooms to write, unchanged and unreachable, lists
`rooms_in_call`, counts each path's statuses in `by_path`, and lists
`not_found_anywhere` when a path exists on no room read (usually a typo).
Since prepare writes nothing, it doubles as a fleet-wide read of a
setting.

Show the operator the rows that will change. On his yes, `apply_codec_config` with
the exact `plan`, plus:

- `allow_risky`: needed again if the plan has a risky path.
- `skip_in_call` (default false): a configuration write does not normally
  drop a call, so in-call rooms are written and reported with
  `in_call: true`. With `skip_in_call` they are left alone
  (`skipped_in_call`). There is no school-hours gate.

Apply re-reads every room first and refuses the whole job, writing
nothing, if any room's values, software or the plan itself changed, or a
room no longer answers (re-run prepare). It then saves the plan as a
before-state file under `backups/agent-writes/`, sends each room one
`/putxml` Configuration document with only its changed settings, waits
three seconds, and reads every written room back. Each room in `results`
is `verified`, `failed` (the codec refused the write, or the read-back
does not match: `error` says which), `skipped_in_call` or `unchanged`. A
failed room does not stop the others, and the job still succeeds: check
`ok` and `counts`, and report every failed room.

The apply result also carries:

- `rollback`: `{rooms, room_settings[, allow_risky]}` holding every
  attempted setting's before-value. Rolling back is
  `prepare_codec_config` with exactly those arguments, review, then
  `apply_codec_config`: the same stale-safe path, not a blind restore.
- `baseline`: what the committed baselines say about the rooms this apply
  changed. `rooms` (and `files`, their `codec_configs/` files) are the ones
  whose written settings now differ from their baseline, or have no
  baseline to compare: the nightly drift check will raise `Config drift`
  for them until the baseline is refreshed, and `note` says so. Accepting
  the change means re-snapshotting: run `start_codec_config_snapshot` with
  those rooms and commit each row's `snapshot_file` into `codec_configs/`.
  `matches_again` lists the rooms whose written settings now equal their
  baseline (a rollback, usually): there is nothing to re-snapshot for
  them, and re-snapshotting would accept whatever else has drifted on the
  room. Only the written settings are compared;
  `start_codec_config_check` reads a whole room. Drift itself is unchanged.

### Risky paths

These are refused unless `allow_risky: true` is passed to prepare and
again to apply, because a wrong value can cut Sentinel off from the codec
or skip a safer tool's checks (`RISKY_PATHS` in
`sentinel/codec_settings.py`). Matching ignores case and indexes; each
entry covers everything under it.

| Path | Why |
|---|---|
| `SIP ListenPort` | Use `prepare_listenport` / `apply_listenport`, which proves a dial-out afterwards |
| `NetworkServices HTTP*` (HTTP and HTTPS) | Sentinel reaches the codec over HTTP(S) |
| `NetworkServices XMLAPI` | Sentinel drives the codec through the XML API |
| `Network IPv4`, `Network IPv6`, `Network IPStack` | Can change or drop the address Sentinel reaches |
| `Network VLAN`, `Network IEEE8021X` | Can take the codec off its network |
| `Network DNS` | Breaks name resolution for SIP and feedback |
| `UserManagement`, `Security` | Can lock Sentinel's account out |
| `Provisioning Mode`, `Provisioning ExternalManager` | Hands the codec to a provisioning manager |

Only pass `allow_risky` when the operator asked for that specific change.

## Gated writes

The five write families are:

- `prepare_listenport` / `apply_listenport`
- `prepare_http_feedback` / `apply_http_feedback`
- `prepare_codec_config` / `apply_codec_config` (above)
- `prepare_reboot` / `apply_reboot`
- `prepare_participant_hangup` / `apply_participant_hangup`

`prepare_http_feedback` removes every feedback slot that posts to a retired
server (the config's `http_feedback.retired_servers`), whatever the slot's status, even if that leaves a room with none: Sentinel
polls and consumes no feedback. A failed slot on a live server is
re-registered only when it is the room's last live route.

Always wait for the prepare job, review its `result`, then pass that exact
object as `plan` to apply. Apply re-reads the live target and rejects a stale
plan. Codec applies also refuse busy/unreadable rooms, write a timestamped
before-state file under `backups/agent-writes/` before the first command, and
verify live state after writing. Participant hangup matches one exact live id,
rechecks its identity fields, disconnects only that id, and verifies it left.

`apply_listenport` defaults `verify_dial` to true and requires an explicit,
nonblank `conference` alias for that dial. Missing or blank aliases return
HTTP 400 before a job starts or any codec changes. There is no default verify
VMR; choose a current alias intended for the probe. With `verify_dial: false`,
`conference` may be omitted and no verification call is placed.

Reboot has two guardrails of its own: `prepare_reboot` requires an explicit
`rooms` list (there is no whole-fleet default for a power cycle), and
`apply_reboot` refuses to run during configured school hours unless
`override_school_hours` is true. It also refuses rooms that are in a call,
and only reports success once the codec answers `/Status` again with a reset
uptime — command acceptance is never treated as a completed reboot.

These named operations intentionally supersede the old no-codec-write policy.
There is no generic codec XML, `xCommand`, Pexip REST path, or Crestron
command proxy: `apply_codec_config` writes only `xConfiguration` values,
building the XML itself from a validated path.

## Authentication boundary

The configured bearer token (`web.api_token`) has full API read access, all scheduling authority
(including the dial-direction override), the tutoring import pair, the
closings watcher's fetch-now and truth record, and the
named agent operations above. Connect Now, session/leg controls other
than exact prepared participant hangup, class end/extend, alert acknowledgement,
device pause/resume, removing a tutoring week, and config reload remain
browser-session operations.

This is an interface boundary, not a security boundary: the bearer token grants
the API permissions above without a browser session, and the documented
deployment is plain HTTP, so traffic is not confidential unless TLS is
terminated in front of DL Sentinel.
