# Configuration reference — `sentinel_config.json`

For a new Windows installation, follow the [first-run steps](one_pager.md) and use the [one-room configuration](#a-minimal-working-config). The larger `sentinel_config.example.json` illustrates optional integrations and two fictional rooms.

## File location and reload

The file sits next to `dl_sentinel.py`
(override with `--config`) and is read at startup. It is **not** re-read on its
own — an edit is invisible to the running process until you either restart or,
preferably, reload it in place through an authenticated session. For a direct
client, log in, retain the cookie, copy the returned CSRF value, and use both:

```bash
curl -s -c sentinel.cookies -H "Content-Type: application/json" \
  -d '{"username":"<username>","password":"<password>"}' \
  http://localhost:8090/login
curl -X POST -b sentinel.cookies -H "X-CSRF-Token: <csrf_token-from-login>" \
  http://localhost:8090/api/reload
```

A file that will not load comes back 400 and changes nothing. See
`docs/runbook.md` §4 for what a reload does and does not preserve.

Reload serializes file reads with pause/resume and config-change writes. Its
`needs_restart` list includes `timezone` and `web.secret_key` when changed;
the live values stay unchanged until the operator restarts the service. Existing
materialized UTC class instants remain authoritative after restart. The new
zone affects local bookkeeping and new occurrence expansion, not a silent
retiming of existing bookings.

Device and Pexip credentials are stored in plaintext. Restrict access to the file and its backups. Web logins use password hashes generated with `tools/hash_password.py`.

> **External rooms are not configuration either.** The bridges a class can be
> scheduled onto — a professor's Zoom meeting, a partner's SIP room — live in
> the database, entered on `/schedule` under **External rooms** or through
> `POST /api/external-destinations`. They are schedule data, like a
> series or a VMR, not a setting: nothing here names one, and adding a key for
> them would be unread. #291 added no configuration keys at all. See
> `docs/how_to_use.md` §4.

> **The agent bearer token and web accounts are configured in `web`.** See
> [`web`](#web) below for `secret_key`, `api_token`, and `users`. Top-level
> `api_token` is still unrecognized; place all web credentials inside `web`.
> Config reload remains session + CSRF only.

---

## Top-level keys

| Key | Type | Default | What it does |
|---|---|---|---|
| `devices` | array | — | **Required.** One entry per endpoint. The service refuses to start with zero. See [Device entries](#device-entries). |
| `poll_interval_sec` | integer | `60` | Seconds between fleet poll cycles, ±10 % jitter. Must be an integer ≥ 5; anything else raises `ConfigError`. There is no upper bound. |
| `school_hours` | string | `"07:30-15:30"` | `HH:MM-HH:MM`, local wall clock. Gates device transition alerts: `Alerter.maybe_alert_transition` is silent outside this window. Does **not** gate class dialling, teardown, backups or the digests. An invalid value raises `ConfigError`. |
| `timezone` | string | `"America/New_York"` | IANA zone. Optional: absent is `America/New_York`, the zone this was built for; any other deployment sets it. Class times are authored as wall clock in this zone and stored as resolved UTC instants, so a bell time survives a DST change. Also fixes "today" for materialization, the schedule API and school hours. An unknown zone raises `ConfigError`. |
| `scheduling_enabled` | boolean | `true` | `false` stops the scheduler thread starting: no dialling, no teardown, no digests. Polling, backups, the rollup and `/healthz` continue. `/healthz` stops expecting a scheduler heartbeat. Must be a literal JSON boolean, not a quoted string or `0`/`1`. |
| `dial_direction` | string | `"pexip"`, or `"codec"` with no `pexip` block | Who places the room calls for a Sentinel VMR class. `"pexip"`: Pexip dials each room's `sip_uri` into the class VMR and the codec auto-answers, so a room with no `sip_uri` or with `auto_answer` off is reported as a readiness blocker and its leg fails without ever falling back to a codec `Dial`. `"codec"`: the rollback mode — each codec dials the VMR alias itself, as before #338. Direct external classes (a Zoom CRC, say) always codec-dial regardless, because Pexip cannot pull a room into a conference it does not host. The direction is frozen onto the session at the bell, so changing this mid-class affects the next class, not the one on air. Any other value raises `ConfigError`. With no `pexip` block the direction is always `"codec"`: the default follows, and an explicit `"pexip"` is replaced with a load warning. A runtime override set through `POST /api/settings/dial-direction` (or the MCP `set_dial_direction` tool) wins over this value until cleared, survives restarts and reloads, and shows on the dashboard and in `/healthz`; see the runbook §10. |
| `schedule_view` | object | see below | The calendar grid's default window. |
| `display_names` | object | `{}` | Optional full-name → short-name map for the schedule page's column heads and chips. See [display_names](#display_names). |
| `pexip` | object | `null` | Management Node access. Optional — orchestration works codec-only without it. See [pexip](#pexip). |
| `tutoring` | object | defaults below | The tutoring monitor: its thresholds. Optional; absent is the defaults. See [tutoring](#tutoring). |
| `zoom` | object | no credentials | The Zoom Server-to-Server OAuth app's credentials. Optional; absent means no Zoom call is made. See [zoom](#zoom). |
| `far_end` | object | defaults below | The Zoom far-end check: whether a Zoom-bound room that reads connected is actually in the meeting. Optional; absent is the defaults. See [far_end](#far_end). |
| `closings` | object | off, defaults below | The school-closings watcher, shadow only. Optional; absent keeps it off. A bad value never stops the service. See [closings](#closings). |
| `http_feedback` | object | no retired servers | The HttpFeedback repair's fleet facts: feedback servers that no longer exist. Optional; absent retires nothing. See [http_feedback](#http_feedback). |
| `fleet_policy` | object | neutral | Diagnostics to suppress, codec settings that move by themselves, the ListenPort note, and `school` values that are not districts. Optional; absent is noisier, never destructive. See [fleet_policy](#fleet_policy). |
| `zoom_status` | object | off | Zoom's public status feed: an info alert while the room connector is not operational. Optional; absent is off and fetches nothing. A bad value never stops the service. See [zoom_status](#zoom_status). |
| `connection_types` | list | `[]` | Partner connection types for the schedule page's filter and `connection_type`. Optional; absent leaves Local, Zoom and other. See [connection_types](#connection_types). |
| `web` | object | empty | Flask session `secret_key`, agent bearer `api_token`, and browser `users`. Optional to `load_config()` (for CLI tools), **required** to start the web server. See [web](#web). |

### `web`

`sentinel_config.example.json` ships a sample `web` block with user `operator`
and an unusable placeholder hash. Replace all placeholder values. Generate password hashes with
`python tools/hash_password.py` (prompts interactively so passwords stay out of
shell history) and a random session secret with `python -c "import secrets; print(secrets.token_hex(32))"`.

| Key | Type | Notes |
|---|---|---|
| `secret_key` | string | Required by the web server. Flask session signing key so browser sessions survive restarts; rotating it signs browsers out. Masked in `--check-config`. |
| `api_token` | string | Legacy operator bearer credential (`DL_SENTINEL_TOKEN`), at least 32 characters. May be empty only when `api_tokens` has an enabled named credential. Masked in `--check-config`. |
| `api_tokens` | array | Optional named credentials: `{name, token, scopes, enabled}`. `enabled` defaults to true, `scopes` to `[]` (no data access). Names and token values must be unique; tokens must be at least 32 characters and different from the deploy signing key. See [API scopes](api.md#scoped-ordinary-api-credentials). |
| `diagnostic_targets` | array | Additional approved numeric IPs or CIDRs for Crestron diagnostic probes. Default `[]`; configured device IPs are already approved, including public addresses. No hostnames or blanket private-network exemption. |
| `users` | array | Required non-empty list of `{username, password_hash, role}` objects. Each `username` must be unique and non-empty; `password_hash` must be non-empty (`werkzeug.security` digest, masked in `--check-config`); `role` must be `"admin"` or `"tutoring"`. |
| `users[].enabled` | boolean | Default `true`. `false` refuses login and revokes existing sessions on the next request. |
| `users[].permissions` | array | Default `[]`. Tutoring capabilities: `tutoring.view`, `tutoring.create`, `tutoring.edit`, `tutoring.delete`, `tutoring.export`, `tutoring.settings`. Admin retains all capabilities. See [API authentication](api.md#authentication) for endpoint requirements. Nothing is granted implicitly to a tutoring account. |
| `session_max_age_sec` | integer | Absolute session lifetime, default 43,200 seconds (12 hours), range 60–2,678,400. |
| `session_idle_sec` | integer | Time without an authenticated request, default 7,200 seconds (2 hours), same range. Background page polling counts as activity. |
| `deploy_token` | string | Optional. Signing key for agent-driven upgrades (`/api/admin/upgrade/*`, runbook §23). At least 32 characters. Absent or empty: the upgrade routes do not exist (404). Never sent over the wire: requests carry an HMAC of it. Separate from `api_token`, so a leaked read token cannot upgrade. Masked in `--check-config`. |
| `deploy_from` | array | Optional list of IP addresses; when set, upgrade requests from any other address are refused (403). |

If `web`, `secret_key`, `users`, or every enabled ordinary API credential is missing,
`load_config()` and `--check-config` still succeed so offline tools can read the
file, while starting the web server fails cleanly naming what is missing.

2.16.0 refuses web startup and reload with any ordinary API token shorter than
32 characters. Validation happens before the database is opened or workers
start. Offline `load_config()` and `--check-config` remain available to inspect
and repair an old config; their short-token warning does not mean web startup
will succeed. Length is not an entropy guarantee: use generated random values.
Generate a unique session key and a separate bearer token. Never reuse a
sample value or distribute configured files with the application.

For an overlap during a planned rotation, add a separately named credential
with the required explicit scopes, verify clients against it, then remove or
disable the previous credential. Auth reads the current config on every request;
removal, disablement and scope changes take effect immediately after reload.
Keep ordinary credentials separate from `deploy_token`.

Account administration uses the existing protected config workflow (runbook
§23), or an attended local file edit and authenticated reload. Generate the
password hash with `tools/hash_password.py`; add the username, hash, role,
enabled flag and only the permissions the operator approved. Do not give an office user
the deployment signing key. Keep an enabled admin account and a local config
backup for recovery. Changing/deleting/disabling an account revokes its
sessions on their next request. The 2.16.0 upgrade signs old cookies out once;
existing administrators then sign in with their unchanged configured account.
No real account or tutoring permission is created by this release.

### `upgrade`

Agent-driven upgrades (#551, runbook §23). Optional; absent is the defaults.
The upgrade window opens once the day's last class has ended (one-offs
included, cancelled and paused classes not) and runs to
`window_morning_cutoff` the next morning; a day with no classes is open all
day. Tutoring is not a constraint.

| Key | Type | Default | Notes |
|---|---|---|---|
| `window_morning_cutoff` | `"HH:MM"` | `"07:00"` | End of the overnight window. |
| `no_class_within_min` | integer | `30` | Closed while any class starts within this many minutes (0 to 240). |
| `health_timeout_sec` | integer | `180` | How long the new build has to come up healthy before the updater restores the backup (30 to 900). |
| `keep_versions` | integer | `2` | Upgrade backups of this many previous versions are kept; older ones are pruned after each successful upgrade (1 to 10). Nightly DB backups are not affected. |

A bad value is fatal at load. A reload applies it to the next request.

### `schedule_view`

| Key | Type | Default | Notes |
|---|---|---|---|
| `day_start` | `"HH:MM"` | `"07:00"` | Top of the calendar grid. |
| `day_end` | `"HH:MM"` | `"17:00"` | Bottom of the grid. Must be later than `day_start`. |

These are a **default, not a cage**: the grid expands in whole hours to contain
any class outside the window, so a 06:30 period is never invisible. Unlike most
keys, these two *are* validated — a malformed value or `day_end <= day_start`
raises `ConfigError` at startup.

### `display_names`

Optional. Substring map from full site names to what the schedule calendar
shows in its ~190px column heads and participant chips, e.g.:

```json
"display_names": {
  "Hilltop-Lakeshore": "H-L",
  "Centerville Valley": "Centerville V."
}
```

The full device name always stays on hover and in the drawer, so nothing is
hidden by an abbreviation. Names without an entry get only the UI's generic
truncation (`DL Room` / `Cart` shortening) — an absent map just means longer
column heads. Served to the browser on `GET /api/schedule/occurrences`.

If present the block must be a JSON object; entries whose value is not a
string are ignored with a warning (surfaced by `--check-config`).

### `pexip`

Optional. Without it: no participant verification (legs read *"unverified by
Pexip"*), no dial-out fallback, no "Pull in" on the class board, no conference
teardown. Quality figures then come from each codec's own counters;
a range where nothing was measured reads as *no data* in the `media_quality`
report, never as zero problems.

A class scheduled directly on an external bridge loses those same four
*whether or not* this block is present, because the Management Node is not in
that call at all. Configuring `pexip` does not change what a direct
class can do; scheduling that class as *bridged* does.

| Key | Type | Default | Notes |
|---|---|---|---|
| `address` | string | — | **Required if the block is present.** Management Node base URL, e.g. `https://pexman.example.org`. A trailing `/` is stripped. Omitting it raises `ConfigError`. |
| `username` | string | `""` | Service account. Needs read/write on conference config, command and status. |
| `password` | string | `""` | |
| `verify_tls` | boolean | `true` | `false` disables certificate verification — needed when `address` is a bare IP. Must be a literal JSON boolean. |
| `system_location` | string | `""` | The source location every dial-out is placed from. **Not optional in practice, and not an either/or with routing rules** — the Management Node refuses a dial naming neither a node nor a location (`HTTP 400 "A node or system location must be specified."`) in *both* routing modes. Must name a location that exists on the node; `tools/pexip_routing_report.py` lists them. Empty raises `ConfigError` when any device has both `sip_uri` and `auto_answer` (those rooms are dial-out eligible, so the config promises a recovery path that cannot work); otherwise it is only a warning, so a monitoring-only install still starts. |
| `default_host_view` | string | `""` | Layout a **newly provisioned** VMR is created with, e.g. `four_mains_zero_pips` (quad split). Empty means the field is not sent and Pexip's own default (`one_main_seven_pips`, 1+7) applies. Only the default for a class that has not picked its own layout in the series editor. A value that is not a known layout name raises `ConfigError` at load, rather than failing per-VMR inside a scheduler run. |
| `default_guest_view` | string | `""` | Same, for guests. Leave unset: Pexip reads an absent `guest_view` as "use the host view", which is what a class wants. |
| `sip_domain` | string | derived | SIP domain the fleet registers under. Provisioned VMRs get both the bare alias and `alias@<sip_domain>` — a registered codec dialing a bare alias sends its INVITE domain-qualified, and Pexip matches the received alias exactly, so a bare-only VMR is undialable from the fleet. When unset, derived as the most common domain among the devices' `sip_uri` values. |

`default_host_view`, `default_guest_view` and a class's layout apply **when the
VMR is created and never after**. Changing them does not reshape a VMR that
already exists on the Management Node, and nothing is backfilled. The one
layout Sentinel keeps enforcing is one set on the VMR itself: it reaches Pexip
on the next reconciliation pass and is restored if someone changes it there. A
VMR with no layout of its own is left alone, so a layout set by hand in the
Pexip console stays. Clearing a VMR's layout does not change Pexip either.

### `tutoring`

The tutoring monitor: the **Tutoring** tab's CSV-imported schedule of
Zoom tutoring sessions, watched through the Zoom API. It is independent of
everything else in this file — no device, VMR, Pexip or scheduling setting
affects it, and it affects none of them. The whole block is optional; leaving
it out is the defaults below. Its Zoom credentials are the top-level
[`zoom`](#zoom) block; with none, the monitor makes no Zoom call
(`docs/runbook.md` §19).

```json
"tutoring": {
  "enabled": true,
  "lead_minutes": 10,
  "poll_interval_sec": 90,
  "late_start_grace_min": 5,
  "report_delay_min": 15,
  "report_retry_min": 10,
  "report_cutoff_min": 180,
  "early_end_grace_min": 5,
  "min_together_pct": 75
}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | boolean | `true` | Run the monitor thread. With no credentials it still runs but makes no Zoom call; it only moves sessions from `scheduled` to `unknown` as their windows open. `false` stops the thread: states stop changing. Literal JSON boolean. |
| `lead_minutes` | integer ≥ 0 | `10` | Live polling starts this many minutes before a session's scheduled start. |
| `poll_interval_sec` | integer ≥ 30 | `90` | Seconds between monitor ticks, and so between live polls of one meeting. Each live poll is two Dashboard calls per meeting (shared by every session on that meeting), and Zoom rates the Dashboard endpoints "Heavy", account-wide — keep it gentle. The floor of 30 is enforced at load. |
| `late_start_grace_min` | integer ≥ 0 | `5` | A meeting that starts more than this many minutes after the scheduled start is a **late start**; with no meeting by then the session reads `not_started` (provisional until the report). |
| `report_delay_min` | integer ≥ 0 | `15` | Zoom's Report API lags the end of a meeting, often by 30 minutes or more. The first report read waits this long after the scheduled end. |
| `report_retry_min` | integer ≥ 1 | `10` | Then the report is re-read this often while it is missing or incomplete. |
| `report_cutoff_min` | integer | `180` | And given up on this long after the scheduled end: the session is finalised with whatever is known (the report, else the live polls, else `not_started`). Must be greater than `report_delay_min`. |
| `early_end_grace_min` | integer ≥ 0 | `5` | Variances: a meeting that ends more than this many minutes before the scheduled end is flagged **Ended early** — the late-start grace's mirror image. |
| `min_together_pct` | integer 0–100 | `75` | Variances: a finished session whose time with at least two people in the meeting at once is under this percentage of the scheduled length is flagged **Limited time together**. `0` turns the flag off; `100` asks for the whole session. |
A non-integer, a value below its minimum, a `min_together_pct` above 100, or
a cutoff not later than the delay raises `ConfigError` at load. A reload
applies the whole block in place: new thresholds take effect at the
monitor's next tick, and `enabled` starts or stops the thread.
The variance thresholds are applied when a session is read, so a change
re-judges every session, past ones included, on the next page refresh. What
the states and variances mean is in `docs/runbook.md` §19.

### `zoom`

The Zoom Server-to-Server OAuth app's credentials. Two features use them:
the tutoring monitor, which only reads, and Zoom meeting scheduling (#372,
the `zoom_create_meeting` / `zoom_get_meeting` MCP tools), which needs the
meeting scopes added to the same app (`docs/runbook.md` §20). The whole block
is optional; leaving it out means no Zoom call is ever made, and the meeting
endpoints answer 503 "Zoom API not configured".

```json
"zoom": {
  "account_id": "",
  "client_id": "",
  "client_secret": ""
}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `account_id` | string | `""` | The S2S app's Account ID. |
| `client_id` | string | `""` | The S2S app's Client ID. |
| `client_secret` | string | `""` | The S2S app's Client Secret. Plaintext like every other credential here; shown as `***` by `--check-config` and the effective config. |

All three values must be set for Zoom to count as configured. All empty is
silent; some but not all set warns at load (`zoom is incomplete`) and behaves
exactly like none. Whether they *work* only Zoom can say: a refused token
shows on the Tutoring tab's banner and in the event log. A reload applies
new credentials at the monitor's next tick.

These used to sit inside `tutoring` as `tutoring.zoom`. That location still
loads, with a warning (`tutoring.zoom is deprecated`), when there is no
top-level `zoom` block; with both, the top-level block wins and
`tutoring.zoom` is ignored with a warning. Move it: cut the `"zoom": {...}`
object out of `tutoring` and paste it at the top level, keys unchanged.

### `far_end`

The Zoom far-end check. For a class whose rooms dial a Zoom CRC
address, "connected" means only that the call to `…@zoomcrc.com` is up. This
check asks Zoom's Dashboard API whether each such room is actually in the
meeting, and shows the answer on the class board and the dashboard's alert
cards. It uses the `zoom` block's credentials and the scopes the tutoring
monitor already has; without credentials it makes no call. See the runbook
§21 for what each state means.

```json
"far_end": {
  "enabled": true,
  "poll_interval_sec": 120,
  "first_check_sec": 120,
  "alert_after_min": 5
}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | boolean | `true` | `false` stops the thread: no badge, no alert, no Zoom call. |
| `poll_interval_sec` | integer | `120` | Seconds between checks of one room. Must be ≥ 30 (the Dashboard API's account-wide "Heavy" rate limit). All rooms in one meeting share one set of reads. |
| `first_check_sec` | integer | `120` | Wait this long after a room connects before the first check. Zoom's Dashboard lags by up to about a minute. |
| `alert_after_min` | integer | `5` | A far-end warning (waiting room, meeting not started, room not in the meeting) shows on the board at once and raises an in-app alert once it has lasted this many minutes. `0` means the board only, never an alert. |

A bad number (wrong type, below the minimum) is fatal at load. A reload
applies at the next tick; changing `enabled` starts or stops the thread.

### `closings`

The watcher is off by default. Copy sentinel/closings/profile.example.json
to a private directory. Replace the sources, district aliases, expected
directory entries and multi-district listings. Set DL_SENTINEL_CLOSINGS_PROFILE
to its absolute path in the service environment and restart. The bundled
URLs are fictitious. The optional names object below overrides the profile.
Use shadow mode only with authorized HTTPS feeds. It reports proposed changes
and never changes the schedule.

```json
"closings": {
  "mode": "shadow",
  "poll_interval_sec": 300,
  "morning_interval_sec": 120,
  "parentsquare_interval_sec": 900,
  "request_timeout_sec": 10,
  "decision_deadline": "07:45",
  "delay_base_time": "08:00",
  "names": {},
  "harmless_qualifiers": []
}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `mode` | string | `"off"` | `"off"` or `"shadow"`. Any other value, `"auto"` included, warns and runs as `"off"`. Absent block: `"off"`. |
| `poll_interval_sec` | integer | `300` | Valley News, Metro TV and NWS cadence. Floor 120. |
| `morning_interval_sec` | integer | `120` | Valley News and Metro TV cadence from 05:00 to 08:15 on school days. Floor 60. |
| `parentsquare_interval_sec` | integer | `900` | Each district site's cadence. Floor 600. |
| `request_timeout_sec` | integer | `10` | Per request. Floor 1. |
| `decision_deadline` | `"HH:MM"` | `"07:45"` | Only labels a verdict as before or after the deadline. |
| `delay_base_time` | `"HH:MM"` | `"08:00"` | An N-hour delay is read as "closed until base + N hours": the `until` the alert tells you to enter, and the classes it lists. One time for every district (the operator, 2026-11-12). |
| `names` | object | `{}` | `{district: [exact source names]}`; replaces the built-in names (`sentinel/closings/names.py`) for the districts it lists. Exact, case-sensitive match. |
| `harmless_qualifiers` | list | `[]` | Status qualifiers that do not make a notice partial, e.g. `"No AM BOCES"`. Empty: any qualifier sends the notice to review. |

Unlike every other block, nothing here is fatal: a bad value warns (in the
log and `--check-config`) and falls back to its default, and a bad `mode`
runs as `"off"`, so a typo cannot stop dialling. A reload applies at the
next pass; changing `mode` starts or stops the thread. A config built in
code (the tests) defaults to `"off"`.

### `http_feedback`

```json
"http_feedback": {
  "retired_servers": [
    {"hosts": ["tms.example.org", "192.0.2.228"],
     "reason": "points at Cisco TMS, retired 2026-12-03"}
  ]
}
```

| Key | Type | Default | What it does |
|---|---|---|---|
| `retired_servers` | list | `[]` | Feedback servers that no longer exist. A codec slot whose `ServerUrl` host is one of an entry's `hosts` (host name or IP, any case) is deregistered by `prepare_http_feedback`/`apply_http_feedback` whatever its status, with `reason` in the plan, and the nightly feedback check treats it as repairable. List every name and address a server was reached by. |

Absent, the repair deregisters nothing for being retired; it still removes a
duplicate of a failed slot and re-registers a stuck last route. A bad block
or entry warns and is ignored, never fatal. A reload applies at the next
prepare or check.

### `fleet_policy`

```json
"fleet_policy": {
  "suppressed_diagnostics": ["SIPListenPortAndOutboundMode"],
  "volatile_settings": ["^Audio(?: \\d+)? Input(?: \\d+)? HDMI \\d+ Mode(?: \\d+)?$"],
  "listenport_warning": "WARNING: SIP ListenPort: On disables Pexip dial-out for this fleet.",
  "closure_excluded_schools": ["Network Core"]
}
```

| Key | Type | Default | What it does |
|---|---|---|---|
| `suppressed_diagnostics` | list | `[]` | Codec diagnostic `Type`s that are not actionable: they neither warn a room nor fill its diagnostics text. A Pexip-dialled fleet suppresses `SIPListenPortAndOutboundMode`, which advises ListenPort On. |
| `volatile_settings` | list | `[]` | Regular expressions (Python, matched from the start) for codec settings that move by themselves. Drift, config history and its hash ignore them. Changing the list changes which reads count as a new config version. |
| `listenport_warning` | string | `""` | Added to a drift alert or config diff in which `SIP ListenPort` changed. Empty adds nothing. |
| `closure_excluded_schools` | list | `[]` | Device `school` values that are not districts: they are left out of the District list and a closure cannot name them. |

Absent, nothing is suppressed, nothing is volatile, no note is added and
every `school` is a district: noisier, never destructive. A bad pattern or
entry warns and is dropped. A reload applies at once.

### `zoom_status`

Zoom's public status feed. A present block turns the watcher on; it
fetches Zoom's Statuspage summary every `poll_interval_sec` through the
shared HTTP helper and raises one info alert while the room connector is not
operational, resolved when it recovers (runbook §24). It needs no
credentials, has no heartbeat and is not part of `/healthz`.

```json
"zoom_status": {}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | boolean | `true` when the block is present | `false` stops the thread: no fetch, no alert. Absent block: off. |
| `url` | string | `https://www.zoomstatus.com/api/v2/summary.json` | Must be `https://`. `status.zoom.us` redirects here across origins, which the HTTP helper refuses, so name this host directly. |
| `component_id` | string | `3ml2fn8g0psv` | Zoom's id for the Conference Room Connector. Matched first. |
| `component_name` | string | `Zoom Conference Room Connector` | Used when the id is not found, and only if exactly one component has this name. |
| `poll_interval_sec` | integer | `300` | Seconds between fetches. At least 60. |
| `request_timeout_sec` | integer | `15` | At least 1. |

Nothing here is fatal: a bad value warns and keeps its default, a block that
is not an object is ignored (off), and a non-boolean `enabled` is off. A
reload applies at the next pass; changing `enabled` starts or stops the
thread. A fetch that fails, or a page Sentinel cannot read, is *unknown*:
it never raises or resolves the alert.

### `connection_types`

```json
"connection_types": [
  {"key": "partner", "label": "Partner", "domains": ["vc.partner.example"],
   "title": "Classes with a partner's VMR, where the partner schedules and dials."},
  {"key": "college", "label": "College", "name_pattern": "\\bcollege\\b",
   "title": "Classes with a Zoom link provided by the college."}
]
```

Each entry is a filter box on the schedule page, after **Show Local** and
**Show Zoom**, in list order, and a `connection_type` value in the schedule
API.

| Key | Type | What it does |
|---|---|---|
| `key` | string | The `connection_type` value and the box's id: lower case, not `local`, `zoom`, `other` or `all`, unique. |
| `label` | string | The box reads **Show** *label*. |
| `title` | string | The box's hover text. Optional. |
| `name_pattern` | string | A regular expression searched, ignoring case, in an external room's or external site's name. |
| `domains` | list | Destination domains; a subdomain matches too. |

An entry needs `name_pattern` or `domains`. A far end is the first entry
whose name pattern matches, then the first whose domain matches, then Zoom
(`zoomcrc.com`), then `other`. A class with several far ends takes the first
type found among: entries with a `name_pattern` in list order, then the
others in list order, then Zoom. Absent, every class is Local, Zoom or other.
A bad entry warns and is dropped, never fatal. A reload applies on the next
page load or API call. `external_destinations.kind` is unaffected: it is
always `external`.

### `alerting`

**There is nothing to configure — alerting is in-app only, by policy.** The
project keeps integrations to outside systems to a minimum, so there is no
SMTP, no Teams webhook, and no transport code to enable. This is a
deliberate, settled decision (in-app alerting spec §2), not a gap for a
future operator to fill: do not wire an email or webhook sender back in.

Every alert — a class that failed to start, a room lost from a class, a
failed backup, a clock jump — lands in two places:

- **The alerts table** (durable, in `sentinel_history.db`, pruned at 30
  days), shown as the **alerts panel** at the top of the dashboard — one
  card per room, worst first (runbook §8) — and served by `GET /api/alerts`. Alerts are acknowledged from
  the panel; device-scoped alerts also resolve themselves when the device
  recovers.
- **The event log** — the 500-entry in-memory ring at the bottom of the
  dashboard, as an `ALERT:` line.

The weekly and monthly digests are not alerts: they are generated to the
`reports/` folder as printable HTML (see [runbook §8](runbook.md#8-alerts)).

`/healthz` reports `alerting: {"mode": "in-app", "active": {…counts}}`;
open alerts are reported but never turn the endpoint 503.

There is no `alerting` key. A leftover block from an older deployment
warns as an unrecognised top-level key and does nothing; delete it.

---

## Device entries

```json
{
  "name": "Applegate DL Room",
  "school": "Applegate",
  "ip": "192.0.2.70",
  "port": 443,
  "protocol": "auto",
  "username": "admin",
  "password": "…",
  "sip_uri": "18100@example.org",
  "type": "codec",
  "monitor": true,
  "auto_answer": true
}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `name` | string | — | **Required.** The primary key everywhere: `devices_seen`, `call_legs.device_name`, every report, the schedule's `participants`, the CSV import. **Must be unique** — duplicates are rejected. Renaming a room orphans its history. |
| `ip` | string | — | **Required.** |
| `school` | string | `"Unassigned"` | Grouping on the dashboard and the morning sweep. Frozen onto each call leg at dial time, so a room that changes buildings keeps its old classes under its old school. Also the **district** a no-school day can close: every distinct `school` except those in `fleet_policy.closure_excluded_schools` appears in the schedule page's District list (and in `GET /api/schedule/exceptions` → `districts`), and closing one leaves every room with that `school` out of that day's classes; a class left with fewer than two sites is cancelled (runbook §18). This is read from the current config, not frozen: spell it the same on every room in a district, and note that a room with no `school` is `Unassigned`, which then lists as a district too. Renaming a `school` leaves a closure already recorded under the old name matching no rooms. |
| `port` | integer | `443` | Used for both the TCP reachability check and the HTTP request. |
| `protocol` | `"auto"` \| `"https"` \| `"http"` | `"auto"` | `auto` tries HTTPS then HTTP and caches the winner per IP for the process lifetime. TLS certificates are never verified for codecs — TC7 units ship expired self-signed certs. |
| `username` / `password` | string | `""` | HTTP Basic. A 401/403 shows as `WARN auth failed`. |
| `sip_uri` | string | `""` | **Required for Pexip dial-out.** Also used to match this room to a Pexip participant during verification and quality sampling. Sentinel preserves this configured value alongside the live SIP URI read from the codec (`sip_address`), surfacing any configuration drift directly on the dashboard. |
| `type` | `"codec"` \| `"generic"` | `"codec"` | `generic` devices get a TCP reachability check only — no status fetch, no call detection, and they cannot be scheduled. Any other value raises `ConfigError` at startup. |
| `monitor` | boolean | `true` | `false` shows the room as `PAUSED` and skips normal polling. A daily TCP check can automatically resume monitoring when the room responds. No uptime is recorded while a room is paused, so it reads "n/a" on the dashboard and gets no row in the `endpoint_uptime` report. Must be a literal JSON boolean. |
| `auto_answer` | boolean | `false` | Gates the Pexip dial-out fallback and the class board's "Pull in". Dialling a room that will not auto-answer just rings a dark classroom, so the fallback is skipped for rooms without it. Appears in no UI — set it deliberately as a literal JSON boolean. |
| `mute_on_connect` | boolean | `false` | Mutes the room's microphones (`xCommand Audio Microphones Mute`) as soon as a call the codec placed itself connects: the bell dial and a mid-class re-dial. The codec's own `Conference AutoAnswer Mute` only covers calls it answers, and a direct external class (a partner college's Zoom, say) is always codec-placed, so that setting never fires for one. Calls Pexip places are answered by the codec and left to its AutoAnswer Mute. The room unmutes from its touch panel as usual. Each mute is recorded in the room's event log as `muted_on_connect`, or `mute_failed` with the reason; a failed mute never fails the leg. Must be a literal JSON boolean. |

Zeros already written to `daily_room_stats` for rooms that were paused before
this behaviour changed are **not** backfilled — those historical days keep
reading 0 %. Only days rolled up from here on read "n/a".

Extra keys are ignored. `model`, `asset_id`, `auto_answer_source`,
`dialout_probe` and `dialout_probe_at` are ignored **silently** — the live
config carries them as documentation for whoever edits the file, nothing reads
them, and they are listed in `ANNOTATION_DEVICE_KEYS` so they do not warn. Any
other extra key warns, because the likeliest reason for one is a misspelling
(`monitior`) that would otherwise do nothing at all, quietly.

`dialout_probe` / `dialout_probe_at` record the last time Pexip was asked to
dial that room and what happened (`connected`, `no_participant`, …); no tool
updates them any more. They are a **snapshot for humans**: the class board's readiness reads the `dialout_probes`
table instead, because only that carries an expiry, and a room verified last
month is not evidence about today.

There is no `maintenance` key. `DeviceConfig` carried one that nothing could
set; it was deleted in #64. Use `"monitor": false` to take a room out of
monitoring.

---

## Validation: strict config rules and `--check-config`

The offline parser checks the JSON and loads defaults. Web startup separately rejects placeholder values and requires valid web settings. Portable Windows users can run [both offline checks](one_pager.md#5-check-before-starting). With an activated Python environment, run the following from the installation directory.

```bash
python dl_sentinel.py --check-config
```

**Validation Rules & Failures (raises `ConfigError` and halts startup):**

`poll_interval_sec` and device `port` retain legacy integer coercion, so a
numeric string such as `"60"` is accepted. Blank or non-numeric values fail.
Booleans are intentionally stricter and accept only JSON `true` / `false`.

- File missing, invalid JSON syntax, or a top level that is not a JSON object.
- No `devices` array at all, or zero devices defined.
- Any device missing a required `name` or `ip`, or a device entry that is not an object.
- Duplicate device `name`s detected.
- Device `type` is not `"codec"` or `"generic"`.
- Device `protocol` is not `"auto"`, `"https"` or `"http"`.
- `port` out of valid range (1–65535) or non-numeric.
- `poll_interval_sec` < 5 or non-numeric.
- `school_hours` unparseable format (must be `HH:MM-HH:MM`, start earlier than end).
- `timezone` unrecognized IANA zone name — or no timezone database at all (install `tzdata`; required on Windows).
- `pexip` block present without `address`, or `address` that is not a string.
- `pexip.system_location` empty **while any device has both `sip_uri` and `auto_answer`** — see the [`pexip`](#pexip) table. Empty with no eligible room is a warning, not an error.
- `pexip.default_host_view` / `default_guest_view` naming a layout Pexip does not have, or not a string.
- `schedule_view.day_start` / `day_end` malformed, or `day_end <= day_start`.
- `dial_direction` anything other than `"pexip"` or `"codec"`.
- `scheduling_enabled`, `pexip.verify_tls`, or a device's `monitor` /
  `auto_answer` / `mute_on_connect` passed as anything except a literal JSON `true` or `false`.
  Quoted strings such as `"false"`, and numeric `0` / `1`, are rejected.
- Any of the `pexip`, `schedule_view` or `display_names` values present but not a JSON object.
- `tutoring` present but not an object; a `tutoring` number that is not a whole JSON number or is below its minimum (`poll_interval_sec` ≥ 30); `min_together_pct` above 100; `report_cutoff_min` not later than `report_delay_min`; `tutoring.enabled` not a literal boolean. See [`tutoring`](#tutoring).
- `zoom` (or the old `tutoring.zoom`) present but not an object, or one of its values not a string. See [`zoom`](#zoom).
- `web` present but not an object, `web.secret_key` / `web.api_token` not a string, `web.users` not a list of objects with unique non-empty `username`, non-empty `password_hash`, and `role` in `{"admin", "tutoring"}`. (An absent `web` block is allowed by `load_config()`, but the web server refuses to start without `secret_key`, `api_token`, and at least one user.)

**Warnings:**
- Unrecognized or misspelled top-level or device-level keys emit warning messages to stderr during startup or `--check-config`, but do not block startup. The documented annotation keys (`model`, `asset_id`, `auto_answer_source`, `dialout_probe`, `dialout_probe_at`) are exempt — see above. The same goes for unknown keys inside `tutoring`, `zoom`, `far_end`, `closings`, and `web`.
- `zoom` with some but not all of its three values set.
- `tutoring.zoom` used at all: deprecated, or ignored when a top-level `zoom` block exists.

---

## A minimal working config

This example is for one codec without Pexip or Zoom. It starts with monitoring paused and scheduling off. The real service still checks paused devices daily and resumes reachable ones. Use the source sandbox if no equipment should be contacted.

```json
{
  "timezone": "America/New_York",
  "school_hours": "07:30-15:30",
  "poll_interval_sec": 60,
  "scheduling_enabled": false,
  "dial_direction": "codec",
  "web": {
    "secret_key": "CHANGEME-RANDOM-64-CHAR-HEX-STRING",
    "api_token": "CHANGEME-API-TOKEN-USE-A-RANDOM-VALUE",
    "users": [
      {
        "username": "operator",
        "password_hash": "CHANGEME-USE-tools/hash_password.py",
        "role": "admin"
      }
    ]
  },
  "devices": [
    {
      "name": "Applegate DL Room",
      "school": "Applegate",
      "ip": "192.0.2.70",
      "username": "admin",
      "password": "CHANGEME-DEVICE-PASSWORD",
      "protocol": "https",
      "monitor": false,
      "auto_answer": false
    }
  ]
}
```

Generate [new credentials](one_pager.md#3-generate-credentials) and replace every placeholder. The server refuses the example web values even if `--check-config` succeeds. Use the [offline checks](one_pager.md#5-check-before-starting) before launch.

---

## Constants that are not configurable

These live in `sentinel/constants.py` when several modules read them, and
otherwise beside the one module that does; either way they require a code
change. Listed because several read like settings and are asked about.

| Constant | Module | Value | Meaning |
|---|---|---|---|
| `DIAL_ATTEMPTS` | `constants.py` | 2 | Codec-side dial attempts per leg |
| `DIAL_RETRY_DELAY_SEC` | `orchestrator.py` | 10 | Gap between them |
| `VERIFY_TIMEOUT_SEC` | `orchestrator.py` | 60 | How long to wait for a codec to report Connected |
| `SCHEDULER_TICK_SEC` | `constants.py` | 10 | Scheduler pass interval |
| `MATERIALIZE_HORIZON_DAYS` | `materialize.py` | 14 | How far ahead series are expanded |
| `MATERIALIZE_HOUR` | `scheduler.py` | 2 | Local hour of the nightly re-expansion |
| `MIDCALL_CHECK_SEC` | `scheduler.py` | 60 | How often a running class is re-examined |
| `MIDCALL_REDIAL_ATTEMPTS` | `orchestrator.py` | 2 | Re-dials for a leg that dropped after connecting |
| `FAILED_LEG_RETRY_SEC` | `orchestrator.py` | 120 | Retry interval for a leg that never connected (uncapped until the period ends) |
| `END_OF_CLASS_NO_REDIAL_SEC` | `orchestrator.py` | 300 | The last stretch of a class, to its end including any Extend, in which the monitor re-dials nothing: a leg that drops is recorded as having left, and one still retrying is left for teardown. The board's Re-dial is not gated |
| `QUALITY_POLL_SEC` | `scheduler.py` | 30 | Packet-loss sampling interval (Pexip media stats, or the codec's own counters for a leg Pexip does not hold) |
| `PACKET_LOSS_WARN_PCT` | `orchestrator.py` | 5.0 | Sustained receive loss that flags a leg |
| `QUALITY_SUSTAINED_SAMPLES` | `orchestrator.py` | 2 | Consecutive breaches before flagging |
| `ALERT_RERAISE_MIN` | `alerter.py` | 60 | Minutes a device must stay DOWN/WARN after its alert was **acked** before one *Device still failing* alert re-raises (school hours only) |
| `POLL_HISTORY_RETENTION_DAYS` | `constants.py` | 30 | Raw `polls` retention; daily reporting rollups remain |
| `EVENTS_RETENTION_DAYS` | `maintenance.py` | 400 | `events` retention |
| `FETCH_RETENTION_DAYS` | `closings/store.py` | 90 | `closing_fetches` retention (each source's newest row is kept) |
| `BODY_RETENTION_DAYS` | `closings/store.py` | 30 | `closing_bodies` retention: raw pages no fetch in the window used (each source's newest is kept) |
| `BACKUP_HOUR` / `BACKUP_KEEP` | `maintenance.py` | 3 / 14 | Nightly backup time and copies kept |
| `WEEKLY_REPORT_WEEKDAY` / `_TIME` | `maintenance.py` | 4 / `16:00` | Friday afternoon digest |
| `MONTHLY_REPORT_DAY` / `_TIME` | `maintenance.py` | 1 / `06:00` | Monthly digest, covering the month just ended |
| `MAX_CONCURRENT_POLLS` | `poller.py` | 4 | Poller worker pool size |
