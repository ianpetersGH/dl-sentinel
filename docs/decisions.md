# Design decisions

The code's docstrings state what it does. This file keeps the few reasons
that are not obvious from the code and would be expensive to rediscover.
Each entry names the module that carries the decision.

## Scheduling and dialling

### Dial at the bell, not before (`orchestrator`, `scheduler`)
The scheduler starts a class at its start time, never earlier. Any lead time would make a class ending at 10:00
overlap a class starting at 10:00 in the same room. On each tick the scheduler
ends classes before it starts any. Teardown is synchronous, so a freed room is
on-hook before the next class dials it; otherwise the old class's disconnect
could kill the new call. Because dialling starts exactly at the bell, each leg
dials on its own thread so one slow or unanswering room cannot hold the others.

### No re-dial in the last minutes of class (`orchestrator`)
Inside `END_OF_CLASS_NO_REDIAL_SEC` a room that drops is recorded as having
left, not chased. A room powered off from its panel just before the bell is
letting the class go; re-dialling wakes it and can catch a projector mid
cool-down. Neither case counts against the class's health.

### The bell guard never blocks on not knowing, and never hangs up (`stacked`)
Before dialling a room the poller last saw in a call, the codec is read once.
A room already in the class call is adopted without dialling. A room in a call
with another room of the same class is held out with a warning and dialled
once that call ends. Anything unreadable dials as usual. Sentinel never hangs
up a call it did not place: a stacked call is flagged and alerted, and the
room's own panel ends it.

### Stacked calls are read from the codec alone (`stacked`)
A room whose codec holds two or more live calls is flagged on the second
consecutive pass. The two Pexip readings (the same far end twice in the class
conference, a room live in another conference) and the board's "Drop extra
call" were cut in #523: in use they almost never fired and Drop was not
needed.

### Pexip, not the codec, verifies a Pexip dial-out (`orchestrator`)
A dial-out usually rescues a room whose own dial or management API just
failed, so asking that codec whether the rescue worked asks the broken part to
vouch for it. Pexip returns the participant, and whether `connect_time` is set
tells an answered leg from one still ringing.

### Dial-outs are routed by `routing_rule` (`pexip`)
On the live node, `routing_rule` and `manual` dial-outs behave the same, down
to the egress node. `routing_rule` defers to the Call Routing Rules the node's
administrators maintain, so a later rule change (a new proxy, a different
egress) applies to Sentinel's calls automatically; `manual` would keep
bypassing it.

## External classes

### Bridged vs direct (`destinations`, `readiness`, `scheduler`)
In a direct class each codec dials the far-end bridge itself. No VMR is
provisioned and the series stores a blank alias, so everything that needs our
own Pexip is off: participant verification, dial-out fallback, the conference
disconnect at teardown, the "VMR missing" readiness check and quality
sampling. In a bridged class the class VMR is provisioned, our rooms join it,
and Pexip dials the far end into the conference as an external site; every
Pexip behaviour keeps working. A bridged class occupies both its alias and its
bridge, so it conflicts on either.

### Freeze the destination kind at dial time (`destinations`, `orchestrator`, `teardown`, `db`)
`classify()` only recognises Zoom's CRC domain, so a partner SIP bridge or a
Teams CVI address would read as one of our VMRs, and teardown from persisted
state could disconnect a conference on our own node by that user part. The
session records its kind when the call is placed and teardown passes it on. A
registry destination always resolves to external, and the database floors a
stored external destination's kind to `external` rather than refusing it.

### An external class takes exactly one destination (`web`, `schedule_files`, `csv_import`)
A series names either a VMR alias or an external destination, never both; the
two would disagree about whether a conference is provisioned. On edit, an
omitted `external_mode` keeps the class's current mode, so a save that leaves
the field out cannot silently unbridge a class and strand its conference.

## Teardown

### `ended_at`, not status, retires an occurrence (`teardown`)
Degraded and failed keep their status after teardown as the durable outcome,
so status cannot take the row out of the live set; `ended_at` says teardown
ran. Without it a failed class was torn down again on every tick. An
occurrence that never placed a call is never force-disconnected, because a
disconnect without a call id is a disconnect-all on rooms that may be in an
unrelated call.

## Pexip client

### Retry transport errors, never replay commands (`pexip`)
A 4xx (bad alias or credential) will not fix itself, so it raises at once and
surfaces as a configuration problem. A timeout, dropped connection or 5xx gets
two more tries. Dial and create calls do not retry: a timeout does not mean
the command failed, and a replayed dial places a second call. Whether to
re-dial is the orchestrator's decision, after it looks for the live leg.

### "Cannot tell" must never read as "not there" (`pexip`)
Status endpoints key on the conference name, but callers hold the dialled
alias, so the client keeps a cached, throttled alias-to-name lookup. If the
conference listing fails, lookups raise instead of falling back to the raw
alias. A status query by raw alias returns an empty answer, which once made a
live leg look gone (it was dialled twice) and let teardown leave a conference
up without saying so.

### VMRs are tagged per alias; dialled rooms get the chair role (`constants`)
The `dl-sentinel` tag marks every conference Sentinel provisions, so cleanup
never touches conferences built by hand. It is per alias, not per occurrence,
because conferences outlive occurrences and are shared between series. Rooms
Pexip dials get `chair`, matching what a codec gets when it dials into a
PIN-less VMR; external legs do not, because granting an outside bridge host
rights is the wrong side to err on.

### State what the schema defaults; re-check what the node filters (`pexip`)
The dial schema has declared `streaming` non-nullable with a default of
False since at least 30.1, and Pexip's own v42 client always sends it. So
Sentinel sends it too, rather than depend on a release still filling in the
default. Status filters (`conference`, `name`) are applied again on the
answer. If a release ignored a filter, every leg on the node would
otherwise look like it was in this class. A create's id comes from
`Location`, because Pexip answers 201 with an empty body. A PIN is cleared
with `""`, because the schema refuses null. 30.1 is the reference
(`pexip_schema_baseline.py`), and the smoke check checks each of these
against the live node.

### A listing that lost every room is not that many deletions (`materialize`)
One managed VMR missing from a good listing is a deletion, and it is
recreated with an alert. None of three or more at once is the listing
itself: a node mid-upgrade or mid-restore, or a release that reshaped
`aliases`. Recreating then would fight the node, so the pass changes
nothing, alerts once, and readiness reads the alias set as unknown.

### An unknown Pexip state means "do not check" (`service`, `readiness`)
An unknown registration set or VMR alias set makes readiness skip that check
rather than block every room. An unconfigured or unreachable Management Node
must never report the whole fleet as undialable.

## Readiness

### Live state, then probe evidence, then config (`readiness`, `constants`)
Readiness has three states because a passive check can only refute. BLOCKED
is an observed fact; UNPROVEN means nothing wrong was found; VERIFIED needs a
dial that actually connected, and decays. Rooms that were registered,
auto-answering and on working subnets have still failed to ring, so
registration evidence only refutes. Being down, busy or missing from config
overrules any past probe; a recent successful probe overrules config
disqualifiers such as `auto_answer: false`. `ready` and `dialout_state` stay
separate, because a class can run while dial-out to one of its rooms is broken.

## Data and service

### One lock, not a writer thread (`db`)
Poller workers, the scheduler and web threads share one SQLite connection and
every public method holds the lock for its full duration. Every call is a
short statement plus commit, so the lock costs little and there is no second
thread or queue to drain. Backups use `VACUUM INTO` on a second connection,
which holds only a shared read lock, so the service keeps running during the
copy.

### Cancellations are rules, not deleted rows (`db`)
Materialization rebuilds occurrences on every pass, so a deleted row would
come back. Cancellations, no-school days and district closures are stored as
rules, and the `cancelled` occurrence row is their projection.

### A `vmrs` row is the claim on a bridged alias (`db`, `csv_import`)
The alias on a series row is not a claim: a later edit can overwrite it while
the conference stays on Pexip. Without a `vmrs` row (retired rows count) the
number returns to the free pool and two unrelated courses could share a
conference. Callers whose alias came from the allocator pass `adopt=False`, so
an alias taken since validation is refused rather than adopted.

### VMR create and edit go through the scheduler; delete is inline (`web`)
A create or edit writes the row and lets the scheduler thread do the network
I/O, so a slow Management Node never hangs the UI. A delete calls Pexip inline
because nothing reconciles a retired row afterwards; the row stays retired
even if Pexip refuses, or the materializer would recreate the room.

### A config reload mutates the shared config in place (`service`)
Every component holds the same `SentinelConfig` object, so writing through it
reaches all of them without rebuilding threads that are mid-call. Validation
runs first, so a bad file leaves the service untouched.

### Backups run on their own thread (`maintenance`)
Turning scheduling off must not also stop backups, and daily work stays off
the thread whose lateness would delay a class.

## Schedule files

### Apply is declarative and soft-deletes (`schedule_apply`, `schedule_export`)
A class the files do not mention is retired, so applying the same files twice
is a no-op. Retirement sets `active = 0` and never deletes, because the call
log joins back to the series. The export is byte-stable (total sort order, no
timestamp outside `EXPORTED_FROM.json`) and carries intent only, so two
exports of an unchanged database are identical and the stale check shows no
phantom diffs.

### Dry-run, then commit with a token, all-or-nothing (`csv_import`, `junction_import`)
A dry run validates every row, including conflicts with earlier rows in the
same file, and returns a token that is the hash of the exact bytes. Commit
re-validates from scratch and writes only if every row is clean.

### The offline sync refuses a stale export (`tools/schedule_sync.py`)
`EXPORTED_FROM.json` records a hash of the exported CSVs and every run
recomputes it from the live database; a mismatch refuses with a diff unless
forced. Otherwise a package built from an old export would silently retire a
class added since.

## Fleet tools

### Reboot apply re-checks before each room (`codec_fixes`)
A reboot plan runs one room at a time and each room can hold the job for
minutes, so the school-hours gate, the codec identity check and the in-call
check run again just before each room. A room counts as rebooted only when it
answers again with a lower uptime.

### An unread codec is never "everything changed" (`codec_config`, `drift`, `feedback_health`)
The snapshot writer and the drift check share one sorted flattening, so drift
is never a formatting difference. A document that is short, unreachable or
unparseable counts as unread: it never overwrites a good snapshot and never
reports a room as drifted or failed.

### Upgrades list what to preserve (`tools/upgrade_install.py`)
State files (the config the service rewrites, the database, logs, reports,
backups) are named and never overwritten, so a forgotten entry leaves a stale
file behind instead of destroying one. The upgrade refuses while the service
port is listening.

## Web and agent access

### Bearer writes are admitted by endpoint, never by URL prefix (`auth`)
A path-prefix rule would also admit the live board routes that end or extend
a class, which look schedule-shaped but change a classroom immediately. Every
bearer-admitted write is named explicitly and has its own validator; there is
no generic proxy.

### The MCP adapter validates before calling (`mcp_adapter`)
It enforces each tool's required arguments, the one-destination rule and the
status enums before dispatch, so a typo reads as a client mistake rather than
an empty result. An unknown status filter raises, because an empty answer
would read as "no rooms are down".

## Tutoring

### Tutoring is separate from the class schedule (`tutoring`)
Tutoring tables share nothing with series, occurrences, closures, devices or
alerts. A no-school day does not cancel tutoring, nothing in it can make a
codec dial, and variances are labels, not alerts. Without Zoom credentials no
request is made and sessions stay open for later credentials to fill in.

### Data minimisation is structural (`tutoring/zoom.py`)
Participant records leave the Zoom reader only as an opaque ordinal with join
and leave times, and meetings only as start, end and count. The segments table
has no column a participant's identity could be written to.

## Zoom meetings

### Room-safe settings are forced, then checked (`zoom_meetings`)
A codec joins through the Conference Room Connector as an H.323/SIP
participant, and a waiting room, join-before-host off, required sign-in or
end-to-end encryption each stop that without an error. They are sent on every
create, and the meeting Zoom returns is compared against them, because a locked
account or group setting wins over the request silently. A difference is a
warning, never a failed create: the meeting exists by then, and the operator
decides whether it is usable.

### Sentinel owns the calendar (`zoom_meetings`)
A one-off is a scheduled meeting at its real time, so it shows on the teacher's
Zoom calendar. A term-long class is a recurring meeting with no fixed time,
valid for 365 days after its last start, so the series, cancellations and
closures stay the only schedule. A fixed-time recurrence caps at 60
occurrences and would drift on every snow day, so it is not offered.

### The CRC passcode is `h323_password` (`zoom_meetings`)
The join passcode may be alphanumeric; a room keys in the numeric one. The CRC
string is built by `destinations.build_zoom_crc` and parsed straight back, so
it is exactly what `create_external_destination` accepts. `start_url` starts
the meeting as its host without a sign-in and is never returned.

## Running the service

### A source checkout refuses to start (`app`)
A live service can poll codecs, place calls and reconcile meeting rooms at
startup. The checkout guard protects local development. Even an explicit
override requires separate configuration and database paths.

### One copy at a time, enforced by the port (`app`)
Sentinel claims its listening port before it builds the service, and a copy
that cannot claim it exits without touching anything. Building the service
reconciles VMRs and restores calls, and starting it starts the scheduler, so
a copy that fails only at the web server's bind has already done real work.
The claim is exclusive on Windows: waitress sets `SO_REUSEADDR`, and there that
lets a second process bind a port another is listening on. The port is the
lock because it already must be unique, and the OS frees it when the process
dies, however it dies. A lock file would be left behind by a hard kill.

### A packaging stamp, not the version, identifies a build (`build`)
The version moves at releases, not packages, so it cannot answer "did the
upgrade take?". The package carries the commit and build time; a checkout
reports its git HEAD, labelled as a checkout.
