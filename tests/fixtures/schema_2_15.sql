-- Core DB.SCHEMA from v2.15.0.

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
        source_key TEXT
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
        dial_direction TEXT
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
