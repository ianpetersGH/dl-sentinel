# HTTP API reference
> **Private site data.** Keep real settings, schedules, logs, tutoring data and
> device snapshots in restricted storage. Any references below to keeping or
> committing these files mean a separate private site repository. The source
> tree and default packages contain examples only. Use --site-dir only for
> private Windows builds.


All routes served by the `sentinel/web/` package (one Flask blueprint per
area; login, logout and the request gate are in `sentinel/auth.py`). Base URL is
`http://<host>:8090` in the standard deployment (the shipped launcher
passes `--port 8090`; the bare application default remains 8080).

## Authentication

Every application page requires the signed browser session created by
`POST /login`. Obtain login credentials from the service administrator. The
cookie is `HttpOnly`, `SameSite=Strict`, lasts for the browser session, and is
signed with `web.secret_key` from `sentinel_config.json` so sessions survive a
DL Sentinel restart. Sessions expire after 12 hours, or after two hours without
an authenticated request (background page polling counts as activity). These
limits are configurable in `web.session_max_age_sec` and `web.session_idle_sec`.

**Roles.** User accounts and their roles live in `web.users` in
`sentinel_config.json`, verified against password hashes via
`sentinel/auth.py`. `admin` reaches everything. A `tutoring` account receives
only its explicitly configured `permissions`. `tutoring.view` admits the page,
session reads and week list; week removal also requires `tutoring.delete`.
The replacement import (including its preview) requires view, create, edit and
delete permissions together, since it can replace an entire week. Export and
settings permission names are reserved and grant no existing route. Unlisted
endpoints are denied. Navigation and visible controls use the same policy.
Without view permission the account lands on `/account`, which contains no
module data. Unauthorized APIs return **403** before the handler runs.

Every authenticated request compares the full configured account version.
Deleting or disabling the account, changing its password hash, role or
permissions signs its existing sessions out on their next request. Cookies
from before 2.16.0, missing-role cookies and expired sessions must sign in again;
configured admin accounts keep their access after signing in. No tutoring
permissions are granted by migration. The operator must agree the office workflow's
permission matrix before an account receives access.

Login allows at most ten attempts per immediate peer IP in five minutes, with
a bounded 1,024-peer table; forwarded-IP headers do not bypass the limit.
Denied attempts after that limit return **429** and `Retry-After: 300`.
Login, revocation and unsafe requests record actor, endpoint/action and outcome
as `access_audit` events. They store no passwords, tokens, submitted usernames,
request bodies or URL arguments. The actor is a known configured username,
`session` or `anonymous`; normal event retention applies.

The only public routes are `GET|POST /login`, `/static/*`, and `GET /healthz`.
An unauthenticated page request redirects to `/login?next=…`; an unauthenticated
API request returns **401** `{"description": "Login required."}`.

**Browser CSRF.** Login generates an unpredictable value in the signed session. Every
`POST`, `PUT`, `PATCH`, and `DELETE` must present it as `X-CSRF-Token` (the
logout form uses a hidden `csrf_token` field). The browser supplies it
automatically; missing or incorrect values return **403** and no handler runs.
This value is request-integrity state, not an operator-managed API credential.

For a direct JSON client, log in and retain both the cookie and returned value:

```bash
curl -s -c sentinel.cookies -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"<admin-password>"}' \
  http://localhost:8090/login
curl -b sentinel.cookies http://localhost:8090/api/status
curl -X POST -b sentinel.cookies -H "X-CSRF-Token: <csrf_token-from-login>" \
  http://localhost:8090/api/reload
```

### `POST /logout`

Browser session only; requires the session's CSRF value in `X-CSRF-Token` or
the logout form's hidden `csrf_token` field. Clears the session and returns
**302** to `/login`. A missing or invalid CSRF value returns **403** without
clearing the session. A bearer token does not authorize logout.

### Agent / bearer access

#### Scoped ordinary API credentials

`web.api_token` keeps its existing operator API access. `web.api_tokens` adds
individually named credentials with explicit `scopes` and optional `enabled`.
Named credentials default to no scopes. Tokens are checked against the current
config on every request, so rotation, disabling and scope changes do not need a
server restart. Every ordinary token must have at least 32 characters; deploy
signing uses a different credential and cannot substitute for bearer access.

| Scope | Capability |
|---|---|
| `fleet.read` | Fleet, board, room history, alerts, logs and reports. These are privileged diagnostics and can include full Zoom dial strings. |
| `schedule.read` | Schedule and destination reads/exports, including full diagnostic dial strings. |
| `schedule.write` | Existing typed schedule, destination and import writes. Read scope is separate. |
| `diagnostics.read` | Codec/config history, jobs/results, fixed read-only surveys, captures and approved-target probes. |
| `diagnostics.write` | Existing typed codec/participant prepare/apply operations and dial-direction setting. All review, stale-plan and risky-setting guards still apply. |
| `zoom.read`, `zoom.write` | Existing meeting reads or creation, respectively. |
| `closings.read`, `closings.write` | Existing shadow-watcher reads or manual fetch/truth records, respectively. |
| `tutoring.view/create/edit/delete/export/settings` | The same explicit tutoring endpoint policy as browser accounts above. No unrelated data. |
| `operator` | The existing ordinary bearer read/write boundary, matching legacy `api_token`. |

The endpoint catalog is explicit; an unknown endpoint receives no scoped grant.
Scopes never admit session-only controls or signed deployment operations.
`/api/nav` returns only counts for modules the credential can read. A valid
credential missing permission gets **403**; disabled/unknown credentials get
**401**. Names, not token values, identify ordinary API actors in audit events.

Crestron probes accept only configured device IPs or `web.diagnostic_targets`
(explicit numeric IP/CIDR entries), with at most 100 controller records per
request. Public-IP rooms are valid configured targets. Arbitrary private IPs,
unapproved loopback/link-local addresses and DNS names are refused before a
background job starts.

The JSON API also accepts the stateless header:

```text
Authorization: Bearer <api-token>
```

Obtain the bearer token from the service administrator. It is configured as
`web.api_token` in `sentinel_config.json`, checked in `sentinel/auth.py` with
constant-time comparison, and creates no cookie or session. CSRF does not
apply: browsers do not attach an `Authorization` header automatically.

```bash
curl -H "Authorization: Bearer <api-token>" \
  http://localhost:8090/api/status
curl -X POST -H "Authorization: Bearer <api-token>" \
  -H "Content-Type: application/json" \
  -d '{"date":"2027-01-15","reason":"snow day"}' \
  http://localhost:8090/api/schedule/exceptions
```

Bearer authority is explicit: a write is admitted only when its view is
marked `@bearer_allowed` (`sentinel/auth.py`), never by URL prefix. The legacy
credential and named credentials with `operator` scope retain the following
boundary; narrower credentials must also have the scope listed above.

- **Every API read**, with the same complete payload as a logged-in browser,
  including raw call destinations.
- **Every scheduling operation:** series create/edit/copy/pause/resume/retire; one
  occurrence's cancel/restore; no-school day preview/add/remove; the
  whole-schedule apply; CSV and Junction dry-run/commit; Junction site
  map/unmap; managed VMR create/edit/delete; external-destination
  list/parse/create/edit/delete; and the dial-direction override.
- **Named agent operations:** serialized fleet reads, job polling, and the
  stale-safe ListenPort, HttpFeedback, codec setting, codec reboot, and
  exact participant-hangup prepare/apply pairs.
- **The tutoring import pair**: `POST /api/tutoring/import/dry-run`
  and `/commit`, which the MCP `import_tutoring_schedule_*` tools call.
- **Session only:** Connect Now, session/leg disconnect, leg redial/dial-out,
  end/extend class, alert acknowledgement, device monitor pause/resume,
  removing a tutoring week, and config reload. A valid bearer on one of these returns **403**
  `{"description": "This route requires an operator session."}`.

Scheduling authority is intentionally powerful. A series created or restored
inside its current time window may dial rooms on the next scheduler tick, and
deleting a managed VMR may call Pexip inline. The API does not add a second
preview or confirmation layer.

The bearer token (`web.api_token`) is separate from browser credentials
(`web.users`). A token alone does not create an operator session or authorize
session-only controls; those require a web account login and the session's
CSRF value.

Forwarded fleet operations are named, typed routes backed by shared
`sentinel/` services, not generic XML, REST-path or TCP-command proxies.
The codec setting pair writes only `xConfiguration` values, built from a
validated path, never a caller's XML or an `xCommand`. They
run one background job at a time; start returns 202 with a job id and clients
poll status. The latest 20 completed results live in process memory, reset on
restart, and cannot be cancelled. Codec writes use prepare/apply, re-read the
target at apply time, reject stale plans, save a before-state backup, and
verify. This explicitly replaces the former no-codec-write policy.

### Agent job routes

All `POST` routes below accept bearer or session+CSRF. The two job reads accept
either authentication form like every API read.

| Method | Path | JSON body |
|---|---|---|
| `GET` | `/api/agent/jobs?summary=&limit=&operation=&status=` | Active job plus latest 20 completions, each with its full result. Any query parameter switches to the narrowed listing: `summary=1` drops result bodies (size and small `ok`/`summary`/`counts` hints instead), `limit` (1–1000, default 20), `operation`, `status` (`succeeded`/`failed`); adds `total_completed`, `matched`, `full`, `limit`. 400 for a bad value |
| `GET` | `/api/agent/jobs/<id>?summary=&room=` | One active/completed job, whole; 404 after expiry/restart. `summary=1` drops the result body (the listing's summary instead); `room=<name>` (repeatable) keeps only those rooms' rows in the result's lists and adds `result_filter` (`kept`, `dropped`, `not_found`). 400 for a bad `summary` |
| `POST` | `/api/agent/codec/config-snapshot` | Optional `rooms`, `workers` (1–32) |
| `POST` | `/api/agent/codec/auto-answer-survey` | Optional `rooms` |
| `POST` | `/api/agent/pexip/routing-report` | Optional `history_limit` (1–5000) |
| `POST` | `/api/agent/pexip/capture` | Optional bounded `duration_sec`, `interval_sec`, `settle_sec` |
| `POST` | `/api/agent/pexip/smoke-check` | Empty body (or `write: false`). Read-only Pexip smoke check (`diagnostics.read`); 400 for any other field |
| `POST` | `/api/agent/pexip/smoke-check/write` | Optional `dial_destination` (≤250 chars). Adds the temporary-VMR write test and, with a destination, a dial into it (`diagnostics.write`) |
| `POST` | `/api/agent/crestron/probe` | `controllers`: records with `asset_id`, `school`, `room`, `model`, `ip` |
| `POST` | `/api/agent/codec/listenport/prepare` | Optional exact `rooms` list |
| `POST` | `/api/agent/codec/listenport/apply` | `plan`; `verify_dial` defaults to true and requires an explicit nonblank `conference` alias (400 if missing/blank); `conference` may be omitted when `verify_dial` is false |
| `POST` | `/api/agent/codec/http-feedback/prepare` | Optional exact `rooms` list |
| `POST` | `/api/agent/codec/http-feedback/apply` | `plan` from completed prepare job |
| `POST` | `/api/agent/codec/reboot/prepare` | Required exact `rooms` list (no whole-fleet default) |
| `POST` | `/api/agent/codec/reboot/apply` | `plan`; optional `override_school_hours` (default false) |
| `POST` | `/api/agent/codec/config/prepare` | Required exact `rooms`; `settings` (`{path: value}` for every room) and/or `room_settings` (`{room: {path: value}}`); optional `allow_risky`. 400 before any job for a bad path or a risky path without `allow_risky` |
| `POST` | `/api/agent/codec/config/apply` | `plan`; optional `allow_risky` (needed again for a risky path), `skip_in_call` (default false) |
| `GET` | `/api/agent/codec/read?room=&location=&raw=` | Not a job: one inline getxml read of one room. `location` under `/Status` or `/Configuration` only (400 otherwise); 404 unknown room; 502 when the codec does not answer |
| `POST` | `/api/agent/pexip/participant-hangup/prepare` | Exact `participant_id` |
| `POST` | `/api/agent/pexip/participant-hangup/apply` | `plan` from completed prepare job |

A successful start returns **202** with `status: "running"`. A concurrent start
returns **409** naming the active job. Completion uses `status: "succeeded"`
and `result`, or `status: "failed"` and structured `error`. Apply failures such
as a stale plan appear as failed job results because the request was accepted
before the live re-read ran.

The configuration snapshot returns each codec's full flattened settings and
raw XML, and records them in the codec config history (see "Codec configs"),
returning that pass's summary as `history`. It does not write the repository
snapshot files, but each readable room's row carries `snapshot_file`
(`path`, `text`): the `codec_configs/` file `tools/snapshot_codec_configs.py`
would write, for refreshing a baseline the laptop cannot read. The AutoAnswer route
is survey-only; the local CLI's optional config-file annotation update remains
separate. See [`agent_mcp.md`](agent_mcp.md) for the corresponding typed MCP
tools and operational sequence.

**Errors.** Every API error carries `{"description": "<human sentence>"}`,
written to be shown to an operator verbatim. 400/401/403/404/409 carry only
that; a few add detail beside it (the import commits' `rows`, the schedule
apply's `plan` and `errors`, a stale apply's `diff`). A fault in the server
rather than the request is **500** `{"description": "Server error: <cause>"}`.

Authenticated session and occurrence responses include the raw call
destination. `destination_label` is the same string spelled out for a human,
passcode and host key included — the truncation it used to apply was reversed
in #291, because those are the parts an operator needs to see to work out why a
Zoom-hosted class will not connect.

The documented deployment is plain HTTP. Authentication controls access but
does not encrypt credentials or traffic; use HTTPS termination outside the
trusted LAN.

---

## Pages

| Method | Path | Auth | Returns |
|---|---|---|---|
| `GET` | `/login` | public | Login screen; redirects home if already authenticated |
| `POST` | `/login` | public | Form login redirects; JSON login returns `ok` and `csrf_token` |
| `POST` | `/logout` | session + CSRF | Clears the session and redirects to login |
| `GET` | `/` | session | Dashboard (HTML) |
| `GET` | `/board` | session | Class board (HTML) |
| `GET` | `/schedule` | session | Schedule + calendar (HTML) |
| `GET` | `/reports` | session | Reports (HTML) |
| `GET` | `/configs` | session | Codec config backups, history and diffs (HTML, #537) |
| `GET` | `/room/<name>` | session | Single-room troubleshooting page (HTML) |
| `GET` | `/tutoring` | session | Tutoring monitor (HTML, #375) |

### `GET /api/nav`

The tab bar's badges, polled every 15 s by every page (`static/js/nav.js`).
Every signed-in role may call it; each part is present only when the
caller's role can open that tab (`sentinel/web/nav.py`, the same check the
request gate makes), so the tutoring-only account gets `tutoring` alone. The
bearer token reads every part.

```json
{"generated_at": "2026-11-10T08:26:56",
 "alerts": {"critical": 1, "warning": 2, "info": 0},
 "classes": {"live": 2, "partial": 1},
 "tutoring": {"live": 1}}
```

`alerts` is open alerts by severity (`GET /api/alerts` `counts`). `classes`
counts live scheduled-class sessions (connecting, active or partial; Connect
Now calls are not classes), `partial` those with a room not connected.
`tutoring` counts today's sessions in state `live`.

---

## Health

### `GET /healthz`

**200** when the service is working, **503** when it is merely running. The
status code is the contract; the body says which component stopped.

Each background thread writes a `heartbeats` row when it *completes* a pass, so
a thread that is alive but throwing every tick reads as stopped — the honest
answer, and the one an external watchdog needs.

```json
{
  "ok": false,
  "started_at": "2026-07-24T07:02:11",
  "uptime_sec": 25133.4,
  "generated_at": "2026-07-24T14:01:04",
  "devices": 12,
  "seconds_since_last_poll_outcome": 12.3,
  "components": {
    "poller":      {"expected": true, "alive": true,  "period_sec": 60,
                    "stale_after_sec": 240, "last_ok": "2026-07-24T14:00:52",
                    "age_sec": 12.3, "detail": "12 device(s) polled", "stale": false},
    "scheduler":   {"expected": true, "alive": false, "period_sec": 10, "…": "…"},
    "maintenance": {"expected": true, "alive": true,  "period_sec": 300, "…": "…"}
  },
  "backup": {"last": "2026-07-24T03:00:07", "name": "sentinel_history-2026-07-24.db",
             "age_sec": 39657.0, "bytes": 7675904, "stale": false,
             "verified": true},
  "alerting": {"mode": "in-app", "active": {"critical": 1, "warning": 0, "info": 0}},
  "config": {"path": "C:\\DLSentinel\\sentinel_config.json",
             "loaded_at": "2026-07-24T07:02:11",
             "file_mtime": "2026-07-24T11:28:03", "stale": true},
  "problems": ["scheduler thread is not running"]
}
```

- `expected` is `false` for `scheduler` when `scheduling_enabled` is `false`,
  and that component then cannot make the endpoint unhealthy.
- Nothing is stale during the first 120 s of uptime (`STARTUP_GRACE_SEC`).
- A component is stale after `max(period × 4, 120 s)`.
- `backup.stale` after 48 h; that also appends to `problems`.
- `backup` is the newest backup whose integrity check passed and whose file is
  unchanged since, or, before any has been checked (a fresh start), the newest
  not known to be bad, with `verified: false`. `/healthz` reads no backup's
  pages; maintenance checks them in its own thread (2.17.3).
- `alerting.mode` is always `"in-app"` — alerting is in-app by policy (no
  SMTP, no Teams); alerts land on the dashboard panel and in the event log.
  `active` counts the open alerts by severity. Open alerts are reported,
  **not** a `problem` — the watchdog's contract is "the threads are
  ticking", and it must not flap at 503 because a class alert is waiting
  for an ack on the dashboard.
- `dial_direction` reports who dials the rooms at the next bell:
  `{"effective": "codec", "source": "override", "config": "pexip",
  "override": "codec"}`. `source` is `override` when the runtime switch
  below is set and `config` when the file's value applies. Reported, not a
  `problem`.
- `config.stale: true` means `sentinel_config.json` has been edited since the
  running process read it — the fix is on disk and not yet in effect. Like
  `alerting`, it is reported rather than a `problem`; `POST /api/reload`
  clears it. Also **not** a `problem`, deliberately: an edited file is a
  normal intermediate state, not a broken service.

---

### `GET /api/settings/dial-direction`

Who places the room calls for a Sentinel VMR class, and why:

```json
{"effective": "pexip", "source": "config", "config": "pexip", "override": null,
 "pexip_configured": true}
```

`pexip_configured` is whether a `pexip` block is loaded. Without one,
`"pexip"` is refused (HTTP 400) and a stored `"pexip"` override is ignored,
since nothing could dial the rooms.

`effective` is what the next class the scheduler starts will use. `source` is
`config` when that is the file's `dial_direction`, `override` when the runtime
switch below is set; `config` and `override` show both values so an operator
can see what clearing the override would revert to. `GET /api/status` carries
the same block as `dial_direction`, which is what the dashboard shows.

### `POST /api/settings/dial-direction`

Set or clear the runtime override — the rollback for the Pexip-dial-out
default that needs neither a file edit nor a restart. Bearer token allowed
(the MCP `set_dial_direction` tool calls this).

Body `{"direction": "pexip" | "codec" | null}`. `null` clears the override and
the config file's value applies again. The override is persisted in the
database, so it survives a restart and a `POST /api/reload`, and it is written
onto the live config, so the scheduler, readiness and the class board all see
it at once.

**200** with the state above plus `"ok": true` and a `note`. **400** for any
other value or a body without `direction`.

> **It applies from the next class the scheduler starts.** A class already on
> air keeps the direction it was placed with — the direction is frozen onto the
> session at the bell — so flipping this does not move a room that is failing
> right now. For that, use the board's per-room **Re-dial via codec** (or the
> redial endpoint's `direction` body) on that leg.

### `POST /api/reload`

Re-read `sentinel_config.json` into the running service, with no
restart and no loss of runtime state.

Validate first, swap second. If the file will not load, nothing changes and
the response is **400** with the `ConfigError` text:

```json
{"description": "Config file is not valid JSON:\n…"}
```

On success, **200** with a summary of what actually changed:

```json
{
  "ok": true,
  "reloaded_at": "2026-07-28T11:31:40",
  "config_path": "C:\\DLSentinel\\sentinel_config.json",
  "devices": 13,
  "added": ["Centerville Valley DL Room 2"],
  "removed": [],
  "changed": [{"name": "Northview DL Room", "fields": ["password"]}],
  "settings_changed": ["pexip", "poll_interval_sec"],
  "needs_restart": [],
  "generation": 1,
  "warnings": []
}
```

- `needs_restart` lists changed `timezone` or `web.secret_key` settings.
  Their effective live values remain unchanged. Existing stored UTC class
  instants are never silently retimed; restart uses the new zone for new
  expansion and local bookkeeping.
- Disk reads, pause lookup/write and config-change rollback share the writer
  lock. A completed pause is not lost to a concurrent reload. Invalid auth is
  refused in a web runtime; offline tools may still load minimal configs.
- Results from removed, reconfigured or paused devices are discarded before
  history/alert writes. Unchanged devices can complete an in-flight poll.
  Config and nested fleet data are returned as detached generation snapshots.
- Node changes invalidate registration/VMR/readiness caches. Delayed replies
  from the old node cannot refill them. Baseline SIP reads are cached until
  reload, and address/credential changes invalidate protocol fallback choices.
- Diagnostic jobs capture one config/client generation. A job not yet started
  when that generation changes fails and must be prepared again; an operation
  already running finishes against its captured generation.
- `changed` names **fields, never values** — a corrected password is the
  change this endpoint exists to apply and must not come back out of it.
- Every device that still exists keeps its runtime state: status, last-change
  time, uptime accounting, call info, transition history. Nothing transitions
  because a reload happened. A restart would make each room leave `PAUSED`
  on its first poll and can re-raise standing outage alerts.
- Devices added start as pending, exactly as they would at startup; devices
  removed have their snapshot row and status state dropped.
- Devices are keyed by **name** here as they are everywhere else, so renaming
  a room reads as a delete plus an add: the new name starts with no history
  and the old rows stay under the old name. Rename during a maintenance
  window.
- A pause made through `POST /api/device/<name>/monitor` whose file write
  failed (`persisted: false`) survives the reload — the file's stale flag does
  not undo the operator's toggle. A pause that *was* written is simply read
  back from the file.
- `poll_interval_sec`, `school_hours`, `timezone`,
  `scheduling_enabled`, `display_names`, and the `pexip` and `schedule_view`
  blocks all take effect live. The Pexip client is rebuilt when its block
  changes. Turning `scheduling_enabled` on or off starts or
  stops the scheduler thread. A timed-out stop retains the live thread handle,
  so a reload cannot create a second scheduler loop; it may be started again
  after the original loop has exited.
- `warnings` carries the same non-fatal config warnings the loader produces at
  startup (unknown keys and the like).
- One `config_reload` event is written to the history under `__service__`, so
  any state change that follows a reload has a visible cause.

---

## Fleet monitoring

Every read in this section has a typed MCP tool as of #284 — `get_fleet_status`,
`get_device`, `get_room`, `get_sweep`, `get_log` and `list_alerts`. See
[`agent_mcp.md`](agent_mcp.md); an agent should reach for those rather than
build these requests itself.

### `GET /api/status`

The whole dashboard state.

```json
{
  "generated_at": "2026-07-24T14:01:04",
  "devices": [
    {"name": "Applegate DL Room", "school": "Applegate", "ip": "192.0.2.70",
     "port": 443, "sip_uri": "18100@example.org",
     "sip_address": "18100@example.org", "type": "codec",
     "monitor": true, "status": "OK", "warn_reason": null,
     "call_info": null, "uptime_pct": 100.0, "latency_ms": 143,
     "error": null, "alerted": false, "last_change": "2026-07-24T07:03:02",
     "last_poll": "2026-07-24T14:00:52"}
  ],
  "summary": {"total": 12, "up": 8, "in_call": 1, "warn": 1, "down": 1, "paused": 1},
  "poll_interval_sec": 60,
  "school_hours": "07:30-15:30",
  "started_at": "2026-07-24T07:02:11",
  "last_outcome_at": "2026-07-24T14:00:52"
}
```

`status` is one of `OK`, `IN_CALL`, `WARN`, `DOWN`, `PAUSED`.
`sip_address` is the live SIP URI read from the codec's `/Status` XML (or
initialized from configuration snapshot), or `null` if unreachable/non-codec.
Comparing `sip_address` with configured `sip_uri` surfaces any configuration
drift immediately.
`warn_reason` is one of `unregistered`, `codec diagnostics warning`,
`slow response`, `flapping`, `auth failed` — first match only.
`call_info` is `{"far_end": "...", "duration": "..."}` when the codec reports a
call, and is present for `WARN` too (a room in a call that also has a warning).

`error` carries **why** an unreachable poll failed, formatted
`ExceptionClass: message` — `"TimeoutError: timed out"` (nothing is answering
at that address: dead hardware, wrong VLAN) versus
`"ConnectionRefusedError: [Errno 61] Connection refused"` (something *is*
answering, so the address is live but the software or port is not). It is
`null` on a reachable device and on a `PAUSED` one — a paused room is switched
off, not failing. When a poll is retried, the **second** attempt's exception is
the one recorded. The dashboard shows this line in the device Details popup.

`alerted` is whether an alert is currently open for the device. It lets
the panel tell "quiet because healthy" from "quiet because someone acked",
and lags a fresh transition by one poll cycle.

Sorted by `(school, name)`, case-insensitive.

### `GET /api/device/<name>`

Everything in `/api/status` for one device, plus history. **404** if unknown.

```json
{
  "…": "all /api/status device fields",
  "uptime_24h": 100.0,
  "uptime_7d": 99.4,
  "sparkline_24h": "▇███████▇██████████████",
  "last_seen": "2026-07-24T14:00:52",
  "last_polled": "2026-07-30T08:57:03",
  "events": [{"ts": "…", "kind": "transition", "from": "OK", "to": "DOWN",
              "detail": null}]
}
```

`last_seen` is when the device last **answered** — it advances only on a poll
that found it up (`OK`/`IN_CALL`/`WARN`), so a room that has been down for a
week reports last week. `null` means it has never answered within the poll
history. `last_polled` is when it was last **contacted**, up or down, which is
what `last_seen` used to carry for every caller alike.

`kind` is one of `transition`, `call_start`, `call_end`, `dial_attempt`,
`dial_ok`, `dial_fail`, `dial_fallback_ok`, `dial_fallback_fail`,
`dial_fallback_error`, `disconnect`, `mid_call_drop`, `mid_call_redial`,
`mid_call_recovered`, `teardown_failed`,
`dialout_pull`, and for a Pexip-dialled leg (#338, the default direction)
`dialout_attempt`, `dialout_ok`, `dialout_fail`, `dialout_redial`,
`dialout_recovered`. Newest first, 25 max.

Service-wide events are recorded against the pseudo-device `__service__`:
`clock_jump`, `scheduler_oversleep`, `vmr_provisioning_failed`,
`vmr_reconciliation_failed`, `service_downtime`, `watchdog_alert`.

Pause/resume toggles (below) record `monitor_paused` / `monitor_resumed`,
with `detail` naming the source (`source=web`, `source=daily auto-resume`).

### `GET /api/room/<name>`

Everything the `/room/<name>` page shows, in one read. Composition, not
new data: `/api/device/<name>`'s payload, the room's own call legs over the
last 30 days with the class each belonged to, and the device's config block.
**404** if unknown.

```json
{
  "generated_at": "2026-07-29T08:58:04",
  "window_days": 30,
  "from_date": "2026-06-30",
  "to_date": "2026-07-29",
  "device": {"…": "the /api/device/<name> payload, verbatim"},
  "config": {"sip_uri": "18100@example.org", "auto_answer": true,
             "monitor": true, "port": 443, "protocol": "auto",
             "type": "codec"},
  "legs": [{"session_id": 5012, "occurrence_id": 811,
            "occurrence_date": "2026-07-28", "series_name": "Spanish II",
            "destination": "60001@example.org",
            "session_created_at": "2026-07-28T08:57:03",
            "starts_at_utc": "2026-07-28T13:00:00+00:00",
            "state": "connected", "attempts": 1, "redials": 0,
            "connected_at": "2026-07-28T08:58:12",
            "disconnected_at": "2026-07-28T09:45:00",
            "last_error": null, "pexip_verified": true,
            "quality_flag": null, "max_packet_loss_pct": null}]
}
```

The response includes `timezone` for display. Room, schedule and report
`generated_at` values carry UTC offsets so freshness does not depend on the
browser having the server's host timezone. New call timestamps have UTC offsets;
`session_date` selects the configured-zone calendar date and `session_time_basis`
is `offset_recorded`. Older naive timestamps retain their recorded date with
`legacy_local_unknown`; their historical host zone and DST fold are unknown.
They are grouped after offset-bearing evidence within the same date, without
claiming exact order against it. Raw timestamp values are preserved. The room
page labels legacy times, leaves unknown durations blank, and never extends a
closed session's missing end time to the current time. `session_state` and
`session_ended_at` expose the durable session evidence used for that decision.

Legs are newest date first, and only this room's — an external participant
is never one of them. `config.auto_answer` and `config.protocol` appear in no
other endpoint; with `sip_uri` they are what decides whether the board's
"Pull room in" can work at all, which is most of the reason this endpoint
exists. Nothing here is newly exposed: `sip_uri` is already in `/api/status`,
and no credential is in the block.

### `POST /api/device/<name>/monitor`

Pause or resume monitoring for one device.

```json
{"monitor": false}
```

Answers `{"name": "…", "monitor": false, "persisted": true}`. **404** if the
device is unknown, **400** if `monitor` is not a boolean.

The flag is applied live — a paused room stops being polled on the next
cycle, shows as grey `○ PAUSED`, and its DOWN alerts are silenced — and is
written back to the device's `"monitor"` entry in `sentinel_config.json`
(atomically, preserving everything else in the file), so the config file, the
running service, and a restart all agree. `persisted: false` means the live
toggle took effect but the file write failed; the log says why.

There is **no pause duration**. Instead, once a day (after 06:00 local, from
the maintenance thread) every paused room is pinged on its configured port,
and any that answers is resumed automatically — the guard against a room
being forgotten in the paused state forever. A room paused while it is still
on the network will therefore come back under monitoring the next morning.

### `GET /api/sweep`

Morning sweep: problem devices grouped by school.

```json
{"generated_at": "…", "all_green": false,
 "problems_by_school": {"East High School": [{"name": "East High School Cart",
   "ip": "192.0.2.80", "status": "DOWN", "last_seen": "…",
   "last_polled": "…"}]}}
```

### `GET /api/log`

`{"lines": ["2026-07-24 14:00:52  …", …]}` — the last 100 of a 500-entry
in-memory ring. Lost on restart. Every alert also appears here as an
`ALERT:` line; the durable copy is `GET /api/alerts`.

### `GET /api/alerts`

The dashboard panel's feed (in-app alerting spec §5).

```json
{
  "generated_at": "2026-07-29T08:47:12",
  "active": [
    {"id": 12, "ts": "2026-07-29T08:45:01", "severity": "critical",
     "title": "Class Not Ready", "message": "Adv Bio 08:57 — Hilltop DL is DOWN",
     "device_name": null, "occurrence_id": 31,
     "resolved_at": null, "resolved_how": null}
  ],
  "recent_resolved": [
    {"id": 9, "ts": "2026-07-29T07:12:40", "severity": "critical",
     "title": "Device DOWN", "message": "Hilltop DL (192.0.2.81) went down",
     "device_name": "Hilltop DL", "occurrence_id": null,
     "resolved_at": "2026-07-29T07:31:02", "resolved_how": "recovered"}
  ],
  "counts": {"critical": 1, "warning": 0, "info": 0},
  "unalerted_failing": ["South Pinehurst DX70", "Southwood DL Cart 2"]
}
```

`active` is open alerts (newest first, capped at 200); `recent_resolved` is
the last 24 h, `resolved_how` is `"ack"` (a human clicked ✓) or
`"recovered"` (the device came back and its open alerts self-closed).

`unalerted_failing` is the device names currently `DOWN` or `WARN` with **no
open alert** — sorted, and `PAUSED` never appears. `counts` describes
open alerts, not problems, so the panel can read
`{"critical": 0, "warning": 0, "info": 0}` while several rooms are failing,
because every alert has been acked. This list is what makes a
quiet panel honest: the dashboard appends *"N failing devices with no open
alert"* to the header (zero severity counts are not printed, so with nothing
open that phrase is the whole header) and shows the panel whenever the list is
non-empty. It is not school-hours gated — it describes the fleet rather than
paging.
`severity` is `critical` / `warning` / `info`.

### `POST /api/alerts/ack`

Body `{"ids": [12, 13]}`. Resolves the given open alerts as acknowledged.
Idempotent: already-resolved or unknown ids are ignored, and the response
`{"resolved": n}` says how many actually closed. **400** for a missing,
empty, or non-integer `ids` list.

---

## Codec configs

The Configs tab. Read-only towards codecs; the only write is the check,
which queues GET-only reads as a job. Times are local wall clock, to the
second.

### `GET /api/codec-configs`

```json
{"generated_at": "...",
 "rooms": [{"room": "Hillside DL Room 1", "school": "Hillside", "ip": "...",
            "status": "drifted", "status_text": "Drifted (1 setting)",
            "drift_count": 1, "added": 0, "removed": 0,
            "device_change": null, "firmware_change": null,
            "last_good_status": "drifted",
            "last_attempt": "2026-11-12T18:00:04",
            "last_read_ok": "2026-11-12T18:00:04",
            "last_confirmed_unchanged": "2026-11-11T18:00:03",
            "last_changed": "2026-11-12T18:00:04", "last_error": null,
            "baseline_set_at": "2026-08-10T15:46:34",
            "baseline_source": "codec_configs/hillside_dl_room_1.txt",
            "baseline_version_id": 3, "latest_version_id": 41,
            "product": "Cisco Codec", "version": "ce9.15.3.22",
            "serial": "..."}],
 "nightly": {"hour": 18, "retries": 2, "date": "2026-11-12", "passes": 1,
             "last_at": "..."},
 "job": null}
```

`status` is one of `matches`, `drifted`, `different_codec`, `unread` (the
latest attempt failed; `last_read_ok` is the last good read),
`never_read`, `no_baseline`, `paused` (monitor flag off; not read at night
or by a check of every room). `job` is the running or most recent check job.

### `GET /api/codec-configs/rooms/<name>`

`{"room": <the row above>, "versions": [...]}`, newest first. Each version
has `id`, `source` (`baseline` or `read`), `captured_at`, `last_seen_at`,
`product`, `version`, `serial`, `setting_count`, `is_baseline`,
`is_latest`, and `changes` (`{changed, added, removed}` from the version
before; `null` for the first). 404 for a name that is not a codec room.

### `GET /api/codec-configs/diff?a=<ref>&b=<ref>[&all=1]`

A reference is a version id, `baseline:<room>` or `latest:<room>`. Returns
`a` and `b` (each described, with a `label`), `firmware_differs`, `counts`
(`changed`, `added`, `removed`, `hidden_volatile`, `hidden_firmware`),
`sections` (`[{name, changed, added, removed}]`, each entry `{path, a, b,
line_a, line_b}`), `notes`, and `show_all`. 400 without both refs; 404 for
a reference that names nothing.

### `GET /api/codec-configs/versions/<id>/download`

The version as a text attachment in the committed snapshot file's form.

### `POST /api/codec-configs/check`

Session + CSRF, or the bearer token. Optional `{"rooms": [exact names]}`;
without it, every codec room. **202** with the job (poll
`/api/agent/jobs/<id>`); 400 for an unknown or non-codec room; 409 while
another agent job runs. The job's `result` is `{read, matches, drifted,
different_codec, no_baseline, unread: {room: error}, alerts}`.

---

## Ad-hoc calls

### `GET /api/sessions`

```json
{"sessions": [
  {"id": 5012, "destination": "12345", "destination_kind": "vmr",
   "destination_label": "VMR 12345", "created_at": "…", "state": "active",
   "dial_direction": "pexip",
   "legs": [{"device_name": "Applegate DL Room", "state": "connected",
             "attempts": 1, "codec_call_id": "7", "pexip_verified": true,
             "connected_at": "…", "error": null, "note": null,
             "max_packet_loss_pct": 0.4, "quality_flag": "ok",
             "external": false, "external_label": null,
             "dial_direction": "pexip", "pexip_participant_id": "…"}]}]}
```

50 newest, id descending. `state` ∈ `connecting` | `active` | `partial` |
`failed` | `disconnected`; leg `state` ∈ `pending` | `dialing` | `retrying` |
`connected` | `failed` | `disconnected`.

A session leaves this list once it is `disconnected`, or `failed` when it was
an ad-hoc Connect Now call. Teardown — the bell, End class, or a session
disconnect — gives every leg it reaches a terminal state: a leg caught
mid-dial or mid-re-dial (`retrying`) is hung up if a call may exist and then
reads `disconnected` if it was ever in the call, `failed` if not, keeping its
dial error. Once every leg is terminal the session is `disconnected`.
A leg whose hangup failed keeps its state, so its session stays listed —
that room may still be on air.

`destination_kind` is `vmr` (our Pexip) or `external` (someone else's bridge).
For `external`, Pexip verification, dial-out fallback and conference teardown are
all deliberately skipped, and `pexip_verified: false` is expected, not a fault.

**External participants.** A leg with `"external": true` is a site with no
codec — a college joining the class through the Zoom CRC. Pexip dials it into the
class VMR; there is nothing to command at the far end, so Pexip is the only
witness that it joined, and `external_label` is the human name for it. It is
the same `describe()` label as everywhere else, so it carries the whole dial
string — `Zoom meeting 12345678901.4321..987654` — since #291 reversed the
truncation it used to apply. External participants only exist on a call our
own Pexip hosts.

### `POST /api/connect`

Dial rooms into a destination. One of `destination`, `zoom`, or
`external_destination_id` — never a registered room alongside either of the
other two.

```jsonc
{ "devices": ["Applegate DL Room", "Hilltop DL Room"],
  "destination": "12345" }               // VMR alias or SIP URI, ≤120 chars
```

```jsonc
{ "devices": ["Applegate DL Room"],
  "zoom": { "meeting_id": "123 4567 8901",  // 8–12 digits; spaces/dashes/dots stripped
            "passcode":   "6789",           // optional, ≤16 digits
            "host_key":   "123456",         // optional, exactly 6 digits
            "domain": "eu01.zoomcrc.com" } } // optional, default zoomcrc.com
```

The Zoom URI is assembled **on the server** — an empty field keeps its
separator, so a host key with no passcode is `<id>...<key>@zoomcrc.com`, three
dots. The reply says what was actually dialled.

`domain` lets a regional CRC host through unchanged; omitted, it is
`zoomcrc.com` exactly as before. A host that is not `zoomcrc.com` or a
subdomain of it is a 400 — rewriting one silently would dial a real address at
the wrong bridge, which from the classroom looks identical to a broken codec.
The same field is accepted by the two other places a Zoom block is submitted:
`POST /api/external-destinations` and the DL Junction site answer below.

#### A saved external room

```jsonc
{ "devices": ["Applegate DL Room"],
  "external_destination_id": 2 }   // a row from GET /api/external-destinations
```

The id, not the address: the **server** resolves it against the registry as it
stands now. A client posting the room's `destination` string instead is posting
whatever it last loaded, so a room deleted since then gets dialled anyway — an
ad-hoc call placed at an address nothing here knows about any more, which is
the silent version of the *"no longer registered"* the scheduler raises at the
bell. Accepted as `2` or `"2"`, like every other place the id is read.

The session is `external` whatever `kind` the row stores, because a row in that
table is somebody else's bridge by definition — so Pexip verification, dial-out
fallback and conference teardown are skipped exactly as they are for a `zoom`
block.

**202**

```json
{"session_id": 5013, "destination": "12345678901.6789..123456@zoomcrc.com",
 "destination_kind": "external"}
```

Dialling proceeds on a background thread; poll `/api/sessions` for progress.

**400** — no destination, unknown device, a non-codec device, a malformed Zoom
field (*"Host key must be exactly 6 digits (got 5)."*), an
`external_destination_id` naming no registered room (*"Unknown external room:
2."* — a 400 rather than a 404, since the id names what these codecs would
dial, not the thing being addressed), or one supplied alongside a `destination`
or a `zoom` block. That last is refused rather than ranked: two answers to
where these rooms are dialling, and picking one would dial somewhere nobody
asked for. A blank `destination` beside a room id is nobody saying anything and
is fine. `zoom` keeps its precedence over `destination`, so every body written
before #291 behaves exactly as it did.

### `POST /api/sessions/<session_id>/disconnect`

**202** `{"ok": true}`. **404** if the session is not in memory (it ended, or it
predates a restart). Runs on a background thread; **failures are not reported**.

---

## Class board

### `GET /api/board`

Every class running now or starting/ending within 90 minutes, fusing three
views: what was scheduled, what the orchestrator did, and what the fleet poller
independently sees.

```json
{"generated_at": "…", "timezone": "America/New_York",
 "classes": [
  {"occurrence_id": 412, "name": "Spanish II", "date": "2026-07-24",
   "status": "active", "vmr_alias": "12345",
   "destination": "12345", "destination_kind": "vmr",
   "destination_label": "VMR 12345", "external_room": null,
   "starts_at": "2026-07-24T13:00:00+00:00", "ends_at": "…",
   "start_time": "09:00", "end_time": "09:45",
   "scheduled_end_time": "09:45", "extended_by_sec": 0, "extension_cap_sec": 1800,
   "running": true, "session_id": 5012, "session_state": "active",
   "readiness": {
     "ready": true, "dialout_state": "unproven", "reasons": [], "dialout_warnings": [], "vmr_exists": true,
     "rooms": [{"device_name": "Applegate DL Room", "reachable": true, "in_config": true, "busy": false, "auto_answer": true,
                "dialout_ready": "unproven", "dialout_checked_at": null, "dialout_outcome": null}]
   },
   "legs": [{"device_name": "Applegate DL Room", "school": "Applegate",
             "leg_state": "connected", "device_status": "IN_CALL",
             "pexip_verified": true, "connected_at": "…", "duration_sec": 1931,
             "quality_flag": "ok", "max_packet_loss_pct": 0.4,
             "attempts": 1, "error": null, "note": null,
             "suggested_action": {"action": null, "label": "Connected", "why": "leg connected and verified", "blocked_reason": null},
             "history": {"attempts_30d": 42, "failed_30d": 2, "first_try_pct": 95.2, "mid_class_drops": 0, "trend": "stable"}}]}]}
```

**What the class dials.** `vmr_alias` alone cannot say it: a
direct-external class stores `""` there, because no conference of ours is
provisioned for one. The four `destination*` / `external_room` fields resolve
it the same way the scheduler will at the bell:

| Class | `destination` | `destination_kind` | `destination_label` | `external_room` |
|---|---|---|---|---|
| VMR | the alias | `vmr` | `VMR 12345` | `null` |
| External, direct | the bridge's dial string | `external` | `Zoom meeting 12345678901.4321..987654` | `College SOC 150A` |
| External, bridged | the class VMR's alias | `vmr` | `VMR 60000` | `College SOC 150A` |

`destination_kind` is **`vmr` for a bridged class**: it dials a real conference
of ours and keeps dial-out fallback, participant verification and teardown, so
calling it external here would tell the board the opposite of what is true. Its
far end arrives separately, as a leg with `"external": true`.

`external_room` is the operator's own name for the bridge — what they scheduled
the class on, and what the board card shows. `destination_label` spells the
dial string out in full, passcode and host key included, for the same reason
`GET /api/external-destinations` does.

A registry row deleted out from under an active class resolves to
`"destination": ""` with a `null` label and `null` room, rather than failing
the board for every other class on it.

`readiness` evaluates pre-class health 10 minutes prior to start time. Two
fields answer two different questions and should not be conflated:

- **`ready`** — no blocker was *observed* (`reasons` says which, if any). This
  is what the board light and #97 key off.
- **`dialout_state`** — whether Pexip dialling *out* to the rooms has been
  demonstrated: `blocked` | `unproven` | `verified`, per-room in
  `rooms[].dialout_ready`. `verified` comes only from a recorded dial-out
  probe and expires after 7 days, so **`unproven` is the normal state of a
  healthy fleet** and is not an alert condition.

`ready` never implies reachability: a registered, auto-answering codec can
still reject incoming calls. A successful dial-out probe supplies that separate
evidence; absence of a probe is not evidence of a fault.
`dialout_warnings` carries demonstrated dial-out problems (a failed probe, a
missing SIP URI, auto-answer off, no live registration on Pexip); the mere
absence of a probe never warns.

A room is reported `blocked` without any dial when Pexip holds **no live
registration** for its `sip_uri` — either the codec is powered off, or its
registration is orphaned on a node the deployment no longer has. That check is
sound in the refuting direction only: a live registration is necessary to be
dialled and nowhere near sufficient.
`suggested_action` provides prioritized operator guidance (`action` ∈ `redial` | `dialout` | `check_network` | `check_codec` | `wait` | `null`).
`history` carries 30-day room reliability metrics for decision support.
`leg_state` is what the class believes; `device_status` is what the poller sees
independently. **Disagreement is the signal** — a leg reading `connected` while
the poller says `DOWN` is the "looks fine, class is black" case.

**District closures.** A room a closure left out of today's class is
still listed, after the others, as `"leg_state": "closed", "closed": true`,
with the closure in `note` (`"Southwood closed (Snow day)"`). It is not dialled,
not part of `readiness`, and its `suggested_action` is blocked. The class entry
carries `closed_rooms` (a list, empty for most classes) and `closure_note`.

Occurrence `status` ∈ `pending` | `active` | `degraded` | `completed` |
`failed` | `missed`.

### `POST /api/sessions/<session_id>/legs/<device_name>/redial`

Hang up if connected, then dial again. Resets the automatic re-dial budget — a
human has decided this is worth another go — and puts a room an operator
dropped back into the class. **202** `{"ok": true}`, work on a background
thread. An external participant is not hung up first: Pexip places a
fresh dial-out alongside the stale leg, which the conference teardown ends.

Optional JSON body `{"direction": "pexip" | "codec"}` switches the
room to the other dial direction for the rest of the class before dialling:
`codec` has the room dial the VMR in itself, `pexip` has Pexip ring the
room. The choice is written to the leg, so it survives a restart and shows
on the board and in the call log. Without a body the leg re-dials the way it
was placed. **400** for any other value. **404** (the per-leg buttons'
usual mapping for a refused address) for `pexip` on a direct external class —
Pexip cannot dial a room into a bridge it does not host.

### `POST /api/sessions/<session_id>/legs/<device_name>/disconnect`

Drop one room without ending the class. **202** `{"ok": true}`.

All three per-leg buttons answer **404** for an unknown session or room and
for an address the orchestrator refuses, and **500** for anything else it
raises: that is a fault in the server, not the request.

**404** for an external participant, the refused-address case above:
dropping a room works by telling its
codec to hang up, and an external participant has no codec here to tell. End the
class, or have the far end leave.

External-leg drop is not wired through Pexip's per-participant disconnect
command. The platform supports that command and the dial-out probe uses it
for cleanup; this browser action still works through a room's codec.

Runs **asynchronously on a background thread**, returning **202** immediately.
The board polls and reflects the change once processed.

### `POST /api/sessions/<session_id>/legs/<device_name>/dialout`

"Pull room in" — have Pexip dial the room. **202** `{"ok": true}` — the dial
runs on a background thread (the documented `participant_id` in the reply was
never true of this handler; it dials with `background=True`). The leg shows
*"Pexip dialling the room"* while the ring is in flight, then *"pulled in —
Pexip dialled the room"* once Pexip reports the room answered
(`connect_time`, the same discriminator the dial-out probe uses). A dial
nobody answered within 60 s is hung up rather than left ringing on the
conference.

**404** if the session or room is unknown, and for the refusals: Pexip is not
configured, the room has no `sip_uri`, the call is on an external bridge
(*"…Use Re-dial to have the room dial in itself."*), or the leg is an external
participant Pexip already dials. The orchestrator raises `ValueError`
for each, which the per-leg buttons map to 404; anything else is a **500**.

Note this does not check `auto_answer`: a room that will not auto-answer simply
rings — for the 60-second verify window, after which the stray leg is
disconnected.

### `POST /api/board/occurrences/<occurrence_id>/end`

End a class early and disconnect every room. **Synchronous** — it runs the same
`teardown.end_occurrence` the scheduler runs at the bell, so the response
describes what actually happened to each room.

| Status | Body | Means |
|---|---|---|
| **200** | `{"ok": true, "failures": []}` | Every room confirmed off air. |
| **207** | `{"ok": false, "failures": [{"device_name": "Room A", "error": "disconnect failed: timed out"}]}` | The class left the live set, but at least one room did not confirm. Each failure also writes a `teardown_failed` event and raises an *Auto-Disconnect Failed* alert. |
| **404** | | Unknown occurrence. |
| **409** | | The status is not one of `constants.LIVE_OCCURRENCE_STATUSES` — `starting`, `active`, `degraded`, `failed`. |

A `failed` class is accepted: its dial failed, but a leg can still be holding a
dialed-but-unverified call, and this is the only control that hangs it up.

A room still dialling or re-dialling when the class ends is hung up if it may
hold a call and closed either way — `disconnected` if it was ever in the call,
`failed` if not — so the session leaves `GET /api/sessions` with the class
(#376). A room in `failures` keeps its state, and its session stays listed.

The occurrence's status after teardown is `completed` only if it was `active`;
`starting` becomes `failed`, and `degraded` and `failed` survive, because the
clean-rate/success-rate distinction in the reports depends on it. With no live session (after a restart) the rooms and the
Pexip conference come from the **call log**, not the current series row.

`end_time` is when the class **actually** ends, which is later than
`scheduled_end_time` once it has been extended; `extended_by_sec` is how
far, and `extension_cap_sec` how far it may go in total. Everything downstream —
the board clock, mid-class recovery and its last 5 minutes without re-dials
(#444), teardown — follows `ends_at`.

### `POST /api/board/occurrences/<occurrence_id>/extend`

Push a running class's end time back, so a lesson running over is not cut off
mid-sentence. Body: `{"end_time": "HH:MM"}` — an absolute local time, not an
increment, so the operator sets the time the lesson needs and the board can show
what it is now.

| Status | Body | Means |
|---|---|---|
| **200** | `{"ok": true, "occurrence_id": 412, "end_time": "10:10", "ends_at": "…"}` | The occurrence's end instant moved. Nothing was dialled and no status changed. |
| **400** | | `end_time` is missing or not `HH:MM`, is not later than the current end, or is past `EXTENSION_CAP_SEC` (30 min) from the **scheduled** end. The message names the latest time allowed. |
| **404** | | Unknown occurrence. |
| **409** | | The class is not running, was torn down mid-request, or the extension would run over another booking of an involved room or of the VMR — the message names the room and the class. |

The cap is cumulative per occurrence and measured from the scheduled end, so
repeated extensions cannot walk past it. The new end is written to the
occurrence (`ends_at_utc`, plus `extended_by_sec`), never to the series: next
week's class keeps its bell times, and a service restarted mid-extension still
tears down at the extended time. An end time after local midnight cannot be set
from here.

---

## Scheduling

### `GET /api/schedule/series`

`?include_inactive=1` to include retired series.

```json
{"series": [{"id": 3, "name": "Spanish II", "vmr_alias": "12345",
  "start_time": "09:00", "end_time": "09:45", "days_of_week": "0,1,2,3,4",
  "start_date": "2026-09-01", "end_date": "2027-06-01",
  "participants": ["Applegate DL Room", "Hilltop DL Room"],
  "active": 1, "deactivated_at": null, "auto_reconnect": true,
  "paused": false, "host_view": null,
  "one_off": false, "past": false, "connection_type": "local"}]}
```

`participants` is decoded from its stored JSON here, so the API's contract is a
list. `one_off` (occupies exactly one date) and `past` (last date has gone by)
are derived, never stored. So is `connection_type` — `local`, `zoom`, a partner
key from the config's `connection_types`, or `other` — which is what the
schedule view's filter checkboxes read: `local` for a class with no
far end, otherwise taken from the external rooms (a partner's `name_pattern`
in a room's name, then a partner's `domains` or a `zoomcrc.com` address), and
`other` for a far end that is none of those. Occurrence rows carry the same
field. `outside_participant_expected` is a real boolean: a genuine far end
is expected, independent of who owns the meeting. Occurrences retain their
materialized value even after the series changes. `auto_reconnect` and
`paused` are real booleans here, stored as
0/1 — see the POST below for what turning it off does. `host_view` is the VMR
layout this class's room is created with, `null` meaning "use
`pexip.default_host_view`".

### `GET /api/schedule/layouts`

The VMR layouts a class can be given, for the series editor's dropdown. No
token — a read, like the rest of the schedule reads.

```json
{"layouts": [{"value": "four_mains_zero_pips", "label": "Quad split (2x2)"}],
 "default": "four_mains_zero_pips"}
```

Read from the Management Node's own configuration schema
(`/api/admin/configuration/v1/conference/schema/`) so it matches the Infinity
version actually installed, cached for the life of the process. With Pexip
unconfigured or unreachable it falls back to a static list — the dropdown is
never empty. `default` is `pexip.default_host_view`, `""` when unset.

### `GET /api/vmrs`

The VMRs DL Sentinel manages. Bearer-readable like every API read.

```json
{"vmrs": [{"id": 4, "name": "Spanish II — Willowbrook/WBR (2026-27)",
  "alias": "60001", "has_pin": true, "host_view": null, "guest_view": null,
  "provision_state": "created",
  "provision_error": null, "managed": true, "series": 2}],
 "suggested_alias": "60002"}
```

`suggested_alias` is the lowest free number at or above `CLASS_VMR_ALIAS_BASE`
(60000), counting retired VMRs and retired series as taken — the alias of a
room that may still exist on the Management Node is never reissued. The VMR
form pre-fills it, so building a room does not start with reading the Pexip
console to find a number nobody is using. Imported courses are allocated from
their own band (`IMPORT_VMR_ALIAS_BASE`, 700000) so the two can never meet.

`has_pin` rather than the PIN: it is never sent to the browser. `series` counts
the **active** classes dialing this alias, which is what makes "can I retire
this" answerable from the list. `provision_state` is `pending` (declared, not
yet on Pexip), `created`, or `error` — with `provision_error` carrying the
Management Node's reason, so a failed create is visible instead of being
silently retried forever.

Aliases that exist only as free text on a series — CSV/DL Junction imports, and
anything created before this table — are listed too, with `"managed": false`
and every managed-only field `null`. The reconciliation pass keeps them alive
but DL Sentinel does not own them and will not delete them.

### `POST /api/vmrs`

Create (omit `id`) or edit (supply `id`). It provisions a room on the
Management Node.

```jsonc
{ "id": 4,                              // optional; edit if present
  "name": "Spanish II — Willowbrook/WBR", // required, ≤120 chars
  "alias": "60001",                     // required on create, numeric, ≤32
  "pin": "4821",                        // optional, 4–20 digits, null = none
  "host_view": null,                    // optional layout, null = config default
  "guest_view": null }                  // optional layout, null = inherit host
```

**No Pexip call happens on this request.** The row is written and a materialize
is triggered; the scheduler thread does the network I/O, so a slow or down
Management Node never hangs the UI. `provision_state` is where the outcome
shows up, within a minute. That also means an **edit** — a rename, a new PIN, a
layout change — reaches Pexip as a `PATCH` on the next reconciliation pass,
which doubles as drift repair if someone changed the room in the Pexip console.
A layout is only repaired while the VMR has one set: with `null` Sentinel leaves
Pexip's value alone, so clearing a layout here does not change the room.

The **alias is immutable**: classes already on the calendar dial it, so changing
it in place would point them at a room that no longer answers. Retire and
create a new one.

An omitted `pin` on an **edit** means "leave it as it is" — the PIN is never
sent to the page, so a blank field cannot mean "clear it". Send `"pin": null`
explicitly to clear one.

**201** `{"id": 4}`.
**400** — missing/oversized `name`, a non-numeric `alias`, a `pin` that is not
4–20 digits, a layout not in `GET /api/schedule/layouts`, or an attempt to
change the alias.
**404** — `id` names a VMR that does not exist or has been retired.
**409** — the alias is already taken, including by a retired VMR (Pexip
enforces alias uniqueness, so the row does too).

### `DELETE /api/vmrs/<vmr_id>`

**Retire.** Soft-deletes the row and deletes the conference from Pexip. Unlike
a create, the Pexip call is made inline — the operator asked for a deletion and
deserves to be told whether it happened, and no reconciliation pass would ever
retry it, since a retired row is one the materializer stops looking at.

**200** `{"ok": true}`, plus a `"note"` when the room was not deleted on Pexip:
the VMR was unmanaged, DL Sentinel has no record of provisioning one, or the
Management Node refused. In that last case **the row is still retired** —
leaving it active would have the next pass recreate the room, against the
operator's stated intent.

**409** — an active class still dials this alias. The message names up to five
of them. Retire or repoint the classes first; taking the room out from under
next Tuesday's class would not surface until the bell.
**404** if unknown or already retired.

### `GET /api/external-destinations`

The registry of bridges that are **not ours** — a professor's Zoom meeting, a
partner's SIP bridge — that a class can be scheduled onto. Named, so
`College SOC 150A` is something you pick rather than a string you retype. Bearer
readable like every API read.

```json
{"external_destinations": [{"id": 2, "name": "College SOC 150A",
  "destination": "12345678901.4321..987654@zoomcrc.com",
  "kind": "external",
  "destination_label": "Zoom meeting 12345678901.4321..987654",
  "series": 1}]}
```

`series` counts the **active** classes pointing at this row, which is what
makes "can I delete this" answerable from the list — the same number, for the
same reason, as on `GET /api/vmrs`. `kind` is always `external`: a row in this
table is somebody else's bridge by definition, and any other value would turn
the Pexip dial-out fallback, participant verification and the teardown
disconnect back on against a conference that was never ours.

`destination_label` spells the dial string out **in full, passcode and host key
included**. That is deliberate: the operator checking why a Zoom-hosted class
will not connect is exactly the person who needs to see the parts that are ever
wrong.

Rows are in name order. There is no `active` flag. A meeting that moves is
repointed in place with the `PATCH` below, which keeps the id its classes hold;
the name never changes.

### `POST /api/external-destinations/parse`

Splits a pasted Zoom CRC address into its parts and **saves nothing**. The
first half of the paste-and-confirm entry flow: Partner College sends one finished string,
and showing the split before it is stored is what catches a passcode that is
really a host key — a mistake that otherwise produces a real address which
simply never connects.

```jsonc
{ "destination": "sip:12345678901.4321..987654@zoomcrc.com" }
```

**200** — the parts, plus the canonical string to post back to the create
below, so the confirm step submits exactly what it displayed.

```json
{"meeting_id": "12345678901", "passcode": "4321", "host_key": "987654",
 "domain": "zoomcrc.com",
 "destination": "12345678901.4321..987654@zoomcrc.com"}
```

A missing field comes back as `""`, not `null`. A `sip:` scheme, a `:port`,
surrounding whitespace and any case in the domain are all tolerated. The
three-dot form `12345678901...123456@zoomcrc.com` is a host key with **no**
passcode — the shape people get wrong, and read as two fields it silently turns
a host into a guest.

…or the parts, as Connect Now holds them, to get the address they dial,
built by the same rule `POST /api/connect` uses (the dashboard's preview; the
browser spells no Zoom address of its own):

```jsonc
{ "zoom": {"meeting_id": "123 4567 8901", "passcode": "4321",
           "host_key": "987654"} }               // domain optional
```

**400** — anything that is not a Zoom CRC address, or is one with a field that
breaks Zoom's own rules (meeting ID 8–12 digits, host key exactly 6). The
message is written to be shown to a technician as-is. The body also says
whether the text was a Zoom address at all, which is what the schedule's
external-room panel needs: a refused Zoom address is a typo that would never
connect, anything else may be another bridge, saved as pasted.

```json
{"description": "Host key must be exactly 6 digits (got 2).", "zoom": true}
```

### `POST /api/external-destinations`

Register a bridge. Create only — no `id` in the body; repointing a saved room
is the `PATCH` below.

```jsonc
{ "name": "College SOC 150A",                             // required, ≤120 chars,
                                                       // unique (any case)
  "destination": "12345678901.4321..987654@zoomcrc.com" }  // required
```

…or, from the confirm step, the parts instead of the string:

```jsonc
{ "name": "College SOC 150A",
  "zoom": { "meeting_id": "123 4567 8901",   // spaces/dashes tolerated
            "passcode": "4321",              // optional
            "host_key": "987654",            // optional, exactly 6 digits
            "domain": "eu01.zoomcrc.com" } } // optional, default zoomcrc.com
```

Pass back the `domain` the parse returned. A regional CRC host is a real
deployment, and rewriting one to `zoomcrc.com` stores a syntactically valid
address that dials the wrong bridge and never connects. A `domain` that is not
`zoomcrc.com` or a subdomain of it is a 400.

Both entry paths converge on the same round trip through the parser and back
out through the builder, so the same meeting registered from a pasted `sip:`
string and from the confirm form is one row rather than two nothing can tell
apart. Anything else is validated **loosely** — `name@host`, nothing
unprintable, ≤120 characters — because the registry is general: a Teams CVI or
a partner bridge has to be enterable without DL Sentinel knowing its dialling
rules, and the cost of an over-strict check here is a class that cannot be
scheduled at all. It is still stored in one spelling: scheme and port stripped,
host lowercased, user part untouched (a SIP user part is case-sensitive).

**201** `{"id": 2}`. No network call happens: nothing of ours is provisioned
for an external room.
**400** — missing `name` or `destination`, a `destination` that is not
`name@host`, or a Zoom address that fails Zoom's field rules.
**409** — a room with that name is already registered. The name is the
identifier CSV and DL Junction rows resolve by, so it is unique
case-insensitively; the message names the existing row and what it dials.

### `PATCH /api/external-destinations/<id>`

Repoint a registered bridge at a new dial string, keeping its id. Body
`{"destination": "…"}` or a `zoom` block, validated and stored exactly as on
the create. Only the destination changes: the name is what CSV and DL Junction
rows resolve by, and every class holds the id, so the classes on it dial the
new address from their next bell without being touched.

**200** `{"id": 2, "destination": "…"}`. **400** as for the create. **404** if
unknown. No network call.

### `DELETE /api/external-destinations/<id>`

**Hard delete** — the row is gone, not flagged. No network call.

**409** — an active class still dials this room. The message names up to three
of them and counts the rest. That refusal *is* the referential integrity the
deliberately absent soft-delete flag would otherwise provide.

Only **active** classes block. A retired class keeps its
`external_destination_id` forever, so counting those would fill the registry
with rows nothing could ever remove. History is safe either way: the call
session froze the string that was actually dialled, so a class that ran last
March still reads back correctly after its room is gone.

**200** `{"ok": true}`. **404** if unknown.

### `GET /api/schedule/occurrences`

`?from=YYYY-MM-DD&to=YYYY-MM-DD`. Both default to today in the configured
timezone. **400** on a malformed date.

```json
{"generated_at": "2026-07-24T14:01:04",
 "timezone": "America/New_York", "dial_lead_sec": 0,
 "view": {"day_start_min": 420, "day_end_min": 1020},
 "occurrences": [{"occurrence_id": 412, "series_id": 3, "date": "2026-07-24",
   "status": "active", "session_id": 5012, "name": "Spanish II",
   "vmr_alias": "12345", "start_time": "09:00", "end_time": "09:45",
   "starts_at_utc": "2026-07-24T13:00:00+00:00", "ends_at_utc": "…",
   "participants": ["Applegate DL Room"],
   "closed_rooms": [], "closure_note": null, "closure_cancelled": false,
   "cancel_reason": null,
   "start_min": 540, "end_min": 585}]}
```

`participants` is the class's full room list; `closed_rooms` is the part of it
a district closure left out that day, with `closure_note` saying which
district. `closure_cancelled` is true when the closure left too few sites and
called the class off — `status` is then `cancelled` and `cancel_reason` carries
the note, unless the class was also cancelled by hand, whose reason wins.

`status` is one of `pending`, `starting`, `active`, `completed`, `degraded`,
`failed`, `missed`, `cancelled`, or `paused` (for an occurrence belonging to a
paused series).

The response also carries `display_names` (the config's full-name → short-name
map the calendar labels rooms with), `room_scorecard` and `worst_decile_rooms`.

`start_min`/`end_min` are minutes past **local** midnight, resolved from the
stored UTC instants through the configured zone — so DST arithmetic stays on the
server rather than being reimplemented in JavaScript. Either may be `null` for a
row written before the UTC columns existed and not yet backfilled; the calendar
renders those as "could not be placed".

### `GET /api/schedule/occurrences/<occurrence_id>`

One class with the session and per-room legs that ran it — the call log entry.
Survives restarts and series deletion. **404** if unknown.

```json
{"occurrence_id": 412, "date": "2026-07-24", "status": "completed",
 "name": "Spanish II", "vmr_alias": "12345", "start_time": "09:00",
 "session": {"id": 5012, "destination": "12345", "destination_kind": "vmr",
             "created_at": "…", "state": "disconnected", "ended_at": "…"},
 "legs": [{"device_name": "Applegate DL Room", "state": "disconnected",
           "attempts": 1, "codec_call_id": "7", "pexip_participant_id": "…",
           "pexip_verified": 1, "connected_at": "…", "disconnected_at": "…",
           "last_error": null, "note": null, "max_packet_loss_pct": 0.4,
           "quality_flag": "ok", "redials": 0, "recovery_exhausted": 0,
           "dropped_by_operator": 0, "school": "Applegate"}]}
```

`session` is `null` when no call was ever placed.

### `POST /api/schedule/series`

Create (omit `id`) or update (supply `id`). A series is a standing instruction
to make codecs dial.

```jsonc
{ "id": 3,                                  // optional; update if present
  "name": "Spanish II",                     // required, ≤120 chars
  "vmr_alias": "12345",                     // ≤120 chars; the UI picks this
                                            // from GET /api/vmrs. Required
                                            // unless the class is on an
                                            // external room — see below
  "start_time": "09:00",                    // required, HH:MM
  "end_time":   "09:45",                    // required, HH:MM, after start_time
  "participants": ["Applegate DL Room"],        // required, ≥1 known codec
  "outside_participant_expected": false,   // real outside site, not the bridge
  "auto_reconnect": true,                   // optional boolean, default true
  "paused": false,                          // optional boolean; absent keeps
                                            // the current value on an edit
  "host_view": "four_mains_zero_pips",      // optional layout, null = default

  // recurring — all three together:
  "start_date": "2026-09-01",
  "end_date":   "2027-06-01",
  "days_of_week": "0,1,2,3,4",              // or [0,1,2,3,4]; 0=Mon … 6=Sun

  // …OR a one-off, instead of all three:
  "date": "2026-09-14" }
```

`outside_participant_expected` controls closure and delay site counting. Set
it to `false` for a meeting containing only our rooms, including one hosted
on Zoom. Set it to `true` when a genuine outside participant is expected.
The bridge itself does not count. Missing create values preserve the legacy
rule (external destination: true; room-only VMR: false); missing edit values
keep the existing value. An explicit value must be a JSON boolean. Copies
carry it. The destination registry's `kind` remains `external` in both cases.

`auto_reconnect: false` says this class is allowed to end early: a room that
connected and then drops mid-class is recorded as having left and is **not**
re-dialled, and no "gave up after N re-dial attempts" alert fires for it. It
does not affect the start-of-class retries for a room that never joined, and
it does not disable the operator's manual re-dial. Absent means `true`, which
is what every class did before the field existed. An edit takes effect for
occurrences that have not yet started; a class already on air keeps the value
it was dialled with.

Whatever this is set to, nothing is re-dialled automatically in the last 5
minutes before a class's end, including any extension: a room or
external site that drops then gets the same treatment, with the leg note
`left near end of class` (rather than `left early (auto-reconnect off)`) and a
`left_early` event whose detail says `near end of class`. A leg still
`retrying` or `failed` when those 5 minutes begin is not retried again and is
left for teardown. The manual re-dial is not affected. The window is the
constant `END_OF_CLASS_NO_REDIAL_SEC` (300), not a setting.

`host_view` names the Pexip layout this class's VMR is created with; absent,
`null`, or `""` all mean "use `pexip.default_host_view`". It is read **only
when the VMR is first provisioned** — changing it on a class whose room
already exists does not PATCH the live conference, and nothing is
backfilled. A value that is not in `GET /api/schedule/layouts` is a 400.

`outside_participant_expected` is an optional yes/no column in both the
import template and `classes.csv`. New exports always include it and the
fingerprint covers it. In `classes.csv` a missing column (a 2.15 export) or
a blank cell keeps an existing class's stored value; only a new class, or a
template import, takes the legacy rule: external destination means yes, a
VMR means no. Use an explicit `no` for a room-only Zoom bridge. Stale export
fingerprints are still refused. Invalid values fail validation before any
write.

#### A class on somebody else's bridge

Instead of `vmr_alias`, a class can name a room from
`GET /api/external-destinations`:

```jsonc
{ "external_destination_id": 2,       // instead of vmr_alias, never alongside
  "external_mode": "direct" }         // "direct" | "bridged"; on a create,
                                      // absent means direct. On an EDIT,
                                      // absent means keep the current mode
```

**Exactly one of `vmr_alias` and `external_destination_id`.** A body with both
is a 400 — they disagree about whether a conference of ours is provisioned —
and a body with neither is the same 400 the missing `vmr_alias` has always
been. Every body written before #291 supplies `vmr_alias` and is untouched by
this.

`external_mode` is `direct` by default: **every participating codec dials the
bridge itself and no VMR is provisioned**. What a direct class gives up is the
Pexip-side machinery there is no conference for — dial-out fallback (nothing
else can pull a room in), participant verification, and packet-loss/quality
flags. Start-of-class retry, mid-class re-dial and the end-of-period codec
hangup all still apply, because those legs are ordinary codec legs.

`bridged` is the escape hatch for a class that is large, or a room the bridge
will not accept: the class VMR **is** provisioned as usual, our rooms join it,
and Pexip dials the bridge out into the conference — so verification, quality
stats, dial-out fallback and teardown all keep working.

A bridged class therefore needs a real alias, which the exclusive-or above
forbids the body from carrying. **The server allocates one**, from the same
free-number rule `GET /api/vmrs` suggests from, and an edit reuses whatever
alias the class already has — allocating a second one per save would strand the
conference the class is currently held in. Read the allocated value back from
`GET /api/schedule/series`. A direct class stores `""`, which is what makes the
materializer skip provisioning for it.

A bridged class's alias is **registered as a managed VMR** if nothing has
claimed it yet, so it appears in `GET /api/vmrs` named after the class, with
its `provision_state`, and can be retired there once no class dials it. That is
what makes the claim permanent: **an alias, once used by a bridged class, is
never handed to another one** — including after an edit that switches the class
to `direct` (`vmr_alias` becomes `""`) or back to a plain VMR under a different
alias, either of which leaves the conference standing on Pexip. A retired VMR
row still counts as taken, so the number is never recycled.

This applies to both ways a class becomes bridged: an alias the server
allocated, and an existing VMR class converted onto an external room — whose
conference the materializer built from the series row alone, so it had no VMR
row either. An alias that is already registered is left exactly as it is.

Renaming a bridged class renames its room too, but only while the room still
carries the name that class gave it: one alias can serve several classes, so a
room an operator named in the VMR panel is never rewritten by a class edit. The
layout is not pushed — `host_view` stays read-at-provisioning-time.

**Deliberately** toggling a class off `bridged` and back on gives it a new
number; the conference it left is visible in `GET /api/vmrs` with `series: 0`
and retirable there. That is the cost of never recycling a number.

An **edit** that supplies `vmr_alias` converts the class back to an ordinary
VMR class, clearing the room and the mode: the body says what the class is, so
a leftover registry id is never left deciding what it dials.

`GET /api/schedule/series` carries `destination_kind` (`vmr` | `external`),
`external_destination_id` and `external_mode` on every row; a class created
before #291 reads as `"vmr"`, `null`, `null`.

**201** `{"id": 3}`.

**400** — missing/oversized field, malformed date or time, `end_time <=
start_time`, `end_date < start_date`, an unknown or non-codec participant, both
`date` **and** the recurring trio, no weekday selected, a non-boolean
`auto_reconnect`, a one-off dated in the past (*"…A one-off class can only
be booked for today or later."*), both or neither of `vmr_alias` /
`external_destination_id`, an `external_destination_id` naming no registered
room, or an `external_mode` that is not `direct` or `bridged`.

**404** — `id` names a series that does not exist or has been retired.

**409** — a bridged class's alias was claimed by something else between being
chosen and being registered (retry), or a conflict: another **active** series
overlaps in date range, weekday
and time, and shares a room or a **destination**. A destination is the VMR
alias or the external room — an external room is exclusive exactly as an alias
is, so two classes on one Partner College meeting at overlapping times is blocked and the
message names the room the operator picked. A bridged class holds both its
conference and the bridge, and either can be the collision. There is no
override.

On success the series materialization and VMR reconciliation are requested via a background scheduler event, so the class is live within seconds without stalling the HTTP request thread.

### `POST /api/schedule/series/<series_id>/copy`

Returns a **pre-filled body, and creates nothing**. Submit the (edited) body to
`POST /api/schedule/series`, which is where validation and the conflict check
happen — the likeliest copy is "same class, new term", which is exactly when a
conflict is likely.

**200** — the create-shaped body with `name` suffixed `" (copy)"`. Works on a
retired series; never touches the original.

A copy of an external class carries `external_destination_id` and
`external_mode` and **no** `vmr_alias`, since a body with both is refused. For
a bridged class that also means the copy is allocated its own conference rather
than being dropped into the original's.

### `DELETE /api/schedule/series/<series_id>`

**Soft delete.** The series is retired (`active = 0`, `deactivated_at = today`)
and everything it has not yet run is cancelled. Classes that already ran stay in
the call log with their room-by-room results. A class on air runs to its
scheduled end and disconnects normally.

**200** `{"ok": true, "cancelled_occurrences": 47}`, plus
`"note": "A class from this series is on air now…"` when one is.
**404** if unknown or already retired.

### `POST /api/schedule/series/<series_id>/pause`

**Pause or unpause a series.** Pausing a series stops Sentinel from
automatically initiating calls, dialling out, checking readiness, or marking
missed classes for it. Unlike retiring (`DELETE`), a paused series remains
visible on the schedule, in the calendar, and in listings with a clear `paused`
indicator. Future pending occurrences are marked `status = 'paused'`. If a
class is currently on air, it runs to its scheduled end and disconnects normally.

Accepts optional JSON `{"paused": true|false}` (defaults to `true`).

**200** `{"ok": true, "id": 3, "name": "Algebra 2", "paused": true, "affected_occurrences": 12}`,
plus a `note` when a class from the series is on air.
**400** if `paused` is not a boolean.
**404** if unknown or already retired.

### `POST /api/schedule/occurrences/<occurrence_id>/cancel`

**Call off one class on one date**, as opposed to a no-school day,
which calls off every class on that date (or, for one district, every class
left with fewer than two sites). Accepts optional JSON
`{"reason": "field trip"}` (≤120 chars).

Writes a rule into `cancellations` and flips the occurrence to
`status = 'cancelled'`. The rule is what survives: the occurrence row is a
projection the materializer rebuilds on every pass, so this cannot be undone
by a re-materialization or a service restart. The scheduler never dials a
cancelled class and no sweep marks it missed.

**200** `{"ok": true, "occurrence_id": 91, "series_id": 3, "date": "2027-02-10", "status": "cancelled"}`
— idempotent, so re-cancelling an already-cancelled class also returns 200.
**400** if `reason` is not a short string.
**404** if the occurrence is unknown.
**409** if the class is in progress (use `POST /api/board/occurrences/<id>/end`)
or has already completed or been missed.

### `DELETE /api/schedule/occurrences/<occurrence_id>/cancel`

**Put a cancelled class back.** Removes the rule and restores the occurrence to
`paused` if its series is paused, `pending` otherwise.

**200** `{"ok": true, "occurrence_id": 91, "status": "pending"}`.
**400** if the date has already passed — restoring it would hand the stale
sweep a class that never ran, and it would be recorded as missed.
**404** if the occurrence is unknown.
**409** if it is not cancelled, or if a district closure cancelled it —
reopen the district instead. A class cancelled both by hand and by a closure
loses the hand-made rule but stays cancelled, and `status` says so.

No-school days come in two kinds. An **exception day** (district
"All", or no district) shuts every district and calls off every class on the
date — unchanged from before. A **district closure** names one district, a
device `school` value such as `"Southwood"` or `"Tech North"`: that district's rooms
are left out of every class that date, and a class left with fewer than two
sites is cancelled. A site is one of our open rooms, the far end of a class
that dials an external bridge, or a college Pexip dials in. A class
already on air is never changed.

A district closure may carry `until` (`"HH:MM"`, #535): a **delayed
opening**. Only classes starting before `until` lose the district's rooms; a
class starting at or after it runs as scheduled. A 2-hour delay is `until`
`"10:00"` (08:00 plus N hours). `until` needs a district: an every-district
delay is refused with a 400.

### `GET /api/schedule/exceptions`

```json
{
  "exceptions": {"2026-12-25": "Christmas", "2027-01-15": "Snow day"},
  "closures": [{"date": "2027-01-16", "district": "Southwood", "reason": "Snow day",
                "until": null},
               {"date": "2027-01-18", "district": "Hilltop", "reason": "Delayed 2 Hrs",
                "until": "10:00"}],
  "districts": ["Applegate", "Centerville Valley", "...", "Tech North", "Tech South", "..."]
}
```

`exceptions` keeps its old shape (every-district days only). `districts` is
what a closure may name: every `school` in the fleet except `Network
Core`.

### `POST /api/schedule/exceptions/preview`

Same body as the POST below. **Writes nothing.** Returns what adding the day
would do, from the classes still to run that date (series that would run it,
for a date not yet materialized):

```json
{
  "date": "2027-01-16", "district": "Southwood", "reason": "Snow day",
  "until": null,
  "cancelled": [{"name": "Southwood Spanish", "start_time": "08:30",
                 "closed_rooms": ["Southwood DL Room 1"],
                 "open_rooms": ["Hillside DL Room 1"]}],
  "trimmed": [{"name": "Psychology (College)", "start_time": "10:00",
               "closed_rooms": ["Southwood DL Room 1"],
               "open_rooms": ["Hillside DL Room 1", "Oakview CSD Room 2"]}]
}
```

For "All", every class is in `cancelled` and `trimmed` is empty. The schedule
page's Confirm warning and the MCP `preview_exception_day` tool both read this.

### `POST /api/schedule/exceptions`

`{"date": "2027-01-15", "district": "Southwood", "reason": "Snow day"}` —
`district` optional (absent or `"All"` = every district), `reason` optional,
≤120 chars, `until` optional (`"HH:MM"`, district only; blank or absent is
all day).

**201** `{"ok": true, "date": ..., "district": ..., "until": ..., "cancelled_occurrences": 12,
"cancelled": [...], "trimmed": [...]}` — the last two as in the preview.

- **All:** cancels everything already materialized and still `pending` (or
  `paused`) for that date, so it works the morning of, not just in advance.
  Adding it again keeps the first reason.
- **A district:** the date's unfired classes are rebuilt before the response
  with the closure applied. **400** for a district not in `districts`, a date
  before today, or an `until` that is not `HH:MM`. Adding the same district
  and date again replaces the reason and `until` (so a delay can be upgraded
  to a full closure, or the other way round).

### `DELETE /api/schedule/exceptions/<date>`

`?district=Southwood` reopens one district; without it, the every-district day is
removed. **200** `{"ok": true}`. The date's classes are rebuilt — on the
scheduler's next pass (seconds) for an every-district day, before the response
for a district — so calling off a snow day the same morning puts the classes
back at once. **404** when that district was not closed on that date.

A class a district closure cancelled cannot be restored through
`DELETE /api/schedule/occurrences/<id>/cancel` — **409**, naming the closure.
Reopen the district instead.

### `GET /api/schedule/export`

**The whole schedule as the six files the repo keeps it in.** Classes,
no-school days, per-instance cancellations, meeting rooms and outside
destinations — everything schedule-shaped, always. There is no filter: a subset
could not be diffed against the committed copy, and that diff is the only
reason the format exists.

Default response: `application/zip`, `Content-Disposition: attachment;
filename="schedule.zip"`, six entries at the archive root —
`cancellations.csv`, `classes.csv`, `no_school_days.csv`,
`outside_destinations.csv`, `rooms.csv`, `EXPORTED_FROM.json`. Open it in a
browser to download it.

`?format=json` returns the same content as text, for the MCP tool and for
`tools/schedule_sync.py --url`:

```json
{
  "files": {
    "cancellations.csv": "class_key,date,reason\n...",
    "classes.csv": "key,name,vmr_alias,...\n...",
    "no_school_days.csv": "date,reason,district,until\n...",
    "outside_destinations.csv": "name,destination\n...",
    "rooms.csv": "name,alias,pin,host_view,guest_view,managed_by_sentinel\n...",
    "EXPORTED_FROM.json": "{\n  \"exported_at\": ...\n}\n"
  },
  "metadata": {
    "exported_at": "2026-09-04T14:03:11",
    "fingerprint": "<sha256 hex>",
    "sentinel_version": "2.3.0",
    "source_host": "DLSENTINEL01"
  }
}
```

`no_school_days.csv`'s `district` column is blank for an
every-district day and names the district for a closure. The trailing `until`
column is blank for all day, or `HH:MM` for a delayed opening (district
only). A file with an older `date,reason` or `date,reason,district` header,
or a row that leaves the last cells off, still reads: every district, all
day.

`rooms.csv` no longer exports the unused `lifecycle` column. Older exports
with that column still import; it is discarded. Existing databases drop the
column on upgrade, keeping the VMRs and their provisioning state. The CSV
format change changes schedule fingerprints: take a fresh export after the
upgrade before applying schedule edits based on an older export.

`metadata` is exactly what `EXPORTED_FROM.json` contains. `fingerprint` is the
SHA-256 of the five CSV bodies concatenated in filename order — the metadata
file is not part of it, so writing the fingerprint into the file does not
change it. `source_host` is the server's hostname; `sentinel_version` is the
running build.

**The same database exports byte-identically every time.** Rows are sorted by a
total order, no timestamp appears inside a CSV, and `exported_at` is the only
clock reading in the export. That is what makes a diff against the committed
files trustworthy, and it is what
[`tools/schedule_sync.py`](../tools/schedule_sync.py) compares to decide
whether a server has drifted since its export was taken.

A **GET**, so the bearer token reaches it without a `@bearer_allowed`
mark. The one write underneath it is `series.source_key`
being backfilled for a class that has never been exported: that key is the
identity every later export and every apply match the class by, so it is minted
and kept the first time somebody asks for the files.

**409** if a class points at an external destination that no longer exists —
the response names the class. Re-point or retire it, then export again.

### `POST /api/schedule/apply`

**The other direction: the five CSVs, edited, applied to the running
service** — the online twin of `tools/schedule_sync.py --apply`, with the same
planner and stale check, and no files copied or service stopped. Bearer
allowed (the MCP `apply_schedule` tool calls this).

```jsonc
{ "files": {"classes.csv": "…", "no_school_days.csv": "…", "…": "…"},  // all five
  "base_fingerprint": "<metadata.fingerprint from the export>",  // optional
  "force": false,                                                  // optional
  "dry_run": false }                                               // optional
```

The files are the whole schedule: a class, room, destination, no-school day or
cancellation absent from them is retired or removed. `EXPORTED_FROM.json` may
ride along and is ignored. There is no confirm token.

| Status | Body | Means |
|---|---|---|
| **200** | `{"plan": "…", "counts": {…}, "notes": [], "errors": [], "applied": false}` | `dry_run`, or files identical to the live schedule. Nothing written. |
| **200** | the same with `"applied": true`, `backup`, `files` and `metadata` | Written. `files` + `metadata` are the schedule as it now stands, in the export's shape, for refreshing `schedule/` in the repo. |
| **400** | | `files` is not an object of `{filename: text}`. |
| **409** | `{"description": "…", "stale": true, "live_fingerprint": "…", "diff": "…"}` | `base_fingerprint` no longer matches the live schedule and `force` is not set. Omitting `base_fingerprint` skips the check. Also a plain 409 when the live schedule cannot be exported (as above). |
| **422** | as the dry run, with `errors` and a `description` | A file is missing or does not validate, or a class it would change or retire is on air. Nothing written. |
| **500** | `errors` naming the backup, the first also as `description` | The database write failed and was rolled back; the previous schedule is unchanged and its verified copy is in `backup`. |

Before writing, the database is copied to `backups/schedule_apply_<stamp>/`
with the plan as `apply_report.txt`. Retired rooms' conferences are deleted on
Pexip inline (any refusal lands in `notes`), and a materialize pass is
triggered so new rooms are provisioned and classes rebuilt within seconds.

---

## CSV import

### `GET /api/schedule/import/template`

Authenticated `text/csv` attachment: header row, one filled example, then
— below a blank line — the exact room names to use. Everything from that blank
line down is reference, not data.

`auto_reconnect` is an optional column: `yes`/`no` (also `true`/`false`,
`1`/`0`, `on`/`off`, any case). Blank, or a file that omits the column
entirely, means yes. Anything else is a row error.

#### A class on somebody else's bridge

`destination` and `external_mode` are optional columns, beside `vmr_alias`.
**A file that omits them imports exactly as it always has.**

`destination` names a room from `GET /api/external-destinations` **by name** —
`College SOC 150A`, matched case-insensitively — and is the alternative to
`vmr_alias`: exactly one of the two per row. Both is a row error, neither is
the *"missing required field: vmr_alias"* it has always been, and a name
nobody has registered is a row error naming the nearest match (*"row 3:
unknown external room: 'College SOC 150B'. Did you mean 'College SOC 150A'?"*), the
way a misspelled room name already is. A file whose rows are all external need
not carry a `vmr_alias` column at all; a file carrying neither column is the
same `file_error` as any other missing column.

`external_mode` is `direct` (the default, and what a blank cell means) or
`bridged`, and applies only to a row that has a `destination` — on a row that
names a `vmr_alias` it is a row error rather than a silently ignored cell.
The two modes mean exactly what they mean on `POST /api/schedule/series`.

A `bridged` row needs a real alias, which the exclusive-or above forbids the
file from carrying, so the importer allocates one — from the import band, which
keeps allocated numbers away from the band people type by hand — and registers
it as a managed VMR, exactly as the series endpoint does. Two bridged rows in
one file get different numbers, and neither is a number the database already
holds or a row above it typed. A row *below* it may still type that number by
hand: one alias serving several classes at different times is supported, and at
overlapping times it is the ordinary conflict. The allocated number is reported
back on that row (`"vmr_alias": "700000"` on its `would_create` /
`would_conflict` entry) so a refusal naming it names something findable; a row
whose alias was typed carries no such field, so the report for a file that
predates #291 is unchanged.

Two rows on the same external room at overlapping times **conflict**, and so
does a row against an external class already scheduled: an external room is
exclusive exactly as a VMR alias is (spec §6), and the refusal names the room
the operator picked.

### `POST /api/schedule/import/dry-run`

`multipart/form-data`, field `file`, UTF-8 (BOM tolerated). Validates every row
and **writes nothing**.

```json
{"valid": true,
 "confirm_token": "9f2c…",
 "rows": [{"row": 1, "status": "would_create", "name": "Spanish II", "errors": []},
          {"row": 2, "status": "would_conflict", "name": "Physics",
           "errors": ["Conflict: Rooms Applegate DL Room are already scheduled…"]},
          {"row": 3, "status": "invalid",
           "errors": ["row 3: unknown room: 'Bayview DL Room'. Did you mean 'Applegate DL Room'?"]}]}
```

`confirm_token` (the sha256 of the exact bytes reviewed) is present only when
every row is clean. Conflicts against **rows earlier in the same file** are
detected too, which a database query alone would never see.

A structural problem returns `{"valid": false, "file_error": "Missing required
column(s): participants"}` with no rows.

### `POST /api/schedule/import/commit`

Same multipart body, plus form field `confirm_token`.

**400** if the token is missing or does not match this file — a commit can only
follow a dry-run of that exact content.

Re-validates from scratch; never trusts the dry-run.

**201** `{"valid": true, "rows": [...], "created_series_ids": [7, 8, 9]}`
**409** `{"valid": false, "rows": [...], "description": "…"}` — something
changed in between and nothing was written. Import is all-or-nothing per file. A 409 may instead
carry `file_error` when a bridged row's allocated alias was claimed by
something else between the dry-run's allocation and the commit's claim — that
alias is refused rather than adopted, because adopting it would put the
imported class in another class's conference. Validation, alias claims, series
writes and import bookkeeping share one
transaction. A failed claim or write rolls back every row and alias from that
file. Individual class saves also keep their conflict check, alias claim and
series write together.

Materialization and external provisioning run after the commit. If the
synchronous follow-up raises an unexpected exception,
the response remains **201** with `valid: true`, the committed series IDs, and
`warnings` explaining the incomplete follow-up. Do not reimport that file to
retry provisioning; the schedule has already been saved.
Routine asynchronous provisioning failures remain visible in VMR status and
alerts. A successful schedule save does not establish that remote provisioning
has completed.

---

## DL Junction course-export import

The course database's own export, uploaded as-is. Same dry-run-then-`confirm_token`
contract as the CSV import above; the differences are all in what the export
does not carry.

Its preview includes `outside_participant_expected` and the previous value
when updating a class. Changing the resolved outside-site list recalculates
that flag; an unchanged list preserves the operator's explicit choice.

`Receive Site` / `Enrollment Number` repeat as **pairs** at the end of every row,
a different count per course; all of them are read.

### `POST /api/schedule/import/junction/dry-run`

`multipart/form-data`, field `file`. `?include_proposed=false` hides rows whose
`Time Status` is `proposed`; the default imports both `proposed` and `actual`,
because nearly every row in a real export is proposed.

Rows that are not `Active` + `Interactive Video` (or are hidden by
`include_proposed`) come back as `status: "skipped"` and do not block the file.

```json
{"valid": false,
 "unresolved_sites": ["State University"],
 "rows": [{"row": 1, "status": "would_create", "name": "Algebra 2",
           "vmr_alias": "700000", "time_status": "proposed",
           "start_time": "08:03", "end_time": "08:48",
           "days_of_week": "0,1,2,3,4", "days_from_name": false,
           "participants": ["Applegate DL Room"], "external_sites": [], "errors": []},
          {"row": 2, "status": "needs_site", "name": "Criminal Law M/W",
           "unresolved_sites": ["State University"],
           "errors": ["No codec matches 'State University'. …"]}]}
```

Statuses: `would_create`, `would_update` (this course was imported before —
matched on course name + `Course Year`, rewritten in place on the VMR it
already has), `would_conflict`, `invalid`, `needs_site`, `skipped`.

`days_from_name: false` means M–F was assumed because the course name carried no
day token — always worth a look before committing.

### `POST /api/schedule/import/junction/commit`

Same body plus `confirm_token`, and the same `include_proposed` query parameter
the dry-run was run with.

**201** `{"valid": true, "created_series_ids": [...], "updated_series_ids": [...]}`
**409** `{"valid": false, "rows": [...]}` — nothing was written.

External sites recorded by an import are dialled into the class VMR by Pexip at
the bell, monitored and re-dialled like a room, and shown on the class
board beside the rooms.

### `GET|POST /api/schedule/import/junction/sites`

`GET` accepts a browser session or bearer token and returns **200**:

```json
{"sites": {"example college": {"destination": "12345@zoomcrc.com", "kind": "external"}}}
```

Keys are normalized site keys; each value is the saved destination and kind.
An empty map is `{"sites": {}}`. This read changes nothing. `POST` accepts
browser session plus CSRF or a bearer token and returns **201**
`{"ok": true, "site": "…", "destination": "…", "kind": "…"}`; invalid
input returns **400**.

What to dial for a site the export names that is not one of our codecs. `POST`
takes `{"site": "State University", "destination": "…"}` (or
`{"site": …, "zoom": {"meeting_id": "…", "passcode": "…", "host_key": "…",
"domain": "…"}}`, which builds the CRC URI — `domain` optional, as on
`POST /api/connect`; the answer is frozen into every series the import touches,
so a rewritten host would be a whole term of classes dialling the wrong CRC). A destination that is one of our room names is stored
as that room instead, and a destination that is the **name of a registered
external room** (`GET /api/external-destinations`, matched case-insensitively)
is stored as what that room dials — spec §7's "answer a Partner College host site with a
registered destination instead of typing a Zoom meeting". The string is
resolved as the site is answered, so the answer is a plain destination from
then on: re-registering the room with a corrected address does not reach a
site answered before the correction, and that site is answered again.
A registered room name wins over the free-text reading, since the free-text
branch would store the name itself as a dial string; `{"kind": "vmr"}` in the
body overrides that and means "this site is one of our own rooms", which is
the way to answer with a codec whose name a registry room also carries.
Saved answers persist, so the same college is never
re-typed.

---

## Reports

### `GET /api/reports/<name>`

| Param | Required | Notes |
|---|---|---|
| `from`, `to` | yes | `YYYY-MM-DD`, inclusive. `to` ≥ `from`, span ≤ 400 days |
| `scope` | no | `all` (default), or `school:NAME` / `room:NAME` / `series:ID` |
| `group` | no | `class_delivery` only: `day` (default) \| `week` \| `month` \| `school` \| `series` |
| `format` | no | `json` (default) \| `csv` |

`name` ∈ `class_delivery`, `series_reliability`, `time_to_connect`,
`room_reliability`, `endpoint_uptime`, `usage_minutes`, `errors_and_failures`,
`service_self_report`, `media_quality`, `schedule_inventory`,
`exception_day_impact`. **404** on any other name.

`service_self_report` and `exception_day_impact` ignore `scope` — nothing in
heartbeats, backups, watchdog events or an exception day is tied to a room,
school or series. `exception_day_impact` has one row per no-school day with
`date, district, reason, cancelled, trimmed`: `district` is `All` for an
every-district day, and `trimmed` counts classes that ran without a closed
district's rooms. In `class_delivery`, `totals.cancelled` includes classes a
district closure called off.

Every result has `rows` (the exportable table) and `columns` (ordered keys, and
the CSV header). Some also carry `totals` or `summary`. The JSON form also
carries `generated_at`, which the page shows as its "data as of" line;
`format=csv` returns `text/csv` as an attachment built from `rows` and
`columns` alone, so the page and the spreadsheet cannot disagree and the export
does not grow a column.

**400** on a missing/malformed date, an inverted range, a span over 400 days, an
unknown scope kind, or a bad `format`.

Occurrence timing and per-series reliability read legs by the selected occurrence
IDs, including sessions created before midnight for a class starting after it.
Leg-based report dates use the call session's creation instant in the configured
timezone. Legacy naive creation times retain their recorded date. Connection
records still count when their precise timing is unknown: `time_to_connect`
returns `timing_unknown` separately from `never_completed_the_set`, and excludes
unknown timings from percentiles/on-time percentages. `usage_minutes` counts
connected legs with unknown duration in `delivered_legs_unknown`, including
legacy, malformed and reversed timestamps, without reporting invented minutes.

Occurrence-based reports scope through the series' **current** participants;
leg-based reports scope through `call_legs.school`, frozen at dial time. A room
that changed buildings mid-year keeps its old classes under its old school.

Class delivery, series reliability and time-to-connect report finished
occurrences. `completed` and `missed` are terminal outcomes, including legacy
rows without `ended_at`; `degraded` and `failed` count only with `ended_at`
because those states also describe live classes. Pending, starting, active,
degraded and failed rows without an end marker are excluded from outcome
rates. Class delivery retains the API key `totals.still_to_run` for this set;
the page labels it **pending or unfinished**. Legacy degraded/failed rows
without end evidence remain unfinished, not silently declared ended or
proven still on air. Worst-room counts in series reliability use the same
finished occurrences as its outcome rates.

---

## Zoom meetings

For a reviewed switch of an existing class, use the
[reversible Zoom migration API](zoom_migration.md#api-and-mcp). It journals
creation, requires a second review before changing the schedule, and retains
the prior destination for rollback and uncertain-create recovery.

Create a room-safe Zoom meeting under a teacher's account, and read one back.
Code: `sentinel/zoom_meetings.py`. These are the first two steps of setting up
a Zoom for someone: the response carries the CRC string that
`POST /api/external-destinations` takes next. Nothing in DL Sentinel's own
database is written. Credentials: the `zoom` block
(`docs/configuration.md`, "zoom").

Errors, for both: **400** bad input or a host who cannot host a room meeting,
with the reason; **404** a meeting not on our Zoom account; **429** Zoom's
rate limit, with the retry delay; **502** Zoom refused the request, with
Zoom's code and message; **503** no Zoom credentials (no call was made).

### `POST /api/zoom/meetings`

```jsonc
{ "host_email": "teacher@example.org",  // required: a Licensed, active user
  "topic": "Tech North Studio Room Zoom 2026-11-05", // required, ≤200 chars
  // a one-off, on the host's Zoom calendar at its real time:
  "date": "2026-11-05", "start_time": "08:30", "end_time": "10:00",
  // …or a term-long class instead (no date or times):
  "recurring": true }
```

A one-off is a scheduled meeting (type 2) in the configured `timezone`; the
date may be today but not earlier. `recurring: true` is a recurring meeting
with no fixed time (type 3), whose ID stays valid for 365 days after its last
start, so the Sentinel series stays the only schedule. Sending a date or time
with `recurring` is a 400.

The host is looked up first (`GET /users/{email}`). A user who is not on our
account, is not **Licensed** (Zoom user type 2), or is not active gets a 400
and no meeting: a room cannot join a meeting whose host is unlicensed.

Every create sends these settings, because each one stops a room joining
through the CRC:

| Setting | Sent | Why |
|---|---|---|
| `join_before_host` | `true` | The room gets in before the teacher. |
| `jbh_time` | `0` | Any time before the start, not just the last few minutes. |
| `waiting_room` | `false` | The waiting room parks the codec until someone admits it. |
| `meeting_authentication` | `false` | A room system cannot sign in to Zoom. |
| `encryption_type` | `enhanced_encryption` | End-to-end encryption blocks H.323/SIP. |

**201:**

```jsonc
{ "meeting_id": "81234567890", "topic": "…", "type": 2, "recurring": false,
  "start_local": "2026-11-05 08:30",          // null for a recurring meeting
  "start_time_utc": "2026-11-05T13:30:00Z", "duration": 90,
  "timezone": "America/New_York", "host_email": "teacher@example.org",
  "join_url": "https://zoom.us/j/81234567890?pwd=…",  // for the requester
  "passcode": "Ab12cd",                        // the join passcode
  "h323_password": "445566",                   // the numeric room passcode
  "crc": "81234567890.445566@zoomcrc.com",     // for create_external_destination
  "settings_applied": { "join_before_host": true, "jbh_time": 0,
                        "waiting_room": false, "meeting_authentication": false,
                        "encryption_type": "enhanced_encryption" },
  "warnings": [] }
```

`crc` is built from `h323_password`, never `passcode` (which may be
alphanumeric), and round-tripped through the same parser the external
destination registry uses. `settings_applied` is what Zoom actually set: an
account or group lock wins over the request without an error, so each
difference becomes a warning naming the setting and what it does to a room.
A meeting with a passcode but no `h323_password` warns too. Warnings never
fail the create; the meeting exists by then. Zoom's `start_url`, which starts
the meeting as its host, is never returned. The event log records
`Zoom: created meeting <id> for <host>`.

### `GET /api/zoom/meetings/<meeting_id>`

Any meeting on our Zoom account, in the same shape, warnings included: a check
before a class is pointed at it, or an audit of one made by hand. The meeting
ID may carry spaces or dashes. **400** for one that is not 8–12 digits.

---

## Tutoring

The Tutoring tab's own API, served by the blueprint in
`sentinel/tutoring/routes.py`. It reads and writes only the `tutoring_`
tables: nothing here touches a series, occurrence, room, exception day or
alert. Same authentication as everything else; bearer may read and use the
import pair, removing a week is session-only.

Times: `date`, `start_time` and `end_time` are the local wall clock the CSV
was written in; every `*_utc` field is an aware UTC instant;
`actual_start`/`actual_end` (and a segment's `joined`/`left`) are those
instants as local `HH:MM`, converted server-side.

### `GET /api/tutoring/sessions`

Query: `date=YYYY-MM-DD` (one day) **or** `week=YYYY-MM-DD` (any date in the
week; normalised to its Monday); neither is the current week in the
configured zone. Both is **400**, as is a malformed date. `status=` narrows to
one or more comma-separated states (`scheduled`, `waiting`, `live`,
`completed`, `late_start`, `not_started`, `unknown`); an unknown state is
**400** naming the valid ones. `variance=` narrows to sessions
carrying at least one of the comma-separated variance codes (`no_meeting`,
`late_start`, `early_end`, `short_together`), or `any` for every session with
at least one flag; an unknown code is **400** naming the valid ones. With
both, a session must match both.

```json
{"generated_at": "2026-10-05T14:12:03.512",
 "from": "2026-10-05", "to": "2026-10-11", "week_start": "2026-10-05",
 "today": "2026-10-05", "status_filter": null, "variance_filter": null,
 "states": ["scheduled", "waiting", "live", "completed", "late_start",
            "not_started", "unknown"],
 "variances": ["no_meeting", "late_start", "early_end", "short_together"],
 "monitor": {"zoom_configured": false, "reason": "Zoom API not configured",
             "enabled": true, "running": true,
             "last_tick_at": "2026-10-05T18:11:00+00:00",
             "last_error": null, "last_error_at": null, "backoff_until": null,
             "poll_interval_sec": 90, "late_start_grace_min": 5,
             "early_end_grace_min": 5, "min_together_pct": 75},
 "sessions": [
   {"id": 3, "week_start": "2026-10-05", "date": "2026-10-05",
    "day": "Monday", "start_time": "18:00", "end_time": "19:15",
    "starts_at_utc": "2026-10-05T22:00:00+00:00",
    "ends_at_utc": "2026-10-05T23:15:00+00:00",
    "course": "Math", "district": "Southwood", "tutor_name": "A. Tutor",
    "tutor_email": "atutor@example.org", "meeting_id": "2125550123",
    "state": "late_start", "state_detail": null, "final": true,
    "actual_start": "18:07", "actual_end": "19:06",
    "actual_start_utc": "2026-10-05T22:07:00+00:00",
    "actual_end_utc": "2026-10-05T23:06:00+00:00",
    "start_delay_min": 7, "late": true,
    "participants_now": 0, "peak_participants": 3,
    "distinct_participants": 3,
    "scheduled_min": 75, "end_early_min": 9,
    "together_sec": 2400, "together_min": 40, "together_pct": 53,
    "variances": [
      {"code": "late_start", "label": "Late start", "minutes": 7,
       "text": "Started 7 min late"},
      {"code": "early_end", "label": "Ended early", "minutes": 9,
       "text": "Ended 9 min early"},
      {"code": "short_together", "label": "Limited time together",
       "minutes": 40, "pct": 53,
       "text": "2+ people together 40 of 75 min (53%)"}],
    "last_polled_at": "2026-10-05T23:05:30+00:00",
    "finalized_at": "2026-10-05T23:31:00+00:00"}]}
```

`start_delay_min` is signed and rounded towards zero (negative: the meeting
was already running at the scheduled start, typical on a shared personal
meeting ID). `late` is the server's verdict against
`tutoring.late_start_grace_min`. `final` is true once the monitor has
finalised the session and will not poll it again. `district` is the
student's school district from the CSV's District row, `""` when the sheet
gave none; the tab names a session `"Math - Southwood"` from it. Counts are
`null` until something has been observed. `generated_at` is naive local time, like the
other polled payloads.

**Variances** — where the meeting departed from the schedule. The
server decides them, at request time; the tab and the MCP tool only show
them. Flags, not states: a session can carry several, in the order below,
and `state` is unaffected. They never raise an alert.

| `code` | `label` | When | `minutes` | `text` |
|---|---|---|---|---|
| `no_meeting` | No meeting | `state` is `not_started`. Excludes the other three. | `null` | "No Zoom meeting during the session"; "No meeting yet" while the session's window is still open |
| `late_start` | Late start | The start was more than `late_start_grace_min` after the scheduled start — `late`, exactly, so it shows on a `live` session too. | delay | "Started 7 min late" |
| `early_end` | Ended early | The meeting's end is known, the session is not `live`, and it ended more than `early_end_grace_min` before the scheduled end. | minutes early | "Ended 9 min early" |
| `short_together` | Limited time together | The session is over (`final`, or past its end), the meeting ran, `together_sec` is known, and it is under `min_together_pct` of the scheduled length. Off when that is 0. Carries `pct` (= `together_pct`). | `together_min` | "2+ people together 40 of 75 min (53%)"; at 0 s "Never two people in the meeting at once" |

`scheduled`, `waiting` and `unknown` sessions carry **no** flags, whatever
their figures: "Zoom could not say" is not a variance. While Zoom is not
configured every session past its start is `unknown`, so an empty
`variances` everywhere means *no Zoom data*, not *all clear*.

The figures every session carries, flagged or not: `scheduled_min` (the
scheduled length); `end_early_min` (`int((end − actual_end)/60)` when the
meeting's end is known and the session is not live, else `null`; zero or
negative when it ran to the end or past it); `together_sec` (seconds inside
the window with at least two distinct people in the meeting at once, `null`
until measured), `together_min` (its whole minutes) and `together_pct`
(percentage of the scheduled length rounded towards zero, clamped 0–100; on a live
session it is "so far"). Minutes round towards zero throughout.

Precision: live, `actual_end` is the first poll that found the meeting gone
(late by up to `poll_interval_sec`), and `together_sec` covers the current
meeting instance up to the last poll — a meeting restarted mid-session
under-counts until the report. Zoom's report, once read, replaces both. A
meeting still running at the scheduled end has no `actual_end` until the
report, which reads as "ran to the end", never "ended early".

### `GET /api/tutoring/sessions/<id>`

One session, as above (variances and figures included), plus `monitor` and
`segments`:

```json
"segments": [{"joined_at_utc": "2026-10-05T22:08:00+00:00",
              "left_at_utc": "2026-10-05T22:40:00+00:00",
              "joined": "18:08", "left": "18:40"}]
```

Segments are anonymous by construction — the table has no other columns — and
already clipped to the session's window. `left_at_utc` is `null` for someone
still in a live meeting. **404** for an unknown id.

### `GET /api/tutoring/weeks`

`{"weeks": [{"week_start": "2026-10-05", "sessions": 15, "first_date":
"2026-10-05", "last_date": "2026-10-08", "imported_at":
"2026-10-05T09:12:44.120931"}]}` — every imported week.

### `DELETE /api/tutoring/weeks/<week_start>`

Session + CSRF only. Removes the week (any date in it names it) with every
observation and segment. **200** `{"ok": true, "week_start": "2026-10-05",
"removed": 15}`; **404** when the week has no sessions; **400** for a malformed
date. Re-importing the file brings the schedule back, not the observations.

### `POST /api/tutoring/import/dry-run`

`multipart/form-data`, field `file`, UTF-8 (BOM and CRLF tolerated). The
format is in `docs/how_to_use.md` §5b. **Writes nothing.**

```json
{"valid": true, "confirm_token": "9f2c…",
 "errors": [], "warnings": [{"row": 2, "message": "Row 2: 'Math': the day cells add up to 3.50 h but Total says 3.75 h"}],
 "weeks": [{"week_start": "2026-10-05", "added": 1, "kept": 13, "removed": 2}],
 "courses": [{"row": 2, "week_start": "2026-10-05", "course": "Math",
              "district": "Southwood", "tutor_name": "A. Tutor", "meeting_id": "2125550123",
              "sessions": 3, "scheduled_hours": 3.75, "total_hours": 3.75,
              "first_date": "2026-10-05", "last_date": "2026-10-07",
              "pattern": [{"day": "Monday", "start_time": "18:00",
                           "end_time": "19:15", "source": "6:00-7:15",
                           "rule": "pm_rule"}]}],
 "session_count": 3, "first_date": "2026-10-05", "last_date": "2026-10-07",
 "sessions": [{"week_start": "2026-10-05", "date": "2026-10-05",
               "day": "Monday", "start_time": "18:00", "end_time": "19:15",
               "course": "Math", "district": "Southwood",
               "tutor_name": "A. Tutor",
               "tutor_email": "atutor@example.org",
               "meeting_id": "2125550123", "row": 2,
               "source": "6:00-7:15", "rule": "pm_rule"}]}
```

`source` is the range as written and `rule` how its AM/PM was decided
(`am_rule`, `pm_rule`, `explicit`, `24h`). `weeks` says, per week in the file,
how many sessions a commit would add, keep (matched on date, start, end,
course and meeting ID — their observations survive) and remove. Errors and
warnings carry the 1-based row number; a file-wide one has `"row": null`.
`confirm_token` (the sha256 of the exact text reviewed) is present only when
the file is valid. **400** when no file is uploaded or it is not UTF-8.

Form field `summary` (`1`/`true`) leaves `sessions` out — a date-range file
(`start,TO,end` headers, §5b) expands to thousands — and the per-course
`pattern` (the block's week, resolved) stands in for it. A course under a
date-range header also carries `from` and `to` as written; its `sessions`,
`first_date` and `last_date` count what the range expands to from the
current week on. `weeks` then includes every week a range spans, a week left
empty by `Days Off` among them (a commit empties it).

### `POST /api/tutoring/import/commit`

Same multipart body plus form field `confirm_token`. **400** if the token is
missing or does not match this file, or if the file does not parse (the body
is then the dry-run's report, without the session list, plus a
`description`). **201** `{"ok": true, "valid": true, "weeks":
[{"week_start": "2026-10-05", "added": 1, "kept": 13, "removed": 2}],
"sessions": 15, "warnings": [...]}`. The file's weeks become exactly the
file's sessions, in one transaction; weeks it does not mention are untouched.
The monitor ticks straight after, so the new sessions show their states at
once.

---

## Closings watcher

Served by `sentinel/closings/routes.py`. Shadow only: these endpoints write
only the `closing_` tables, never the schedule. Bearer may read and may call
`fetch-now` and `POST truth`. Times are local `YYYY-MM-DD HH:MM` unless a
field ends `_utc`.

### `GET /api/closings/health`

`{mode, running, last_pass_at, last_pass, next_pass_at, sources_ok,
sources_total, sources: [{source, label, kind, parser, url, last_fetch_at,
last_parse_state, last_entry_count, last_http_status, last_elapsed_ms,
last_success_at, consecutive_failures, last_error_at, last_error_class,
last_error, last_change_at, headers, directory_missing?}]}`. `kind` is
`decision`, `context` (NWS) or `confirmation` (ParentSquare).
`last_parse_state` is `ok_empty`, `ok_entries`, `unparsed_active`,
`parse_error` or `fetch_error`. For a Metro TV page, `directory_missing` lists
our names its directory no longer shows; it is null with a
`directory_note` when the page shows no directory (closings active, or the
storm-day "no active closings or delays in <County> to report" wording).

### `POST /api/closings/fetch-now`

Runs one pass over every source and answers when it finishes (tens of
seconds): the health body plus `pass` (`{sources, ok, failed,
new_sightings, gone_sightings, decisions_changed}`). 409 when
`closings.mode` is off.

### `GET /api/closings/sightings`

Query: `date` (applies-to date), `district`, `source`, `include_unmatched`
(`1` to include names that are not ours), `limit` (default 500).
`{sightings: [{id, source, source_label, raw_name, raw_status, raw_expires,
first_seen, last_seen, gone_at, seen_count, district, match_kind, status,
delay_hours, at_time, scope, qualifiers, provisional, applies_date,
date_basis, date_conflict, verdict, verdict_reason}]}`. `verdict` is
`would_close`, `would_delay`, `would_dismiss_early`, `review` or `ignore`.

### `GET /api/closings/decisions`

Query: `from` (default today). The current verdict per district and date:
`{decisions: [{id, district, date, verdict, verdict_words, until_time,
to_enter, decided_at, before_deadline, sighting_ids, impact: {cancelled,
trimmed, listed}}]}`. A verdict whose listings all disappeared is
`withdrawn`. `to_enter` is the no-school day to enter by hand for the
verdict (for `would_delay`, with the exact `until`), or null.

### `GET /api/closings/timeline`

Query: `date` (default today). `{date, deadline, window, districts:
[{district, first_seen_by_source, sightings, decisions, actual, truth}],
exception_day, cancellations, near_misses, source_gaps}`.

### `GET /api/closings/fetches/<id>`

One fetch's metadata and its raw `body` as text.

### `GET|POST /api/closings/truth`

`GET ?date=` lists the recorded truth. `POST {date, district, decision,
detail?, heard_at?, heard_from?}` records what a district actually decided;
`district` must be a closable district and `decision` one of `open`,
`closed`, `delayed`, `early_dismissal`, `remote`. 201 with the row.

## Agent-driven upgrades

Signed with `web.deploy_token`, never a session or the API bearer token;
all five are 404 while no deploy token is configured. Each request carries
`X-Sentinel-Deploy: v1 ts=<unix> nonce=<32 hex> sig=<hex>`, where `sig` is
HMAC-SHA256 over `METHOD\nPATH\nts\nnonce\nsha256(body)`
(`sentinel/upgrade/signing.py`). Refused (401) when more than 300 s from
the server's clock, when the nonce was used in the last 10 minutes, or when
the signature is wrong; 403 from an address not in `web.deploy_from`. The
laptop client is `sentinel/upgrade/client.py`. Runbook §23.

### `POST /api/admin/upgrade/stage`

Multipart: `manifest` (JSON `{version, commit, built_at, dirty, sha256,
size}`), `package` (the release zip), `config_values` (JSON, the values the
release's config patches take from the laptop), optional
`allow_downgrade=true`. Checks the hash and size, zip safety (no absolute
paths, `..`, symlinks, entries outside `DLSentinel-Windows/`, or more than
300 MB expanded) and that `build_info.json` matches the manifest; refuses
a version not newer than the running one unless `allow_downgrade`. Then
extracts to `staging/<version>-<commit>/`, plans the code swap, applies
the pending config patches to a copy of the live config and runs the
package's `--check-config` on it. Writes nothing outside `staging/`.
Returns `{token, expires_at (30 min, one use), from, to, plan: {replace,
preserve, stale}, config_diff (secrets masked), patches, check_config: {ok,
errors, new_warnings}, window: {open, reason, next_open}, disk:
{free_bytes, needed_bytes}, flags: [{code, text}], release_checks,
staging_dir}`. 400 `{description, flag}` when refused (`hash_mismatch`,
`bad_manifest`, `bad_package`, `unsafe_zip`, `downgrade`).

### `POST /api/admin/upgrade/apply`

`{token, allow_outside_window?, simulate_health_failure?,
allow_test_failure?}`. Re-checks the window, both scheduled tasks, disk,
any running fleet job and any upgrade in progress (409 naming each), then
writes `staging/current_request.json` and `.cmd` and starts the "DL
Sentinel Updater" task. 202 `{upgrade_id, accepted}`. The drill flag takes
effect only with `allow_test_failure`.

### `GET /api/admin/upgrade/status`

`{build, journal, log_tail}`: the running build, the newest upgrade or
restore journal (`state` is `running`, `succeeded`, `rolled_back`,
`failed_down` or `refused`; `steps` with status and detail) and the last
200 lines of its updater log. Readable on either version of the code.

### `GET /api/admin/upgrade/backups`

`{keep_versions, backups: [{id, created, version, complete, has_db, bytes,
kept}]}`, newest first. `version` is the version the backup holds.

### `POST /api/admin/upgrade/rollback`

`{backup_id, allow_outside_window?}`: restore that complete upgrade backup
(code, config, DB) through the same updater task, with the same window
rules. 202 `{upgrade_id, accepted}`; 404 for an unknown or incomplete
backup.

## Hooks

There are none. `POST /api/hooks/pexip` and `POST /api/hooks/codec` used to
exist as stubs returning `{"ok": true}` — worse than absent, because an event
sink pointed at them would report success and deliver nothing. Event-driven
verification is deferred by decision; polling remains the source of truth. When
it is implemented, protect it with the same session and CSRF policy from the
first commit.

---

## What is *not* an endpoint

Asked about often enough to list:

- **No direct config editor.** `POST /api/reload` applies a file edited on
  disk; `POST /api/device/<name>/monitor` is the only endpoint that changes
  `sentinel_config.json` itself.
- **No way to trigger a backup, a rollup, or a materialization** on demand.
- **No per-user roles or data.** The placeholder has one shared login.
