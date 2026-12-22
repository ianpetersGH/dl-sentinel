"""The SQLite database: one connection, one lock, the schema and its
migrations. The statements live in the domain stores under `stores/`."""

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .constants import DB_PATH, UP_STATUSES
from .destinations import classify, expects_outside_participant
from .stores.alerts import AlertStore
from .stores.calls import CallStore
from .stores.fleet import FleetStore
from .stores.schedule import ScheduleStore


def parse_json_list(value):
    """A stored JSON-list column as a list, or None when it is not one.

    A list passes through unchanged. What a malformed column means is the
    caller's decision.
    """
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, list) else None


class DB:
    """The SQLite connection, its lock, the schema and the migrations, plus
    the service's own bookkeeping (settings, heartbeats, backups).

    Poller workers, the scheduler and web threads share one connection, so
    every public method, here and in the stores, holds the lock (an RLock)
    for its full duration. The stores hang off it: `db.fleet`,
    `db.schedule`, `db.calls`, `db.alerts`. Another module's tables come in
    through `register_schema`, and its statements take `locked()`.
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS polls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_name TEXT NOT NULL,
        ts TEXT NOT NULL,
        status TEXT NOT NULL,
        latency_ms INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_polls_device_ts ON polls(device_name, ts);
    -- The prune and earliest_poll_date filter on ts alone.
    CREATE INDEX IF NOT EXISTS idx_polls_ts ON polls(ts);

    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_name TEXT NOT NULL,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,          -- 'transition' | 'call_start' | 'call_end'
        from_status TEXT,
        to_status TEXT,
        detail TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_events_device_ts ON events(device_name, ts);
    -- prune_old_events and event_counts_by_kind filter on ts alone.
    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

    CREATE TABLE IF NOT EXISTS devices_seen (
        device_name TEXT PRIMARY KEY,
        first_seen TEXT,
        -- When the device last ANSWERED; advanced only on an up status.
        last_seen TEXT,
        -- When it was last CONTACTED, up or down.
        last_polled TEXT
    );

    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );

    -- Scheduling
    CREATE TABLE IF NOT EXISTS series (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        -- Numeric by convention.
        vmr_alias TEXT NOT NULL,
        start_time TEXT NOT NULL,    -- 'HH:MM'
        end_time TEXT NOT NULL,      -- 'HH:MM'
        days_of_week TEXT NOT NULL,  -- e.g. '0,1,2,3,4' for Mon-Fri
        start_date TEXT NOT NULL,    -- 'YYYY-MM-DD'
        end_date TEXT NOT NULL,      -- 'YYYY-MM-DD'
        participants TEXT NOT NULL,  -- JSON list of device names
        -- Soft delete: the row survives so fired occurrences keep their
        -- series name. Inactive series are never materialized.
        active INTEGER NOT NULL DEFAULT 1,
        -- Whether a room that dropped mid-class is re-dialled. Off does not
        -- affect start-of-class retries or the manual re-dial button.
        auto_reconnect INTEGER NOT NULL DEFAULT 1,
        -- Layout the class VMR is created with; NULL means the configured
        -- default. Read only at provisioning.
        host_view TEXT,
        -- Local date the series was retired, NULL while active. Reports use
        -- it to tell exception days from dates after retirement.
        deactivated_at TEXT,
        -- Imported sites that are not our codecs:
        -- JSON [{site, destination, kind}], NULL when there are none.
        external_sites TEXT,
        -- 'vmr' (our node) or 'external' (somebody else's bridge). Read only
        -- through destinations.resolve_series_destination.
        destination_kind TEXT NOT NULL DEFAULT 'vmr',
        -- The external_destinations row, when the kind is 'external'.
        external_destination_id INTEGER,
        -- 'direct' (each codec dials the bridge itself, no VMR exists) or
        -- 'bridged' (the class VMR is provisioned as usual and Pexip dials
        -- the bridge into it). NULL when the kind is 'vmr'.
        external_mode TEXT,
        -- 1 stops automated dialling; the series stays visible.
        paused INTEGER NOT NULL DEFAULT 0,
        -- The stable `key` of schedule/classes.csv, NULL until an export
        -- mints one. UNIQUE (see _migrate); NULLs may repeat.
        source_key TEXT,
        -- A genuine outside site, not merely a meeting bridge.
        outside_participant_expected INTEGER NOT NULL DEFAULT 0
    );

    -- VMRs this app declares should exist on the Management Node.
    CREATE TABLE IF NOT EXISTS vmrs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        -- What codecs dial. Unique, as Pexip enforces alias uniqueness.
        alias TEXT NOT NULL UNIQUE,
        -- NULL means PIN-less. Editable through update_conference.
        pin TEXT,
        -- NULL is "use the pexip.default_* config value".
        host_view TEXT,
        guest_view TEXT,
        -- 'pending', 'created' or 'error'; shown in the UI.
        provision_state TEXT NOT NULL DEFAULT 'pending',
        provision_error TEXT,
        pexip_conference_id TEXT,
        -- 0 for a VMR adopted from an existing alias: reconciled, never
        -- deleted.
        managed_by_sentinel INTEGER NOT NULL DEFAULT 1,
        -- Soft delete: a retired VMR is not reconciled; the row keeps names.
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS exception_days (
        date TEXT PRIMARY KEY,       -- 'YYYY-MM-DD'
        reason TEXT
    );

    -- One district's no-school day; exception_days closes every district.
    -- `district` is a device `school` value. closures.py decides the effect
    -- on each class and the materializer writes it onto the occurrence.
    CREATE TABLE IF NOT EXISTS district_closures (
        date TEXT NOT NULL,          -- 'YYYY-MM-DD'
        district TEXT NOT NULL,
        reason TEXT,
        -- 'HH:MM' for a delayed opening: only classes starting before it
        -- lose the district's rooms. NULL closes the whole day.
        until TEXT,
        PRIMARY KEY (date, district)
    );

    -- One class called off on one date. A rule rather than a deleted row,
    -- so re-materialization cannot resurrect the class; the 'cancelled'
    -- occurrence row is its projection.
    CREATE TABLE IF NOT EXISTS cancellations (
        series_id INTEGER NOT NULL,
        date TEXT NOT NULL,          -- 'YYYY-MM-DD'
        reason TEXT,
        cancelled_at TEXT NOT NULL,
        PRIMARY KEY (series_id, date),
        FOREIGN KEY(series_id) REFERENCES series(id) ON DELETE CASCADE
    );

    -- Durable intent before any external Zoom create. Never automatically pruned.
    CREATE TABLE IF NOT EXISTS zoom_migrations (
        token TEXT PRIMARY KEY,
        series_id INTEGER NOT NULL,
        state TEXT NOT NULL,
        data TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS occurrences (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        series_id INTEGER NOT NULL,
        date TEXT NOT NULL,          -- local calendar date, 'YYYY-MM-DD'
        -- pending | paused | cancelled | active | degraded | completed |
        -- failed | missed
        status TEXT NOT NULL DEFAULT 'pending',
        session_id INTEGER,          -- orchestrator session_id when active
        -- The instants the class runs at, from the series' local times via
        -- zoneinfo. NULL on old rows, which fall back to date + series time.
        starts_at_utc TEXT,
        ends_at_utc TEXT,
        -- when teardown ran; 'failed'/'degraded' survive as the durable
        -- status, so this is what actually retires the row from the live set
        ended_at TEXT,
        -- Total seconds the end has been extended, for the per-occurrence
        -- cap; independent of later series edits.
        extended_by_sec INTEGER NOT NULL DEFAULT 0,
        -- District closures, set by the materializer: closed_rooms (JSON
        -- list of rooms left out), closure_note, and closure_cancelled (1
        -- when too few sites remain).
        closed_rooms TEXT,
        closure_note TEXT,
        closure_cancelled INTEGER NOT NULL DEFAULT 0,
        -- Frozen when materialized, independent of later series edits.
        outside_participant_expected INTEGER NOT NULL DEFAULT 0,
        vmr_alias TEXT,
        destination_kind TEXT,
        external_destination_id INTEGER,
        external_mode TEXT,
        external_sites TEXT,
        destination_snapshot_source TEXT,
        FOREIGN KEY(series_id) REFERENCES series(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_occurrences_date_status
        ON occurrences(date, status);

    -- Call log, written through as the orchestrator runs: the per-room
    -- history reports use, and what a restart restores to hang calls up.
    CREATE TABLE IF NOT EXISTS call_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,   -- the session id
        destination TEXT NOT NULL,
        created_at TEXT NOT NULL,
        state TEXT NOT NULL,
        occurrence_id INTEGER,       -- NULL for ad-hoc Connect Now sessions
        ended_at TEXT,
        -- 'vmr' or 'external', recorded when the call is placed.
        destination_kind TEXT,
        -- Frozen from the series at dial time; restore reads it from here.
        -- 1 for ad-hoc Connect Now calls.
        auto_reconnect INTEGER NOT NULL DEFAULT 1,
        -- 'pexip' or 'codec': who placed the room calls. NULL on old rows
        -- (codec-dialled).
        dial_direction TEXT,
        -- Operator-selected room pair leaves the original destination intact.
        transport TEXT NOT NULL DEFAULT 'normal',
        -- Nonsecret endpoint/node identity; NULL legacy rows are unconfirmed.
        origin_runtime TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_call_sessions_occurrence
        ON call_sessions(occurrence_id);

    CREATE TABLE IF NOT EXISTS call_legs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        device_name TEXT NOT NULL,
        state TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        codec_call_id TEXT,
        pexip_participant_id TEXT,
        pexip_verified INTEGER NOT NULL DEFAULT 0,
        connected_at TEXT,
        disconnected_at TEXT,
        last_error TEXT,
        note TEXT,
        -- Quality from Pexip media stats; NULL means no reading.
        max_packet_loss_pct REAL,
        quality_flag TEXT,
        -- Mid-class re-dial budget, persisted across restarts.
        redials INTEGER NOT NULL DEFAULT 0,
        -- Recorded drops, including recovered and unattended departures.
        -- NULL is legacy history without a counter; new legs start at zero.
        drop_count INTEGER,
        recovery_exhausted INTEGER NOT NULL DEFAULT 0,
        -- A leg that left on purpose (dropped, auto-reconnect off, or near
        -- the end), so a restart does not read it as a drop.
        dropped_by_operator INTEGER NOT NULL DEFAULT 0,
        -- Frozen at dial time so moving a room does not rewrite history.
        school TEXT,
        -- SIP URI of a participant that is not our codec; NULL for room
        -- legs. Such legs are not rooms in reports.
        external_destination TEXT,
        -- 'pexip' or 'codec'.
        dial_direction TEXT,
        peer_destination TEXT,
        peer_role TEXT,
        UNIQUE(session_id, device_name)
    );
    CREATE INDEX IF NOT EXISTS idx_call_legs_session ON call_legs(session_id);
    CREATE INDEX IF NOT EXISTS idx_call_legs_device ON call_legs(device_name);

    -- One row per long-running thread, rewritten at the end of each pass.
    CREATE TABLE IF NOT EXISTS heartbeats (
        component TEXT PRIMARY KEY,
        ts TEXT NOT NULL,
        detail TEXT
    );

    -- Nightly rollup, kept forever: one row per room per calendar day.
    CREATE TABLE IF NOT EXISTS daily_room_stats (
        date TEXT NOT NULL,
        device_name TEXT NOT NULL,
        school TEXT,
        polls INTEGER NOT NULL DEFAULT 0,
        up_polls INTEGER NOT NULL DEFAULT 0,
        hours_polls INTEGER NOT NULL DEFAULT 0,
        hours_up_polls INTEGER NOT NULL DEFAULT 0,
        in_call_minutes REAL NOT NULL DEFAULT 0,
        outages INTEGER NOT NULL DEFAULT 0,
        longest_outage_sec INTEGER NOT NULL DEFAULT 0,
        transitions INTEGER NOT NULL DEFAULT 0,
        unregistered_polls INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (date, device_name)
    );
    CREATE INDEX IF NOT EXISTS idx_daily_room_stats_device
        ON daily_room_stats(device_name, date);

    -- Remembered answers for imported sites that are not our codecs, keyed
    -- on the import's spelling, lowercased and whitespace-collapsed.
    CREATE TABLE IF NOT EXISTS site_destinations (
        site_key TEXT PRIMARY KEY,
        destination TEXT NOT NULL,
        kind TEXT NOT NULL
    );

    -- Bridges that are not ours, on which a class can be held instead of a
    -- VMR. No soft-delete flag: delete_external_destination refuses while
    -- an active series uses a row, and call_sessions keeps the dialled
    -- string.
    CREATE TABLE IF NOT EXISTS external_destinations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        -- Operator-facing, and what imports resolve by.
        name TEXT NOT NULL UNIQUE,
        -- What a codec dials (direct) or Pexip dials out (bridged).
        destination TEXT NOT NULL,
        -- Always 'external'; floored on write (see
        -- create_external_destination).
        kind TEXT NOT NULL DEFAULT 'external'
    );

    -- Which series an imported course became, so a re-import updates it.
    CREATE TABLE IF NOT EXISTS imported_courses (
        course_key TEXT PRIMARY KEY,
        vmr_alias TEXT NOT NULL,
        series_id INTEGER
    );

    -- Dial-out probe outcomes, append-only: the only evidence that promotes
    -- a room to VERIFIED. Kept apart from events/call_legs, which do not
    -- record call direction. Readiness reads the newest row per device.
    CREATE TABLE IF NOT EXISTS dialout_probes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_name TEXT NOT NULL,
        ts TEXT NOT NULL,
        outcome TEXT NOT NULL,
        -- The id `participant/dial` returned; correlation is by id only.
        participant_id TEXT,
        destination TEXT,
        detail TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_dialout_probes_device
        ON dialout_probes(device_name, ts);

    -- In-app alerts; "active" is resolved_at IS NULL.
    CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        severity TEXT NOT NULL,            -- 'critical' | 'warning' | 'info'
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        device_name TEXT,                  -- device-scoped: enables auto-resolve
        occurrence_id INTEGER,             -- class-scoped
        resolved_at TEXT,
        resolved_how TEXT                  -- 'ack' | 'recovered'
    );
    CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts);
    CREATE INDEX IF NOT EXISTS idx_alerts_open ON alerts(resolved_at, ts);
    """

    def __init__(self, path: Path = DB_PATH):
        import sqlite3
        self._sqlite3 = sqlite3
        self._lock = threading.RLock()
        self._heartbeat_monotonic = {}
        self._transaction_depth = 0
        self.path = Path(path)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        try:
            with self._lock:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA busy_timeout=5000")
                self.conn.executescript(self.SCHEMA)
                self._migrate()
                self.conn.commit()
        except BaseException:
            # A failed constructor has no caller-owned DB to close. In
            # particular, Windows cannot replace/unlink its open files.
            self.conn.close()
            raise
        self.fleet = FleetStore(self)
        self.schedule = ScheduleStore(self)
        self.calls = CallStore(self)
        self.alerts = AlertStore(self)

    def _migrate(self):
        """Upgrade existing tables; CREATE TABLE IF NOT EXISTS leaves them alone."""
        for table, column, ddl in (
            ("call_sessions", "origin_runtime",
             "ALTER TABLE call_sessions ADD COLUMN origin_runtime TEXT"),
            ("call_sessions", "transport",
             "ALTER TABLE call_sessions ADD COLUMN transport TEXT NOT NULL DEFAULT 'normal'"),
            ("call_legs", "peer_destination",
             "ALTER TABLE call_legs ADD COLUMN peer_destination TEXT"),
            ("call_legs", "peer_role",
             "ALTER TABLE call_legs ADD COLUMN peer_role TEXT"),
            ("series", "active", "ALTER TABLE series ADD COLUMN "
                                 "active INTEGER NOT NULL DEFAULT 1"),
            ("occurrences", "starts_at_utc",
             "ALTER TABLE occurrences ADD COLUMN starts_at_utc TEXT"),
            ("occurrences", "ends_at_utc",
             "ALTER TABLE occurrences ADD COLUMN ends_at_utc TEXT"),
            ("occurrences", "extended_by_sec",
             "ALTER TABLE occurrences ADD COLUMN extended_by_sec INTEGER "
             "NOT NULL DEFAULT 0"),
            ("call_legs", "max_packet_loss_pct",
             "ALTER TABLE call_legs ADD COLUMN max_packet_loss_pct REAL"),
            ("call_legs", "quality_flag",
             "ALTER TABLE call_legs ADD COLUMN quality_flag TEXT"),
            ("call_legs", "redials",
             "ALTER TABLE call_legs ADD COLUMN redials INTEGER NOT NULL "
             "DEFAULT 0"),
            ("call_legs", "drop_count",
             "ALTER TABLE call_legs ADD COLUMN drop_count INTEGER"),
            ("call_legs", "recovery_exhausted",
             "ALTER TABLE call_legs ADD COLUMN recovery_exhausted INTEGER "
             "NOT NULL DEFAULT 0"),
            ("call_legs", "dropped_by_operator",
             "ALTER TABLE call_legs ADD COLUMN dropped_by_operator INTEGER "
             "NOT NULL DEFAULT 0"),
            ("call_sessions", "destination_kind",
             "ALTER TABLE call_sessions ADD COLUMN destination_kind TEXT"),
            ("call_legs", "school",
             "ALTER TABLE call_legs ADD COLUMN school TEXT"),
            ("call_legs", "external_destination",
             "ALTER TABLE call_legs ADD COLUMN external_destination TEXT"),
            ("series", "deactivated_at",
             "ALTER TABLE series ADD COLUMN deactivated_at TEXT"),
            # When teardown ran. 'failed'/'degraded' survive teardown, so
            # without this the scheduler would re-tear a class down each tick.
            ("occurrences", "ended_at",
             "ALTER TABLE occurrences ADD COLUMN ended_at TEXT"),
            # Existing rows default to enabled, the pre-column behaviour.
            ("series", "auto_reconnect",
             "ALTER TABLE series ADD COLUMN auto_reconnect INTEGER NOT NULL "
             "DEFAULT 1"),
            ("call_sessions", "auto_reconnect",
             "ALTER TABLE call_sessions ADD COLUMN auto_reconnect INTEGER "
             "NOT NULL DEFAULT 1"),
            # NULL means "use the configured default"; no backfill.
            ("series", "host_view",
             "ALTER TABLE series ADD COLUMN host_view TEXT"),
            # Non-codec sites Pexip dials into the class VMR at the bell: a
            # JSON list of {site, destination, kind}.
            ("series", "external_sites",
             "ALTER TABLE series ADD COLUMN external_sites TEXT"),
            # 'vmr' (our node) or 'external'; existing rows are VMR classes.
            ("series", "destination_kind",
             "ALTER TABLE series ADD COLUMN destination_kind TEXT NOT NULL "
             "DEFAULT 'vmr'"),
            # Set only for kind 'external'. Not REFERENCES (SQLite ignores
            # foreign keys); delete_external_destination enforces integrity.
            ("series", "external_destination_id",
             "ALTER TABLE series ADD COLUMN external_destination_id INTEGER"),
            # 'direct' or 'bridged', NULL for kind 'vmr'. Anything not
            # 'bridged' reads as direct.
            ("series", "external_mode",
             "ALTER TABLE series ADD COLUMN external_mode TEXT"),
            # Default 0: existing series stay active.
            ("series", "paused",
             "ALTER TABLE series ADD COLUMN paused INTEGER NOT NULL DEFAULT 0"),
            # Golden-schedule class identity, minted by the first export.
            ("series", "source_key",
             "ALTER TABLE series ADD COLUMN source_key TEXT"),
            # Split out of last_seen; backfilled below.
            ("devices_seen", "last_polled",
             "ALTER TABLE devices_seen ADD COLUMN last_polled TEXT"),
            # 'pexip' or 'codec'. No default: older rows were codec-dialled
            # and restore reads NULL as that.
            ("call_sessions", "dial_direction",
             "ALTER TABLE call_sessions ADD COLUMN dial_direction TEXT"),
            ("call_legs", "dial_direction",
             "ALTER TABLE call_legs ADD COLUMN dial_direction TEXT"),
            # District closures; NULL/0 on older rows is correct.
            ("occurrences", "closed_rooms",
             "ALTER TABLE occurrences ADD COLUMN closed_rooms TEXT"),
            ("occurrences", "closure_note",
             "ALTER TABLE occurrences ADD COLUMN closure_note TEXT"),
            ("occurrences", "closure_cancelled",
             "ALTER TABLE occurrences ADD COLUMN closure_cancelled INTEGER "
             "NOT NULL DEFAULT 0"),
            # Delayed openings (#535); NULL on older rows is a whole day.
            ("district_closures", "until",
             "ALTER TABLE district_closures ADD COLUMN until TEXT"),
        ):
            cur = self.conn.execute(f"PRAGMA table_info({table})")
            if column not in {row[1] for row in cur.fetchall()}:
                self.conn.execute(ddl)
                if (table, column) == ("devices_seen", "last_polled"):
                    self._backfill_last_seen()

        # ALTER TABLE otherwise autocommits before the first backfill write.
        # Keep both columns and their legacy values indivisible on restart.
        self.conn.execute("SAVEPOINT outside_participant_migration")
        try:
            # Preserve pre-2.16 closure semantics exactly once. Owning a Zoom
            # meeting never implies it holds an outside participant.
            if "outside_participant_expected" not in {
                    r[1] for r in self.conn.execute("PRAGMA table_info(series)")}:
                self.conn.execute("ALTER TABLE series ADD COLUMN "
                                  "outside_participant_expected INTEGER NOT NULL DEFAULT 0")
                rows = self.conn.execute("SELECT id, destination_kind, external_sites FROM series").fetchall()
                for sid, kind, sites in rows:
                    expected = expects_outside_participant({"destination_kind": kind,
                                                           "external_sites": sites})
                    self.conn.execute("UPDATE series SET outside_participant_expected = ? WHERE id = ?",
                                      (int(expected), sid))
            if "outside_participant_expected" not in {
                    r[1] for r in self.conn.execute("PRAGMA table_info(occurrences)")}:
                self.conn.execute("ALTER TABLE occurrences ADD COLUMN "
                                  "outside_participant_expected INTEGER NOT NULL DEFAULT 0")
                self.conn.execute("UPDATE occurrences SET outside_participant_expected = "
                                  "COALESCE((SELECT outside_participant_expected FROM series "
                                  "WHERE series.id = occurrences.series_id), 0)")

        except BaseException:
            self.conn.execute("ROLLBACK TO outside_participant_migration")
            self.conn.execute("RELEASE outside_participant_migration")
            raise
        else:
            self.conn.execute("RELEASE outside_participant_migration")

        # Legacy rows only know the series metadata available at upgrade.
        # The call session's actual destination remains stronger evidence.
        self.conn.execute("SAVEPOINT occurrence_destinations")
        try:
            columns = {r[1] for r in self.conn.execute("PRAGMA table_info(occurrences)")}
            for column, kind in (("vmr_alias", "TEXT"), ("destination_kind", "TEXT"),
                                 ("external_destination_id", "INTEGER"),
                                 ("external_mode", "TEXT"), ("external_sites", "TEXT"),
                                 ("destination_snapshot_source", "TEXT")):
                if column not in columns:
                    self.conn.execute(f"ALTER TABLE occurrences ADD COLUMN {column} {kind}")
            assignments = ", ".join(f"{column} = (SELECT {column} FROM series "
                                    "WHERE series.id = occurrences.series_id)"
                                    for column in ("vmr_alias", "destination_kind",
                                                   "external_destination_id", "external_mode", "external_sites"))
            self.conn.execute("UPDATE occurrences SET " + assignments + ", "
                              "destination_snapshot_source = 'legacy_series' "
                              "WHERE destination_snapshot_source IS NULL")
        except BaseException:
            self.conn.execute("ROLLBACK TO occurrence_destinations")
            self.conn.execute("RELEASE occurrence_destinations")
            raise
        else:
            self.conn.execute("RELEASE occurrence_destinations")

        # After the loop: on upgrade the column was just created. A shared
        # source_key would make the golden file ambiguous; NULLs are distinct
        # under a UNIQUE index, so un-keyed series coexist.
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_series_source_key "
            "ON series(source_key)")
        self._rebuild_call_sessions_autoincrement()
        self._backfill_call_log()
        if "lifecycle" in {row[1] for row in
                           self.conn.execute("PRAGMA table_info(vmrs)")}:
            self.conn.execute("ALTER TABLE vmrs DROP COLUMN lifecycle")

    def _backfill_call_log(self):
        """Fill the call log columns older rows left NULL, once.

        A session or leg with no dial direction was codec-dialled, except an
        external site, which only Pexip dials; a session with no destination
        kind is classified from its destination. Cheap when nothing is NULL.
        """
        self.conn.execute(
            "UPDATE call_sessions SET dial_direction = 'codec' "
            "WHERE dial_direction IS NULL")
        self.conn.execute(
            "UPDATE call_legs SET dial_direction = CASE "
            "WHEN external_destination IS NOT NULL "
            "AND external_destination != '' THEN 'pexip' "
            "ELSE COALESCE((SELECT s.dial_direction FROM call_sessions s "
            "WHERE s.id = call_legs.session_id), 'codec') END "
            "WHERE dial_direction IS NULL")
        rows = self.conn.execute(
            "SELECT id, destination FROM call_sessions "
            "WHERE destination_kind IS NULL").fetchall()
        for session_id, destination in rows:
            self.conn.execute(
                "UPDATE call_sessions SET destination_kind = ? WHERE id = ?",
                (classify(destination or ""), session_id))

    def _rebuild_call_sessions_autoincrement(self):
        """Give an older call_sessions table AUTOINCREMENT ids, once.

        The table is copied with its ids (columns the current schema no
        longer declares are dropped), and the id sequence starts above
        every id an older process could have handed out (the rows, the legs,
        the occurrences and the retired `last_session_id` reservation), so
        no id is ever issued twice. A no-op once the table has AUTOINCREMENT.
        """
        sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' "
            "AND name = 'call_sessions'").fetchone()[0]
        if "AUTOINCREMENT" in sql.upper():
            return
        old_columns = {row[1] for row in
                       self.conn.execute("PRAGMA table_info(call_sessions)")}
        create = self.SCHEMA.split(
            "CREATE TABLE IF NOT EXISTS call_sessions (", 1)[1].split(");", 1)[0]
        self.conn.execute("SAVEPOINT call_sessions_rebuild")
        try:
            self.conn.execute(
                f"CREATE TABLE call_sessions_new ({create})")
            # Only the columns the current schema declares; one an older
            # build left behind is dropped.
            listed = ", ".join(
                row[1] for row in
                self.conn.execute("PRAGMA table_info(call_sessions_new)")
                if row[1] in old_columns)
            self.conn.execute(
                f"INSERT INTO call_sessions_new ({listed}) "
                f"SELECT {listed} FROM call_sessions")
            self.conn.execute("DROP TABLE call_sessions")
            self.conn.execute(
                "ALTER TABLE call_sessions_new RENAME TO call_sessions")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_call_sessions_occurrence "
                "ON call_sessions(occurrence_id)")
            reserved = self.conn.execute(
                "SELECT value FROM settings WHERE key = 'last_session_id'"
            ).fetchone()
            try:
                reserved = int(reserved[0]) if reserved else 0
            except (TypeError, ValueError):
                reserved = 0
            highest = max(reserved, *(
                self.conn.execute(query).fetchone()[0] or 0 for query in (
                    "SELECT MAX(id) FROM call_sessions",
                    "SELECT MAX(session_id) FROM call_legs",
                    "SELECT MAX(session_id) FROM occurrences")))
            self.conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name IN ('call_sessions', 'call_sessions_new')")
            self.conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) "
                "VALUES ('call_sessions', ?)", (highest,))
            self.conn.execute(
                "DELETE FROM settings WHERE key = 'last_session_id'")
            self.conn.execute("RELEASE call_sessions_rebuild")
        except Exception:
            self.conn.execute("ROLLBACK TO call_sessions_rebuild")
            self.conn.execute("RELEASE call_sessions_rebuild")
            raise

    def _backfill_last_seen(self):
        """Re-derive last_seen from the poll history, once, on upgrade.

        The old value moves to last_polled first. Beyond the poll retention
        window last_seen is NULL: "never" is a fact, a wrong timestamp is not.
        """
        marks = ", ".join("?" for _ in UP_STATUSES)
        self.conn.execute("UPDATE devices_seen SET last_polled = last_seen")
        self.conn.execute(
            f"UPDATE devices_seen SET last_seen = ("
            f"  SELECT MAX(ts) FROM polls WHERE polls.device_name = "
            f"    devices_seen.device_name AND polls.status IN ({marks}))",
            UP_STATUSES)

    @contextmanager
    def locked(self):
        """Hold the lock across several statements; yields the connection.
        Reentrant, so a store method may call another inside it."""
        with self._lock:
            pending = self.conn.in_transaction
            try:
                yield self.conn
            except BaseException:
                # A failed standalone SQL statement can open an implicit
                # transaction even when it wrote no rows. Do not strand it
                # for the next request, or roll back a caller's transaction.
                if not pending and not self._transaction_depth:
                    self.conn.rollback()
                raise

    @contextmanager
    def transaction(self):
        """Own an atomic write, including commits requested by store helpers.

        The connection lock is held until completion. Nested transactions use
        savepoints, so a caught inner failure rolls back only its own writes.
        Callers must use :meth:`commit`, never ``conn.commit()``, while joining
        an owned transaction. Network work belongs after this context exits.
        """
        with self._lock:
            depth = self._transaction_depth
            if depth == 0:
                if self.conn.in_transaction:
                    raise RuntimeError("cannot own an uncommitted transaction")
                self.conn.execute("BEGIN IMMEDIATE")
            else:
                self.conn.execute(f"SAVEPOINT sentinel_{depth}")
            heartbeat_before = self._heartbeat_monotonic.copy()
            self._transaction_depth += 1
            try:
                yield self.conn
                if depth == 0:
                    self.conn.commit()
                else:
                    self.conn.execute(f"RELEASE SAVEPOINT sentinel_{depth}")
            except BaseException:
                # Health evidence participates in the same transaction as
                # its persisted row, even if a repeated wall clock writes
                # exactly the prior timestamp. Nested savepoints restore
                # only the observations they replaced.
                self._heartbeat_monotonic = heartbeat_before
                if depth == 0:
                    self.conn.rollback()
                else:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT sentinel_{depth}")
                    self.conn.execute(f"RELEASE SAVEPOINT sentinel_{depth}")
                raise
            finally:
                self._transaction_depth -= 1

    def commit(self):
        """Commit a standalone store write; the outer transaction owns others."""
        with self._lock:
            if not self._transaction_depth:
                self.conn.commit()

    def dict_cursor(self):
        """A cursor yielding sqlite3.Row, set on the cursor and never on the
        shared connection. Use it inside `locked()`."""
        cur = self.conn.cursor()
        cur.row_factory = self._sqlite3.Row
        return cur

    def register_schema(self, sql, migrations=()):
        """Create another module's tables on this database, then add each
        (table, column, ddl) column an older database lacks."""
        with self._lock:
            if self._transaction_depth:
                raise RuntimeError("schema registration inside a transaction")
            self.conn.executescript(sql)
            for table, column, ddl in migrations:
                cur = self.conn.execute(f"PRAGMA table_info({table})")
                if column not in {row[1] for row in cur.fetchall()}:
                    self.conn.execute(ddl)
            self.conn.commit()

    # -- settings key/value store ------------------------------------------

    def get_setting(self, key, default=None):
        with self._lock:
            cur = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = cur.fetchone()
            return row[0] if row is not None else default

    def set_setting(self, key, value):
        with self.locked():
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            self.commit()

    def delete_setting(self, key):
        with self.locked():
            self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            self.commit()

    # -- self-monitoring: heartbeats and backups --------------------------

    def record_heartbeat(self, component, ts=None, detail=None):
        """Record that `component` completed a pass. Written at the end of a
        pass, so a thread failing every run looks stopped. The default clock
        records UTC and current-process elapsed evidence. An explicit ts is
        historical/imported evidence and does not mark this process healthy."""
        observed = ts is None
        ts = ts or datetime.now(timezone.utc).isoformat()
        with self.locked():
            self.conn.execute(
                "INSERT INTO heartbeats (component, ts, detail) VALUES (?, ?, ?) "
                "ON CONFLICT(component) DO UPDATE SET ts = excluded.ts, "
                "detail = excluded.detail",
                (component, ts, detail)
            )
            self.commit()
            if observed:
                self._heartbeat_monotonic[component] = (ts, time.monotonic())
            else:
                self._heartbeat_monotonic.pop(component, None)
        return ts

    def heartbeat_age(self, component):
        """Process-local completed-pass age; persisted rows are not evidence
        that this process has completed a pass. Never persist monotonic values."""
        with self._lock:
            stamp = self._heartbeat_monotonic.get(component)
            if stamp is None:
                return None
            persisted = self.conn.execute(
                "SELECT ts FROM heartbeats WHERE component = ?", (component,)
            ).fetchone()
            # A surrounding transaction may have rolled the heartbeat back.
            if persisted is None or persisted[0] != stamp[0]:
                return None
            return max(0.0, time.monotonic() - stamp[1])

    def get_heartbeats(self):
        with self._lock:
            cur = self.conn.execute("SELECT component, ts, detail FROM heartbeats")
            return {row[0]: {"ts": row[1], "detail": row[2]}
                    for row in cur.fetchall()}

    def backup_to(self, path):
        """Write a consistent copy of the database to `path`; returns bytes.

        VACUUM INTO runs on a second short-lived connection, so it needs only
        a shared read lock and does not hold self._lock. An in-memory
        database has no file to reopen and copies under the lock.
        """
        path = Path(path)
        if path.exists():
            # VACUUM INTO refuses an existing file; say so in our own terms
            # rather than surfacing a bare OperationalError.
            raise FileExistsError(f"backup target already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            if self._transaction_depth:
                raise RuntimeError("backup inside a transaction")
            # VACUUM cannot run in a transaction; commit under the lock so the
            # second connection reads a consistent file.
            self.commit()

        if str(self.path) == ":memory:":
            # No file to reopen: copy through self.conn, under the lock.
            with self._lock:
                self.conn.execute("VACUUM INTO ?", (str(path),))
        else:
            src = self._sqlite3.connect(str(self.path))
            try:
                src.execute("VACUUM INTO ?", (str(path),))
            finally:
                src.close()
        return path.stat().st_size

    def close(self):
        with self._lock:
            self.conn.close()


