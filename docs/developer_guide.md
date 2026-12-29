# Developer guide

For someone changing this code. Assumes you have read `docs/one_pager.md` for
what the product is.

**Deployment reality shapes everything here:** one Windows host, run by school
district technology staff, not developers. No build step, no container, no
broker, no cloud dependency, no service beyond the codecs and the Pexip
Management Node. A change that needs `npm`, Docker, or a second process is almost
certainly the wrong change.

---

## Running it

Use a source download for development. Follow the root README for platform-specific setup. The commands below assume an activated Python 3.11 or 3.12 virtual environment in the source root.

    python -m pip install --require-hashes -r requirements-dev.lock
    python tools/sandbox_server.py --port 8088

Open http://127.0.0.1:8088 and use the temporary credentials on the console.
The sandbox creates a separate database and bypasses hardware operations.
Its sample data is an invented school day laid out around the clock at start-up
(`tools/sandbox_showcase.py`); starting it with `TZ` set to another zone moves
that day with it. Use --no-demo to omit the sample data or --no-zoom to omit
the fake integration.

A real service polls devices, places calls and can reconcile meeting rooms as
soon as it starts. The checkout guard refuses a normal launch only when `.git` is present. An extracted source ZIP lacks this protection. A supervised
hardware test requires --allow-source-checkout, a separate --config and a
separate --db. Use isolated equipment and a maintenance window.

## Tests

Use an isolated Python 3.11 or 3.12 environment and install
`python -m pip install --require-hashes -r requirements-dev.lock`. Runtime
installs use `requirements.txt`, which repeats the hash-enforced
`requirements.lock` in full, so dependency scanners that read only `*.txt`
files see every pin. CI and the Windows packager use these same locks.
`pyproject.toml` holds the existing lint rules and 88% combined coverage
floor; `ruff check sentinel dl_sentinel.py tests tools` uses that policy.

Runtime pins live in `requirements.in`, development pins in
`requirements-dev.in`. Update them deliberately, then use pip-tools 7.5.3
in an isolated environment to regenerate both locks:

```bash
pip-compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host -o requirements.lock requirements.in
pip-compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host -o requirements-dev.lock requirements-dev.in
```

Then copy the pins and hashes of `requirements.lock` (everything after its
header comment) into `requirements.txt` below its own header;
`tests/test_pyproject.py` fails until the two agree.

Review all pins and hashes and run the Python 3.11/3.12 and Windows checks.
Windows-only dependencies are explicit in the input, since the packaging
host can run Linux or macOS. A lock is not a claim that dependencies can
never need security updates.

Each Windows package carries `runtime_inventory.json`: the pinned embedded
Python archive hash, exact wheel versions/hashes, lock hash, and the extracted
runtime file hashes. Packaging verifies the complete wheel set before
extracting it and rejects missing, extra, mismatched or unsafe wheels.
`python tools/runtime_inventory.py <package directory>` verifies those bytes.
Recognized `__pycache__/*.pyc` files with a present corresponding source are
excluded because normal interpreter use creates them. Sourceless bytecode,
orphan caches and other added files are checked and refused. This verifies
the shipped source/runtime inventory, not the contents of generated caches;
it does not establish integrity against a local attacker who can rewrite
bytecode caches or the inventory itself.
The Windows harness runs that command with the **embedded** interpreter
before first start, after upgrade and after rollback, and records its Python
and Expat versions in `runtime_checks.txt`. Adversarial XML and ordinary codec
parser fixtures run there too. This tests the shipped parser rather than
assuming the build host's Expat is equivalent. The inventory is build evidence,
not an independent signature; package provenance still uses the reviewed
release manifest/deploy boundary. Build timestamps and commit identity remain
intentional, so whole ZIP byte identity is not promised.

```bash
python -m unittest discover -s tests -v      # what CI runs
python -m unittest discover -s tests -p test_scheduler.py -v  # one module
```

Tests use stdlib `unittest.TestCase`; install `requirements.txt` and keep
Node on PATH for the JavaScript tests. Fixtures use in-memory or temporary
databases and fake network clients; they never use `sentinel_history.db`.

CI (`.github/workflows/ci.yml`) runs Ruff and the serial Python 3.12 suite
under branch coverage with an 88% production-code floor, on the GitHub-hosted
runner with Node 22 installed by the job for the browser-code tests (check
`lint-coverage`). Two Python 3.11 legs, Ubuntu and Windows, byte-compile the sources and run the same tests
under pytest with four xdist workers. Pytest is a CI runner dependency;
local unittest runs need neither pytest nor xdist. CI does not type-check or
run browser automation.

**Upgrade E2E** (`.github/workflows/upgrade-e2e.yml`, check `upgrade-e2e`)
runs the real upgrade path on a GitHub-hosted Windows runner,
because the unit tests drive the updater with a fake `System` and the
2026-12-03 stop race only showed with real Windows process timing.
`tools/ci_upgrade_e2e.py` builds packages from throwaway local
commits (A as is, B/C/D with raised patch versions, the fleet config
removed), installs A in `C:\DLS-ci` with the shipped
`INSTALL_BOOT_TASK.bat` and `INSTALL_UPDATER_TASK.bat` (pointed at that
folder and a free port, stopped before the reboot test), replaces its
config with a sandbox one (one TEST-NET device, no Pexip, no Zoom) and
checks it before the first start. It then upgrades A to B with
`DeployClient` over the HTTP API and expects `succeeded`, the steps in
order, a real stop and the backup timings, then runs the drill B to C
(`simulate_health_failure`) and expects `rolled_back` with B healthy and
the database kept. Candidate D pauses after its file swap; the harness kills
the real updater, recovers B and verifies health, preserved evidence and
temporary-secret cleanup. It also verifies the STOP identity boundary and
UTF-8 log mirror with real processes. The hosted workflow tests the current build with synthetic data.
The optional legacy drill is described in the upgrade boundaries guide.

### Release checks

Keep all operator data outside source control. Run the public-tree check on
a fresh export, optionally with a separate local reference. See CONTRIBUTING.md.
The manual workflow builds and verifies only. Tags do not upload archives.

## Architecture

One process, one SQLite file, seven Jinja pages on one base template, one
stylesheet and ten static ES modules. No ORM, no migrations framework, no frontend build.

```
dl_sentinel.py → sentinel/app.py  (argparse, builds SentinelService, runs waitress)
                        │
                        ▼
                 SentinelService ─── owns _latest (fleet snapshot) and _log (ring)
                   │  │  │  │
     ┌─────────────┘  │  │  └──────────────┐
     ▼                ▼  ▼                 ▼
  Poller       SchedulerThread       MaintenanceThread     Orchestrator
   │  │              │                     │                 │   │
   │  └─ StatusEngine│                     ├─ RollupJob      │   ├─ CodecClient
   │                 └─ Materializer       ├─ DB.backup_to   │   └─ PexipClient
   │                                       └─ digests        │
   └───────────────────────── DB (one connection, one RLock) ┘
                                    ▲
                              web/ (Flask blueprints, authenticated reads/
                                    writes against the service + DB)
```

| Module | Job |
|---|---|
| `app.py` | Runtime entry point: argparse → `SentinelService` → Waitress |
| `service.py` | Composition root; fleet snapshot/log, pause/resume, dial-direction override, room projections; thin wrappers over `board`, `config_reload` and `health` |
| `board.py` | The live class board as a pure projection: (db, config, the orchestrator's session snapshot, the poller's fleet snapshot) → the `/api/board` dict, readiness and suggested actions included |
| `config_reload.py` | `reload_config(service)`: re-read the config file into the running service under its locks, keeping per-device state by name, and rewire what a changed setting needs |
| `health.py` | `/healthz`'s self-report: thread heartbeats against their cadence, and backup age |
| `poller.py`, `status.py`, `codec.py` | Concurrent codec reads; parse status, transitions, registration, call and asset detail |
| `codec_config.py`, `crestron.py` | Reusable codec snapshot/AutoAnswer and Crestron CTP probe services |
| `codec_fixes.py`, `pexip_actions.py` | Typed prepare/apply writes (ListenPort, HttpFeedback, reboot, participant hangup) with stale-plan refusal, backup and verification |
| `orchestrator.py` | Call-session/leg state machines; dial, exact Pexip verification, recovery and tracked workers |
| `stacked.py` | Stacked calls: the bell guard before a room is dialled and the two-pass in-class detector on the codec's call list; observe-only, per-leg state kept here, under the orchestrator's lock |
| `pexip.py` | Management Node REST; shared all-page list retrieval, exact participant identity, VMRs, dial-out and quality |
| `pexip_report.py` | Read-only routing inventory, destination prediction and bounded live-participant observation |
| `pexip_capture.py` | Read-only end-to-end Pexip live/history capture |
| `pexip_smoke.py`, `pexip_schema_baseline.py` | Pexip smoke check for upgrades: versions, schemas against the committed 30.1 baseline and the bodies Sentinel sends, forced pagination, managed VMRs, registrations; optional temporary-VMR write and dial test |
| `jobs.py` | One-at-a-time process-local agent jobs and latest-20 completion history |
| `http.py` | One outbound HTTP exchange (`call`), shared by the Pexip, codec, Zoom and MCP clients; retry and fallback policy stays with each caller |
| `periodic.py` | `PeriodicThread`, the start/stop/wake lifecycle the poller, scheduler, maintenance and tutoring loops share |
| `zoom.py` | Zoom Server-to-Server OAuth client: token cache, one refresh on a 401, pagination and the not-found/rate-limited errors |
| `mcp_adapter.py` | Laptop stdio MCP protocol and typed HTTP-tool dispatch |
| `scheduler.py` | The 10-second occurrence lifecycle |
| `materialize.py`, `conflicts.py` | Series expansion/VMR sync and the shared schedule conflict authority |
| `closures.py` | District closures: the pure two-sites rule (`closure_plan`), the closable district list and the preview (`preview_day` reads what a no-school day would cancel or trim); see [Occurrence](#occurrence) |
| `teardown.py`, `extend.py` | Single occurrence teardown implementation and bounded live extension |
| `db.py` | The one SQLite connection behind one `RLock`: schema migrations, `locked()` and `register_schema` for other modules' tables, and the service's own settings, heartbeats and backups |
| `stores/` | The SQL, one thin class per domain over `DB`, reached as `db.fleet` (polls, events, last seen, dial-out probes, daily rollup), `db.schedule` (series, occurrences, VMRs, external destinations, no-school days, closures, cancellations), `db.calls` (call sessions and legs) and `db.alerts` (in-app alerts) |
| `reports.py`, `rollup.py`, `digests.py` | Eleven report queries, nightly aggregates and printable digest files |
| `maintenance.py` | Nightly `VACUUM INTO` backup, rollup, retention, paused-room recheck, and the weekly/monthly report triggers |
| `alerter.py` | Inline durable in-app alert emission, transition auto-resolution, and the level-triggered re-raise for acked-but-still-failing devices; no sender thread |
| `web/` | Flask routes, one blueprint per area: `fleet` (dashboard, room, status, alerts, connect, reload, dial direction, `/healthz`), `board`, `schedule` (series, occurrences, no-school days, export/apply), `destinations` (VMRs, layouts, external rooms), `imports`, `agent` (the typed fleet broker), `reports`, `nav` (the tab list and the tab badges' `/api/nav`), `zoom` (Zoom meeting create/read, #372); `common` and `fields` hold the request-body checks and the CSV upload/confirm-token helpers. Routes validate the request and call the domain module (`series`, `schedule_apply`, `closures`, `db`, `zoom_meetings`); `create_app` only configures Flask and registers them |
| `series.py` | Saving one class series from the API: the conflict check, the bridged-alias claim and the write |
| `auth.py` | Roles, the login/logout blueprint, the default-deny gate (session + CSRF, or the stateless bearer) and the `@bearer_allowed` mark a view needs before the token may write to it |
| `readiness.py`, `dialout_probe.py` | Tri-state readiness/action guidance and operator-initiated live dial evidence |
| `drift.py` | Codec snapshot comparison, device-swap detection and drift alerts |
| `codec_history/` | Codec config history: `store` (the `codec_config_versions` and `codec_config_rooms` tables), `history` (loads the shipped `codec_configs/` as each room's baseline, records reads, the Configs rows, diffs, downloads), `nightly` (the 18:00 read and its retries, queued from the maintenance thread onto the agent job runner). Read-only towards codecs; the page is `web/configs.py` |
| `csv_import.py`, `junction_import.py` | All-or-nothing schedule import, dry-run and shared validation |
| `validate.py` | The field checks (date, time, days, flag, yes/no, alias, PIN, length) shared by the JSON API, the three schedule importers and tutoring; each raises `ValueError` with the operator's message, and `cell` turns that into a `row N: ...` error |
| `schedule_files.py` | The golden schedule's file format: the five column tuples, the `class_key` slug, CSV read/write and the fingerprint. Pure; imports nothing from `db` |
| `schedule_export.py` | Database → the five CSVs plus `EXPORTED_FROM.json`, byte-stable, backfilling `series.source_key`; also the zip the export route returns |
| `schedule_apply.py` | The five CSVs → a validated plan (create/update/reactivate/retire per file) and the write that applies it, neither touching Pexip; plus `apply_online`, the running server's path (stale check, backup, apply, then retired rooms deleted from Pexip) |
| `tools/schedule_sync.py` | The offline operator CLI over those two: `--export`, `--diff`, plan, `--apply`. Runs against the install's own database with the service stopped; refuses on fingerprint drift unless `--force`. The normal path is its online twin, `POST /api/schedule/apply` (`schedule_apply.apply_online`; MCP `apply_schedule`), which also deletes retired rooms on Pexip |
| `destinations.py`, `timeutil.py`, `constants.py` | Destination classification, DST-safe time conversion and shared policy constants |
| `zoom_meetings.py` | Zoom meeting scheduling: the create request, the room-safe settings and their check, the CRC string, the licensed-host gate. Writes through `zoom.py`'s client `request`, with the `zoom` block's credentials |
| `tutoring/` | The tutoring monitor, a self-contained package: `schedule_csv` (the CSV parser and the AM/PM rule), `store` (its own `tutoring_` tables), `zoom` (S2S OAuth client and the data-minimisation boundary), `monitor` (the thread and state machine), `routes` (the blueprint). Reads no DL table and raises no alert; see [how_to_use.md §5b](how_to_use.md#5b-tutoring--the-zoom-tutoring-sessions) and its `__init__` docstring |

---

## Threading model

**This is the part to understand before changing anything.**

| Thread | Started by | Cadence | Owns | Locks it takes |
|---|---|---|---|---|
| `SentinelPoller` | `Poller.start` | `poll_interval_sec` ±10 % | the cycle loop | none directly |
| `SentinelWorker-N` ×4 | `Poller._loop`'s pool | per device per cycle | one device's whole pipeline | `DB._lock`, `SentinelService._state_lock` |
| `SchedulerThread` | `service.start` if `scheduling_enabled` | 10 s | occurrence lifecycle, materialization, **quality sampling** | `DB._lock`, `Orchestrator._lock` |
| `SentinelMaintenance` | `service.start` | 300 s | backup, rollup, pruning, weekly/monthly reports | `DB._lock` |
| `SentinelConnect-N` | `connect_now` | per session | dialling every leg (via a nested pool) | `Orchestrator._lock`, `DB._lock` |
| `SentinelMonitor-N` | `monitor_session` | per pass | drop detection and re-dial | same |
| `SentinelDisc-N` / `SentinelRedial-N` | `disconnect` / `redial_leg` | per action | teardown / manual re-dial | same |
| `sentinel-agent-*` | `JobManager.start` | at most one at a time | one named agent fleet read/prepare/apply | operation-specific; never queued |
| `SentinelTutoring` | `service.start` if `tutoring.enabled` | `tutoring.poll_interval_sec` (90 s), or at once on `wake()` after an import | the tutoring sessions' observed state; the only thread that calls Zoom. Its pass marker is `last_tick_at` in `/api/tutoring/sessions`' `monitor`, deliberately not a `/healthz` component: that endpoint's contract is the threads that dial classes | `DB._lock` (through `TutoringStore`) |
| waitress worker ×4 | `run_server` | per request | HTTP | `DB._lock`, `_state_lock`, sometimes `Orchestrator._lock` |

`SentinelPoller`, `SchedulerThread`, `SentinelMaintenance` and
`SentinelTutoring` share one lifecycle, `periodic.PeriodicThread`: `tick()`
then a wait of `interval` that `wake()` or `stop()` cuts short. `start()` and
`stop()` share a lock, and a stop that times out keeps the handle, so a
restart never runs a second loop beside a stuck one.

Service start and stop share `_lifecycle_lock`. Stop closes admission to
new call operations and fleet jobs before stopping the scheduler and other
producers, then drains their existing workers and synchronous requests.
An admitted End-class request remains tracked through its final occurrence
write; nested cleanup may finish after admission closes. A timed-out stop returns
false and keeps admission closed. A later start refuses while any old loop
or worker remains alive; after they drain it reclaims the interrupted call
state before restarting monitoring. This does not hang up healthy calls
merely because the service is stopping.

A failed start uses the same shutdown path to stop producers that already
started, closes admission, and leaves a later start retryable after drain.
Shutdown attempts every owner even if an earlier stop raises.

Each session admits only one monitor pass at a time, including a pass waiting
behind recovery. Failed thread construction/start releases its admission
slot and records the failure. Fleet jobs also release their singleton slot
after an abnormal worker exit while preserving that failed outcome.

Room command leases serialize codec dials, adoption and verified cleanup for
one room without holding the orchestrator's global lock during network calls.
Cleanup refuses a busy room or a newer persisted owner whose call identity is
still unknown. A late dial response atomically retains its ID and cleanup-only
session state before retrying hangup; the ended occurrence is not revived.

### The four locks

**`DB._lock` (`RLock`)** — every public method on `DB` and on its stores
(`stores/`) takes it for its full duration; code outside them takes it
through `db.locked()`. `sqlite3` connections are not safe for concurrent use from multiple
threads even with `check_same_thread=False`. Standalone store writes call `db.commit()`. `with db.transaction():` holds
the connection lock and owns the commit or rollback across nested store calls;
inner transactions use savepoints. Never call `conn.commit()` from a store or
perform network work in a transaction. `register_schema()` and `backup_to()`
refuse an active owned transaction. Ordinary writes are short, so contention is negligible — with two exceptions
worth knowing: `legs_in_range` over a long range, and `daily_room_stats_range`,
both of which can scan.

`backup_to` deliberately runs `VACUUM INTO` on a **second connection** outside
the lock, so the copy does not stall the poller. That is correct for in-process
contention and is exactly what creates *cross-connection* SQLite contention —
see the trap below.

**`SentinelService._state_lock` (`Lock`)** — guards `_latest` (the fleet
snapshot dict) and `_log` (the ring buffer). Held briefly; never held across I/O.

**`SentinelService._config_write_lock` (`Lock`)** — serialises the
read-modify-write of `sentinel_config.json` when a device is paused or
resumed, and a reload's swap of the device list, so two toggles cannot lose
each other's flag. It is held across that file I/O, which is why it is not
`_state_lock`: take it first and `_state_lock` inside it, never the other way.

**`Orchestrator._lock` (`RLock`)** — guards `_sessions` and every mutation of a
`Session` or `Leg`. A leg's row is written while the lock is held, so the
database sees leg changes in the order they were made. A local SQLite write
takes milliseconds; the lock is never held across codec or Pexip I/O.

### Rules

1. **Do not hold the orchestrator lock across codec or Pexip I/O.** Leg rows
   are the one write made under it.
2. **Never do I/O under `_state_lock`.** Copy what you need, release, then act.
3. **`process_result` runs on a worker thread**, one per device, never two for
   the same device in a cycle. `StatusEngine.states[name]` therefore has a
   single writer.
4. **Every long-lived thread has nothing supervising it.** Each loop body is
   wrapped in `try/except`, and each records a heartbeat when a pass *completes*
   — so a thread that is alive but throwing every tick reads as stopped on
   `/healthz`, which is the honest answer.
5. **Most orchestrator entry points default to background work**, and
   `background=False` exists so tests can be synchronous. Be aware that much
   of the suite therefore exercises a different execution model from the one
   that ships. Prefer the `teardown()` pattern for new code: synchronous,
   returns its failures, no flag.

---

## Time conventions

Two conventions coexist on purpose; refactors must not "unify" them:

* **Naive local time** — retained `polls` and `events` observations use
  `datetime.now().isoformat()`, no zone.
  The flap counter, the rollup and `event_counts_by_kind` all compare these
  as strings against local cutoffs, so one aware timestamp in the mix lands
  on the wrong calendar day (audit F11 was exactly this).
* **Aware UTC** — new call/session timestamps and heartbeats, plus
  everything the scheduler fires on: `starts_at_utc` /
  `ends_at_utc` on occurrences, expanded from local wall-clock through
  `timeutil` so a bell time survives a DST change (spec §3.5). Resolve them
  with `timeutil.occurrence_window(occ, tz)` rather than reading the columns:
  it refuses a missing or backwards window, and it is what makes an extended
  end reach the scheduler, the board and teardown alike. Every materialize
  pass stores the window of any row written without one.

The boundary runs through `timeutil`: `store_utc`/`parse_stored_utc` for the
scheduler's instants and `parse_observed_utc` for aware observations and legacy
naive history in the configured zone. Legacy call rows retain their recorded
basis; do not reinterpret unknown historical origins or rewrite raw poll/event
history as part of this migration.

## VMR conventions

Decided in #31 and enforced by `Materializer.sync_vmrs`. Data entry and future
VMR work must not drift from these.

* **One persistent VMR per series, not one per occurrence.** The alias is
  reused by every occurrence of a series — "the same room every Tuesday."
  Pexip models VMRs as persistent and alias-matched at dial time, so a room
  per class iteration would mean creating and reaping a conference per meeting
  for no functional gain. Per-iteration rooms would need a schema *and*
  materializer change; they are not a data-entry choice.
* **Keyed on the alias, never the name.** The alias is what codecs dial and
  what Pexip enforces uniqueness on. Keying on the series name meant two
  series sharing a VMR tried to create a duplicate alias (4xx), and renaming
  a series silently orphaned its VMR and provisioned a second one.
* **Both alias forms are load-bearing** — bare `NNNNN` *and*
  `NNNNN@<pexip.sip_domain>`. The fleet's codecs are SIP-registered to Pexip,
  so a registered endpoint dialing `60001` sends its INVITE as
  `60001@<pexip.sip_domain>` and Pexip matches the received string exactly. A VMR
  carrying only the bare form is undialable from every registered codec. An
  existing VMR missing the domain form gets it added on the next pass.
* **The name is for humans, the alias is for machines.** The series name
  becomes the VMR name so the Pexip console is legible; the alias stays a
  stable number.
* **Every VMR this code creates is stamped `tag: dl-sentinel`** (`VMR_TAG`,
  #147), which is how ours are told apart from hand-built rooms at a glance.
* **Alias bands** (`constants.py`): hand-entered classes suggest from
  `CLASS_VMR_ALIAS_BASE = 60000`, the CSV importer allocates from
  `IMPORT_VMR_ALIAS_BASE = 700000`. Both stay clear of reserved
  4-digit aliases and the `1xxxx`/`2xxxx` room extensions.
* **No PIN, no guests.** No conference on this node carries a PIN, so
  `sync_vmrs` creates without one rather than diverging from local practice.
  A side effect worth knowing: with no PIN and guests off, every dial-in is a
  chair.
* **Layout is create-time only.** `host_view`/`guest_view` come from the
  series (falling back to the config defaults) when the conference is
  created; changing a series' layout later is never PATCHed onto a live
  conference — the same no-backfill rule the alias repair follows.
  Managed VMRs (rows in `vmrs`, #34) are the exception: their name, PIN and
  layout *are* reconciled back on every pass, which is how a UI edit reaches
  Pexip.

## Traps

Things that will cost you an afternoon.

**SQLite operates in WAL mode with a busy timeout.** `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=5000` are configured in `DB.__init__`. WAL mode allows readers and a single writer to operate concurrently without cross-connection locking, generating `-wal` and `-shm` sidecar files alongside `sentinel_history.db`. `VACUUM INTO` backups produce single self-contained database files.

**A `ThreadPoolExecutor`'s workers are not daemons.** `_run_connect` uses one,
and `concurrent.futures` registers an atexit hook that joins them. A process
that exits while a dial is in flight blocks for up to ~130 s. If your script or
test appears to hang after finishing, this is why.

**Timestamp conventions depend on the table.** Retained `polls.ts` and
`events.ts` are naive local observations. New `call_legs.connected_at`,
`call_sessions.created_at` and `heartbeats.ts` are aware UTC, as are occurrence
windows (`store_utc`). Read legacy naive call history through the configured-zone
helpers and preserve its historical basis. Follow the current writer and reader
contract when adding a timestamp; a legacy row is not a template for new writes.

**"Today" is a wall-clock idea in the *configured* zone, not the host's.** Use
`timeutil.local_today(config.timezone)` or `local_today_in(tz)`. `DB` never reads
a clock for this — callers pass `today=` in. In JavaScript use the calendar
module's `todayLocal()` (`Intl.DateTimeFormat('en-CA', {timeZone})`), **not**
`toISOString()`, which slides the date by a day west of Greenwich.

**Occurrence status has almost no constants.** `pending`/`starting`/`active`/
`degraded`/`completed`/`failed`/`missed`/`paused` are bare literals in
`scheduler.py`, `stores/schedule.py` SQL, `web/` and `reports.py`; only `cancelled` has
one (`CANCELLED_OCCURRENCE_STATUS`). `constants.LIVE_OCCURRENCE_STATUSES` and
`RETAINED_OCCURRENCE_STATUSES` exist to stop the *groupings* diverging — a
previous audit found three incompatible ones. Use them; do not inline a fifth.

**`Leg.quality_breaches` and `last_recovery_at` are in-memory only** and are
documented as such. They do not survive a restart. The persisted budget
(`redials`, `recovery_exhausted`) does, deliberately: a room that exhausted its
re-dials must not get a fresh set because the service bounced. So does
`dropped_by_operator`, the mark on a room that left on purpose (hung up
from the class board, or left with auto-reconnect off or in the last 5
minutes): without it a restart brought the room back as an ordinary drop and
the class finished degraded or failed with an alert. `redial_leg` and
`dialout_leg` clear it through `_set_leg`, so the cleared value is written at
once rather than on the leg's next state change.
`Session.ends_at_mono`, the class end behind the last 5 minutes without
re-dials, is in memory too, but needs no column: the scheduler hands it
over as `ends_in_sec` at the bell and with every monitor pass (so an Extend
moves it), and `restore_sessions` re-derives it from the occurrence. It is held
on the orchestrator's monotonic clock, so a test drives it with `monotonic_fn`.

**Loose identifier matching has bitten this codebase twice.** `_matching_call`
compares the user-part of a SIP remote exactly before falling back to substring;
`resolve_far_end` matches an IP as a whole host, not a substring. Both were
substring bugs (`10.20.0.1` matched `10.20.0.15`; VMR `1234` matched `12345`).
Pexip participant lookup now shares the same rule through
`find_participant_by_identity`: normalize SIP wrappers/parameters and IP ports,
then compare complete identities; a full URI outranks a bare-user fallback.
If you compare identifiers, compare whole tokens through the shared helper.

**Pexip collections are paginated.** List endpoints must go through
`PexipClient._list`, which follows `meta.next`, preserves original filters,
rejects repeated offsets/content, empty continuation pages and malformed
pagination, and refuses a listing that still needs another page after 100 pages.
These failures raise `PexipError`; they never return successful partial lists
or an empty "not there" answer. The configured host and original filters stay
fixed. A requested `limit` is a page size unless the caller explicitly supplies
a result cap (participant history). A direct `_request` plus
`_objects` silently loses everything after the node's first page.

**Recorded mid-class drops have their own counter.** Since 2.15.0,
`call_legs.drop_count` counts every positively observed departure, including
a recovered drop, auto-reconnect off, and the final five minutes. A board
Drop, teardown, an unanswered first dial, or an unreadable status does not
count. Recovery, manual re-dial and restart preserve the counter. Existing
rows start with NULL, not a claimed zero. Reports use surviving unambiguous
drop notes as a lower bound for those rows; recovered notes and re-dial
attempts cannot prove an earlier drop. When an old active leg resumes
tracking, its counter starts from that lower bound, so pre-upgrade history
may still be incomplete. JSON, CSV and the room scorecard say so.

Fallback and recovered-leg summaries still classify shared note constants
written by `orchestrator.py`; changing those notes can change those totals.

---

## State machines

### Leg

```
pending ──► dialing ──► connected                     happy path
               │            │
               │            ├──► retrying ──► connected       mid-class recovery
               │            │        └──► failed              budget exhausted
               │            └──► disconnected                 teardown, or operator Drop
               └──► retrying ──► failed                       after DIAL_ATTEMPTS
                        └──► (Pexip dial-out fallback) ──► connected
```

Teardown (`_run_disconnect`) leaves every leg it finishes with terminal
(#376): a leg still `dialing` or `retrying` at the bell is closed out as
`disconnected` if it was ever connected, `failed` if not. Only a leg whose
hang-up raised (returned as a failure), or a connected one whose room has
since left the config (nothing to hang it up with), stays open. The session
reaches `disconnected` only when teardown confirms its owned legs ended.
A failed hangup keeps the leg's identifiers and error for a manual retry;
it does not claim the room is off air.

A leg is `connected` when the **codec** reports the call Connected. When Pexip is
configured it is additionally `pexip_verified` — codec-connected without Pexip
confirmation is *unverified*, not failed, because Pexip may be reachable to
endpoints and its management API not reachable to us.

### Session

Derived from its legs by `_session_state_for`, ignoring legs the operator
deliberately dropped:

```
connecting ──► active        every leg connected
           ──► partial       some connected, some not
           ──► failed        none connected
           ──► disconnected  torn down, or every leg dropped by hand
```

`disconnected` prunes the session from `_sessions`. A fully failed ad-hoc
session is also pruned; a failed scheduled session remains until the scheduler
can reconcile and tear down its occurrence.

A teardown failure persists `disconnect_failed` and restores with `closing`
set, including old active session rows whose occurrence already has `ended_at`.
It appears as **Disconnect failed** on the dashboard with **Retry disconnect**,
but is not a live class, receives no automatic recovery, and does not suppress
the poller's stacked-call notice. The failed leg, its identifiers and its error
remain in the call log until cleanup is confirmed. A terminal session is not
reinserted during restore.

Retries and teardown from persisted state use the recorded codec CallId plus
its destination, or the recorded Pexip participant ID. They do not issue
DisconnectAll or end an entire conference that a later class may be using.
A successful read showing the owned call absent confirms it ended; an
unreadable or incomplete reply does not. A newer live session owning the same
room and CallId is left alone. Successful cleanup persists the leg results and
retires the session. The first in-memory bell teardown still ends its own
Pexip conference, and only confirms external legs ended if that succeeds.

### Occurrence

```
pending ──► starting ──► active ──► completed          clean
   │    │            ├──► degraded ──► degraded    survives teardown, deliberately
   │    │            └──► failed   ──► failed
   │    └──► missed                       never fired, window has passed
   │
   └──► paused ──► pending                toggled by pause/resume series
   │
   └──► cancelled ──► pending/paused       one class called off, then restored
```

`degraded` and `failed` **survive** teardown; only `active` becomes `completed`.
The clean-rate/success-rate distinction in the reports depends on it. That rule
lives in exactly one place — `teardown.end_occurrence` — and every caller that
ends a class goes through it. Do not write a second teardown; the last one
diverged from this in four respects.

`LIVE_OCCURRENCE_STATUSES = ("starting", "active", "degraded", "failed")` — the scheduler
must still reconcile, monitor and tear these down. `starting` joins this set so a row
stranded between claim and dial is swept at window end.

`cancelled` is in **neither** grouping, deliberately: the scheduler must
never dial it and no stale sweep may mark it missed. The row is a projection of
a `cancellations` rule, which is the truth — the materializer writes the row
from the rule on every pass, an exception day outranks it (no row at all), and
a series edit deletes the future rows so they regenerate.

`series.outside_participant_expected` records an actual expected outside
site, separately from destination kind and meeting ownership. The occurrence
freezes it when materialized. The 2.16 migration infers legacy values once
from external destinations or imported external sites; this preserves the
old closure rule and does not invent past attendance evidence. Fresh and
migrated databases use 0/1, and a repeat startup never resets an explicit
false. Old API/CSV creates retain those defaults; new exports include the
field and edit APIs preserve an omitted value. The v2.15 core schema fixture
in `tests/fixtures/schema_2_15.sql` is taken from its published source commit.

District closures are the same idea one level up. `district_closures`
holds the rule (date, district, reason, until); `closures.closure_plan`
decides what it does to each class (a closure with `until`, a delayed
opening, only reaches classes starting before it) — leave rooms out, or cancel when fewer than two sites
are left — and the materializer writes the answer onto the occurrence as
`closed_rooms`, `closure_note` and `closure_cancelled`. Adding or removing a
closure drops the date's unfired rows and rebuilds them straight away
(`service.rematerialize_now`). Everything downstream reads the row:
`closures.open_participants(occ)` is the room list the scheduler dials, the
readiness check checks and teardown hangs up, and the board and calendar list
the closed rooms separately. **Restore** on an occurrence a closure cancelled
is refused with a 409, and `remove_cancellation` skips `closure_cancelled`
rows: only removing the closure brings the class back. Whole-district
exception days are untouched by any of this; in `no_school_days.csv` the two
kinds share one file, told apart by the `district` column (blank is every
district), with a trailing `until` column for delays.

---

## Adding things

**A new report.** Write a pure function `(db, config, from_date, to_date,
scope=None) -> {"rows": [...], "columns": [...]}` in `reports.py`, add it to
`REPORTS`, add an entry to `reports.html`'s `REPORTS` array. The endpoint, CSV
export and range validation come free.

**A new device field.** `DeviceConfig` dataclass → `load_config` →
reload's field lists (`config_reload._DEVICE_FIELDS`) as appropriate; the known-key set is the dataclass's fields → document it in
`docs/configuration.md`. Unknown device keys warn; forgetting the loader or
allowlist update is therefore visible during `--check-config`.

**A new DB column.** Add it to `SCHEMA` **and** to `_migrate`'s tuple list. Both:
`CREATE TABLE IF NOT EXISTS` leaves a deployed database alone forever, and
`SCHEMA` is the documentation of the table. Never drop or rewrite a table — the
migration path's whole property is that a fresh database and a migrated one
converge exactly.

**A new alert.** Call `alerter.notify(title, message)`. If the condition should
be answerable from a report later, **also** write an `events` row — an alert that
only ever fires and vanishes is unanswerable afterwards.

Decide edge or level. `maybe_alert_transition`'s chain is edge-triggered and
assigns **one** reason per device (first branch wins), so a new `warn_reason`
branch there fires once per transition and is silently pre-empted by any
reason above it. A condition that *persists* without producing transitions
needs a level-triggered emitter driven from `service.process_result` instead —
`Alerter.maybe_reraise` is the worked example, and its dedupe is the alert
table itself (an open alert for the device suppresses a second one). Seven kinds do this
already (`teardown_failed`, `vmr_provisioning_failed`,
`vmr_reconciliation_failed`, `clock_jump`, `scheduler_oversleep`,
`service_downtime`, `watchdog_alert`).

**A new page.** Extend `templates/base.html` like the seven pages do: it
carries the head, the tab bar (a page sets `page` to the tab it lights;
`sentinel/web/nav.py` holds the one list of tabs and `PARENT_TAB` for a page
with none of its own), the "data as of" stamp, the clock, the log-out form,
a `toolbar` block for the page's own controls, the lost-contact banner and a
`<main>` to fill. A new tab is one entry in `TABS`, shown to the roles that
may open its endpoint. The palette and the shared chrome and calendar styles are
in `static/css/sentinel.css`; a page's own rules go in its `style` block,
which loads after the sheet. Put reusable behavior in the modules under
`sentinel/static/js/`. `api.js`, `dates.js` and
`dom.js` own shared transport/freshness, time helpers and DOM construction;
`nav.js` runs the tab bar's clock and badges on every page;
`gate.js` owns the warning text for destructive controls; page-specific
modules own board, dashboard, schedule/calendar and alert behavior.
`calendar.js` is the one calendar geometry the Schedule and Tutoring tabs
share (scale, window, block placement and shrink, lanes, gutter and
columns), and `dates.js` `nowInZone` is the one "now in the configured
zone", by IANA name or by UTC offset. A page's
own glue lives under `sentinel/static/js/pages/`: one `pages/<page>.js` that
exports `start()`, which the template imports and calls in a three-line
script (passing anything the server renders, as the room page passes its
name), or, for the Schedule tab, a `pages/schedule/` directory with one
module per panel and a `main.js` the template loads with
`<script type="module" src>`. Nothing touches the DOM at import, so
`tests/js/fake_dom.mjs` can run a page under Node (`tests/test_page_js.py`,
`tests/test_schedule_page_js.py`). Keep the zero-build native-module model.

**A new destructive control** — anything that deletes, drops, ends, restores
or resumes. Add a pure `…Gate(...)` builder to `gate.js` that names
what is acted on and what happens to it (never a bare "Are you sure?"), and
pass `live: true` when the class may be on air. Call
`if (!confirmAction(yourGate(...))) return;` inside the **action function**,
before its request — not in the button's click handler, so a second button
wired to the same action cannot ship ungated. Then add the request's pattern
to the inventory in `tests/test_static_js.py`'s
`test_every_destructive_request_is_gated_inside_its_action`, which fails if
that request is not preceded by a gate inside its enclosing function. The
deliberately ungated actions, and why, are listed at the top of `gate.js`.

**A new API route.** Browser sessions remain default-deny and unsafe methods
retain CSRF. Bearer access is also default-deny for unsafe methods: mark a
scheduling write or a named broker write `@bearer_allowed` (under its route
decorator) and add it to `BEARER_WRITES` in `tests/test_web.py`, or it stays
session-only and returns the named operator-session refusal. Put the route in
the blueprint for its area; it reads the service with `current_service()`. Every safe API
method is bearer-readable. Never authorize by a `/api/schedule/` prefix: the
live end/extend routes are the counterexample this invariant protects.

**A new fleet interaction.** Put the operation in `sentinel/` and make the
`tools/` command an argparse and rendering shell over it. Package code returns
structured outcomes; callers must not import a script or scrape terminal
output. Keep named, typed operations rather than accepting arbitrary protocol
requests. Long fleet sweeps run as serialized background jobs and expose a job
id plus status polling. The runner keeps the latest 20 completed results in
process memory, loses them on restart and
has no cancellation endpoint; one operation runs until it finishes or reaches
its own bounded timeout. A write is a
`prepare`/`apply` pair: apply re-reads the relevant target state, rejects a
stale plan, writes a backup first, and performs the operation-specific
verification. `codec_config.py`, `crestron.py`, `pexip_report.py` and
`pexip_capture.py` never write to a device; the three
codec write families (ListenPort, HttpFeedback, Reboot) belong only in
`codec_fixes.py`.

---

## Resolved design decisions

Transferred from the historical implementation walkthrough and reconciled with
current code. The numbers preserve the original decision references. Detailed
rationale for the remaining subtle choices is in [decisions.md](decisions.md).

| # | Decision | Current rule and reason |
| --- | --- | --- |
| 1 | Soft-delete series | Keep occurrence history; an on-air class still runs to its end. |
| 2 | Scheduler authority | `scheduling_enabled` controls automated calls independently of browser login. |
| 3 | Persist call legs | A restarted process must reclaim calls using their actual identifiers. |
| 4 | UTC instants | Resolve local class times through the configured zone; log DST ambiguities and clock drift. |
| 5 | Verify restored legs | The database records the previous observation; read codecs before deciding what is live. |
| 6 | Quality thresholds | Sample Pexip every 30 seconds; sustained loss above 5% degrades the leg; missing data stays unknown. |
| 7 | Plaintext config credentials | Protect access to the deployment host and its configuration file. |
| 8 | Three board views | Show schedule, call state and fleet observations together, including disagreement. |
| 9 | Recover positive drops | Retry a dropped room twice and a never-joined room every two minutes; leave unreachable codecs alone and suppress automatic recovery in the last five minutes. |
| 10 | Report liveness | Only completed passes refresh heartbeats; the external watchdog detects a dead service. |
| 11 | Separate maintenance | Backups continue when scheduling is disabled; keep 14 nightly database copies and 30 days of raw polls. Daily reporting rollups remain. |
| 12 | Persist recovery budget | A restart preserves redial counts; monotonic retry timestamps are process-local. |
| 13 | Freeze destination kind | Pexip-only operations apply to our VMRs; external bridges keep ordinary codec dialing and hangup. |
| 14 | Build Zoom URIs on the server | One parser owns validation and the separators for absent passcodes or host keys. |
| 15 | Show the full destination | Logs and alerts retain the complete Zoom URI for diagnosis; they may contain access details. |
| 16 | One-off series | A single-date series follows the same scheduling and teardown path as recurring classes. |
| 17 | Derive one-off and past flags | Compute them from dates rather than storing duplicate state. |
| 18 | Reject past one-offs | They could never materialize; a recurring series may still end in the past. |
| 19 | Roll up in maintenance | Run reporting rollups after backup and before pruning; keep school-hours and all-day availability separate. |
| 20 | Freeze the leg school | A later room move must not rewrite historical reporting groups. |
| 21 | Retain events for 400 days | Back up and roll up before pruning; keep occurrence and call history durable. |
| 22 | Durable failure events | Record service, scheduling, teardown and provisioning faults for reports; clock drift is logged and recorded without an alert. |
| 23 | Pure report queries | One query layer serves JSON, CSV, page rendering and digests. |
| 24 | Report scoping | Occurrence reports use current configured rooms; leg reports use the school recorded at dial time. |
| 25 | One reports page | Fetch the eleven reports through their shared endpoint shape. |
| 26 | Print reports directly | Hide controls and allow report sections to flow across printed pages. |
| 27 | File digests | Weekly and monthly reports are HTML files using the same rendering as the reports page. |
| 28 | No scheduled term digest | Term and annual reporting use a chosen range on the reports page. |
| 29 | Copy creates a draft | The copy endpoint returns a prefilled body; ordinary create validation saves it. |
| 30 | Validate imports twice | Dry-run the exact CSV, then revalidate it with its confirmation token before committing atomically. |
| 31 | Check in-file conflicts | Rows in the upload must be checked against one another as well as existing bookings. |
| 32 | Suggest unknown rooms | Offer the closest match, but never silently omit a misspelled participant. |
| 33 | Template reference boundary | The first blank row separates import data from the exact-room-name reference. |
| 34 | Ordinary imported series | Imported classes carry no special import provenance or alternate runtime path. |
| 35 | Persistent VMRs | Reuse a stable alias across occurrences; key on alias rather than a mutable class name. |
| 36 | PIN-less default | Managed rooms can explicitly set a PIN; do not silently add one to ordinary classroom calls. |
| 37 | Alias bands | Use separate manual/import bands and never recycle aliases, including retired ones. |
| 38 | Strict booleans | Accept JSON true/false; reject quoted false and integer substitutes. |
| 39 | Paginate Pexip lists | Follow every page through the shared client helper with loop and malformed-page guards. |
| 40 | Exact participant identity | Normalize SIP wrappers and compare full identities; a prefix is not a match. |
| 41 | Serialize lifecycle changes | Retain live handles and stop events after a join timeout; never start a duplicate loop. |
| 42 | Ordered leg persistence | Mutation and SQLite persistence share the orchestrator lock so writes cannot overtake one another. |
| 43 | Explicit agent API | Bearer access covers reads and named writes; live controls require browser session and CSRF. The shared credential makes this an interface guard. |
| 44 | Serialized fleet jobs | Run one job at a time; prepare/apply plans re-read target state and refuse stale writes. |
| 45 | Explicit external destinations | Direct calls use codecs; bridged calls use our VMR and a dialed-out external leg. Conflict checks reserve every occupied destination. |
| 46 | Pause preserves bookings | Stop automated calls, readiness checks and missed alerts while the series stays visible; resume re-enables future occurrences. |

## Reference

- [API](api.md) — routes, authentication, payloads and status codes
- [Configuration](configuration.md) — settings, defaults and constraints
- [Runbook](runbook.md) — operator procedures
- [Design decisions](decisions.md) — detailed reasons behind non-obvious choices
- [Documentation map](README.md) — current references
