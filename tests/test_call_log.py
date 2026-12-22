"""Call log: session/leg persistence, restart rehydration, and history.

The point of persisting legs is twofold — per-room call history for
reporting, and letting a restarted process take back ownership of a call it
is still responsible for hanging up, using the real CallIds.
"""

import json
import threading
import unittest
from datetime import datetime
from pathlib import Path

from sentinel.codec import CodecCommandError
from sentinel.call_origin import capture_origin
from sentinel.db import DB
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_DIALING,
    LEG_DISCONNECTED,
    LEG_FAILED,
    Orchestrator,
    SESSION_ACTIVE,
    SESSION_DISCONNECTED,
    SESSION_PARTIAL,
)
from sentinel.scheduler import SchedulerThread

from fixtures import (add_occurrence, local_clock, make_config, make_service,
                      seed_session)
from test_orchestrator import FakeCodec, FakePexip, fast_clock
from helpers import CallListCodec


class CallLogTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(sip=True, dial_direction="codec")
        self.codec = FakeCodec()
        self.log = []

    def tearDown(self):
        self.db.close()

    def orchestrator(self, pexip=None):
        sleep_fn, monotonic_fn = fast_clock()
        return Orchestrator(self.config, self.codec, self.db, self.log.append,
                            pexip_client=pexip, sleep_fn=sleep_fn,
                            monotonic_fn=monotonic_fn)

    def legs_by_room(self, session_id):
        return {leg["device_name"]: leg
                for leg in self.db.calls.session_legs(session_id)}

    def persist_origin(self, session_id):
        names = self.legs_by_room(session_id)
        origin = capture_origin(self.config, [dev for dev in self.config.devices if dev.name in names])
        with self.db.transaction():
            self.db.conn.execute('UPDATE call_sessions SET origin_runtime = ? WHERE id = ?',
                                 (json.dumps(origin), session_id))

    @staticmethod
    def drain_orchestrator_threads(timeout=5):
        """Wait out the background dial/disconnect threads.

        The scheduler calls connect_now() in its default background mode, so
        a tick returns before any codec has been touched. The fake codec is
        instant and sleep is stubbed, so this settles immediately."""
        for thread in threading.enumerate():
            if thread.name.startswith(("SentinelConnect", "SentinelDisc")):
                thread.join(timeout=timeout)


class PersistenceTests(CallLogTestCase):
    def test_session_and_legs_are_written_before_dialing(self):
        recorded = {}
        original = self.db.calls.record_session

        def spy(session_id, *args, **kwargs):
            recorded["at_dial_time"] = self.codec.dialed == []
            return original(session_id, *args, **kwargs)
        self.db.calls.record_session = spy

        orch = self.orchestrator()
        self.codec.set("Room A")
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        # The row has to exist before any codec is touched, or a crash
        # mid-dial leaves no record that a room may be in a call.
        self.assertTrue(recorded["at_dial_time"])

    def test_connected_leg_outcome_is_persisted(self):
        orch = self.orchestrator(pexip=FakePexip())
        self.codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)

        leg = self.legs_by_room(sid)["Room A"]
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertEqual(leg["codec_call_id"], "42")
        self.assertEqual(leg["pexip_verified"], 1)
        self.assertIsNotNone(leg["connected_at"])

    def test_failed_leg_records_the_error(self):
        orch = self.orchestrator()
        self.codec.set("Room A", dial_ok=False)
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)

        leg = self.legs_by_room(sid)["Room A"]
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertIn("rejected", leg["last_error"])
        self.assertEqual(leg["attempts"], 2)

    def test_session_state_is_persisted(self):
        orch = self.orchestrator()
        self.codec.set("Room A")
        self.codec.set("Room B", dial_ok=False)
        sid = orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                               background=False)
        rows = self.db.calls.load_open_sessions()
        self.assertEqual([r["id"] for r in rows], [sid])
        self.assertEqual(rows[0]["state"], SESSION_PARTIAL)

    def test_disconnect_closes_the_session_out(self):
        orch = self.orchestrator()
        self.codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        orch.disconnect(sid, background=False)

        # No longer open, so a later restart will not try to reclaim it.
        self.assertEqual(self.db.calls.load_open_sessions(), [])
        leg = self.legs_by_room(sid)["Room A"]
        self.assertEqual(leg["state"], LEG_DISCONNECTED)
        self.assertIsNotNone(leg["disconnected_at"])

    def test_call_id_is_persisted_before_verification_completes(self):
        # A crash inside the verify loop must still leave a CallId behind.
        self.codec.set("Room A", dial_ok=True, connects=False)
        seen = []
        original = self.db.calls.update_leg

        def spy(session_id, device_name, **fields):
            if fields.get("codec_call_id"):
                seen.append(fields["state"])
            return original(session_id, device_name, **fields)
        self.db.calls.update_leg = spy

        orch = self.orchestrator()
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertIn(LEG_DIALING, seen)


class LegCollisionTests(CallLogTestCase):
    """A second leg for the same room in a session raises rather than
    re-pointing the historical row at a new call."""

    def test_a_duplicate_leg_raises(self):
        seed_session(self.db, 1, "12345@example.org",
                     "2026-01-15T09:00:00", "active")
        self.db.calls.record_leg(1, "Room A", "connected")
        with self.assertRaises(Exception):  # noqa: B017 -- any refusal passes
            self.db.calls.record_leg(1, "Room A", "pending")


class RestoreTests(CallLogTestCase):
    def _crash_and_restart(self):
        """Simulate a restart: a new Orchestrator over the same database."""
        return self.orchestrator()

    def test_connected_session_is_reclaimed_with_its_call_id(self):
        orch = self.orchestrator()
        self.codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)

        revived = self._crash_and_restart()
        self.assertEqual(revived.restore_sessions(), [sid])
        self.assertTrue(revived.has_session(sid))
        self.assertEqual(revived.session_state(sid), SESSION_ACTIVE)

        # And the teardown now uses the real CallId rather than a blind sweep.
        self.codec.disconnected.clear()
        revived.disconnect(sid, background=False)
        self.assertEqual(self.codec.disconnected, [("Room A", "42")])

    def test_legs_caught_mid_dial_are_closed_out_as_failed(self):
        seed_session(self.db, 900, "dl@x", "2026-01-15T09:00:00", "connecting")
        self.db.calls.record_leg(900, "Room A", LEG_DIALING)
        self.persist_origin(900)

        orch = self.orchestrator()
        orch.restore_sessions()
        leg = self.legs_by_room(900)["Room A"]
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertIn("restart", leg["last_error"])

    def test_mid_dial_leg_with_a_call_id_is_still_swept(self):
        # The dangerous case: we dialed, the process died before we learned
        # the outcome, and the room may well be in the call.
        seed_session(self.db, 901, "dl-test@example.org",
                     "2026-01-15T09:00:00", "connecting")
        self.db.calls.record_leg(901, "Room A", LEG_DIALING)
        self.db.calls.update_leg(901, "Room A", state=LEG_DIALING, codec_call_id="77")
        self.persist_origin(901)

        self.codec = CallListCodec()
        self.codec.calls["Room A"] = [("77", "dl-test@example.org", "Connected")]
        orch = self.orchestrator()
        orch.restore_sessions()
        orch.disconnect(901, background=False)
        self.assertEqual(self.codec.disconnected, [("Room A", "77")])

    def test_rejected_owned_call_id_stays_unconfirmed_without_disconnect_all(self):
        calls = []

        def picky_disconnect(device, call_id=None):
            calls.append((device.name, call_id))
            if call_id is not None:
                raise CodecCommandError("no such call")
            return True
        self.codec = CallListCodec()
        self.codec.calls['Room A'] = [('stale', 'dl-test@example.org', 'Connected')]
        self.codec.disconnect_call = picky_disconnect

        seed_session(self.db, 902, "dl-test@example.org",
                     "2026-01-15T09:00:00", "active")
        self.db.calls.record_leg(902, "Room A", LEG_CONNECTED)
        self.db.calls.update_leg(902, "Room A", state=LEG_CONNECTED, codec_call_id="stale")
        self.persist_origin(902)

        orch = self.orchestrator()
        orch.restore_sessions()
        orch.disconnect(902, background=False)
        self.assertEqual(calls, [("Room A", "stale")])
        self.assertEqual(self.legs_by_room(902)["Room A"]["state"], LEG_CONNECTED)
        self.assertEqual(orch.session_state(902), 'disconnect_failed')

    def test_closed_sessions_are_not_reclaimed(self):
        orch = self.orchestrator()
        self.codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        orch.disconnect(sid, background=False)
        self.assertEqual(self._crash_and_restart().restore_sessions(), [])

    def test_new_session_ids_do_not_collide_with_restored_ones(self):
        orch = self.orchestrator()
        self.codec.set("Room A")
        old = orch.connect_now(["Room A"], "dl@x", background=False)

        revived = self._crash_and_restart()
        revived.restore_sessions()
        new = revived.connect_now(["Room A"], "dl@x", background=False)
        self.assertNotEqual(new, old)
        self.assertGreater(new, old)


class HistoryTests(CallLogTestCase):
    def _scheduled_call(self, occurrence_id, connects=True):
        orch = self.orchestrator()
        self.codec.set("Room A", connects=connects)
        return orch.connect_now(["Room A"], "12345@example.org",
                                background=False, occurrence_id=occurrence_id)

    def _series_and_occurrence(self, date="2026-01-15"):
        series_id = self.db.schedule.insert_series(
            "Algebra 2", "12345@example.org", "09:00", "10:00", "3",
            date, date, json.dumps(["Room A"]))
        add_occurrence(self.db, series_id, date)
        return self.db.schedule.get_occurrences(date, date)[0]["occurrence_id"]

    def test_occurrence_detail_reports_per_room_outcomes(self):
        occ_id = self._series_and_occurrence()
        sid = self._scheduled_call(occ_id)

        detail = self.db.calls.occurrence_detail(occ_id)
        self.assertEqual(detail["name"], "Algebra 2")
        self.assertEqual(detail["session"]["id"], sid)
        self.assertEqual([leg["device_name"] for leg in detail["legs"]], ["Room A"])
        self.assertEqual(detail["legs"][0]["state"], LEG_CONNECTED)

    def test_history_survives_deleting_the_series(self):
        occ_id = self._series_and_occurrence()
        self._scheduled_call(occ_id)
        series_id = self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["series_id"]
        self.db.schedule.update_occurrence_status(occ_id, "completed")

        self.db.schedule.deactivate_series(series_id, today="2026-01-15")
        detail = self.db.calls.occurrence_detail(occ_id)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["name"], "Algebra 2")
        self.assertEqual(len(detail["legs"]), 1)

    def test_leg_failure_counts_group_by_room(self):
        occ_id = self._series_and_occurrence()
        self.codec.set("Room A", dial_ok=False)
        orch = self.orchestrator()
        orch.connect_now(["Room A"], "12345@example.org",
                         background=False, occurrence_id=occ_id)

        counts = self.db.calls.leg_failure_counts("2026-01-01", "2026-12-31")
        self.assertEqual(counts, [("Room A", 1)])

    def test_unknown_occurrence_detail_is_none(self):
        self.assertIsNone(self.db.calls.occurrence_detail(4242))

    def test_adhoc_sessions_have_no_occurrence(self):
        orch = self.orchestrator()
        self.codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl@x", background=False)
        self.assertIsNone(self.db.calls.load_open_sessions()[0]["occurrence_id"])
        del sid


class SchedulerRestartTests(CallLogTestCase):
    """End to end: scheduler + real orchestrator across a process restart."""

    DATE = "2026-01-15"

    def _scheduled_series(self):
        series_id = self.db.schedule.insert_series(
            "Algebra 2", "12345@example.org", "09:00", "10:00", "3",
            self.DATE, self.DATE, json.dumps(["Room A"]))
        add_occurrence(self.db, series_id, self.DATE)
        return self.db.schedule.get_occurrences(self.DATE, self.DATE)[0]["occurrence_id"]

    def _scheduler(self, orch, clock):
        sched = SchedulerThread(self.db, orch, self.log.append,
                                now_fn=local_clock(lambda: clock[0]))
        sched._materialized_date = self.DATE      # no real-clock expansion
        return sched

    def test_class_interrupted_by_a_restart_is_hung_up_with_its_call_id(self):
        self._scheduled_series()
        self.codec.set("Room A")
        clock = [datetime(2026, 1, 15, 9, 0)]

        # The class starts under the first process.
        first = self.orchestrator()
        self._scheduler(first, clock).tick()
        self.drain_orchestrator_threads()
        self.assertEqual(len(self.codec.dialed), 1)

        # The service restarts mid-class.
        second = self.orchestrator()
        second.restore_sessions()
        sched = self._scheduler(second, clock)
        self.codec.disconnected.clear()

        clock[0] = datetime(2026, 1, 15, 10, 0)
        sched.tick()
        self.drain_orchestrator_threads()

        # Hung up by CallId, not the blind disconnect-all sweep that was the
        # only option before the call log was persisted.
        self.assertEqual(self.codec.disconnected, [("Room A", "42")])
        status = self.db.schedule.get_occurrences(self.DATE, self.DATE)[0]["status"]
        self.assertEqual(status, "completed")

    def test_the_occurrence_keeps_its_leg_history_after_the_restart(self):
        occ_id = self._scheduled_series()
        self.codec.set("Room A")
        clock = [datetime(2026, 1, 15, 9, 0)]

        first = self.orchestrator()
        self._scheduler(first, clock).tick()
        self.drain_orchestrator_threads()

        second = self.orchestrator()
        second.restore_sessions()
        clock[0] = datetime(2026, 1, 15, 10, 0)
        self._scheduler(second, clock).tick()
        self.drain_orchestrator_threads()

        detail = self.db.calls.occurrence_detail(occ_id)
        self.assertEqual(detail["session"]["state"], SESSION_DISCONNECTED)
        self.assertEqual(detail["legs"][0]["state"], LEG_DISCONNECTED)
        self.assertEqual(detail["legs"][0]["codec_call_id"], "42")


class ServiceStartupTests(unittest.TestCase):
    def test_service_starts_with_a_call_to_reclaim(self):
        """Regression: SentinelService logs during construction when there is
        a session to restore, which is the one startup where it matters. The
        log ring was being created after the orchestrator, so the service
        crashed on boot in exactly that case — every other start was fine,
        which is why nothing caught it."""
        db = DB(Path(":memory:"))
        seed_session(db, 4242, "12345@example.org", "2026-01-15T09:00:00",
                     "active", None)
        db.calls.record_leg(4242, "Room A", LEG_CONNECTED)

        service = make_service(make_config(sip=True, dial_direction="codec"), db)
        self.assertTrue(service.orchestrator.has_session(4242))
        self.assertTrue(service.orchestrator.stop())
        db.close()


class MigrationTests(unittest.TestCase):
    def test_existing_database_without_active_column_is_upgraded(self):
        import sqlite3
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            # A database created before soft delete existed. CREATE TABLE IF
            # NOT EXISTS would leave this schema in place forever.
            conn = sqlite3.connect(str(path))
            conn.executescript("""
                CREATE TABLE series (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL, vmr_alias TEXT NOT NULL,
                    start_time TEXT NOT NULL, end_time TEXT NOT NULL,
                    days_of_week TEXT NOT NULL, start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL, participants TEXT NOT NULL);
                INSERT INTO series (name, vmr_alias, start_time, end_time,
                    days_of_week, start_date, end_date, participants)
                VALUES ('Legacy', '1@x', '09:00', '10:00', '0',
                        '2026-01-01', '2026-06-01', '["Room A"]');
            """)
            conn.commit()
            conn.close()

            db = DB(path)
            rows = db.schedule.list_series()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["active"], 1)   # existing series stay live
            db.schedule.deactivate_series(rows[0]["id"], today="2026-01-15")
            self.assertEqual(db.schedule.list_series(), [])
            db.close()

    def test_call_legs_schema_matches_between_fresh_and_migrated_db(self):
        # F28: call_legs.school was added via _migrate but missing from
        # SCHEMA, so a fresh database's SCHEMA string no longer described
        # the table truthfully. Migrations converged correctly regardless —
        # this pins that convergence rather than just the migration path.
        import sqlite3
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(legacy_path))
            conn.executescript("""
                CREATE TABLE call_legs (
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
                    UNIQUE(session_id, device_name)
                );
            """)
            conn.commit()
            conn.close()

            legacy_db = DB(legacy_path)
            fresh_db = DB(Path(tmp) / "fresh.db")
            try:
                legacy_cols = {r[1] for r in
                              legacy_db.conn.execute("PRAGMA table_info(call_legs)")}
                fresh_cols = {r[1] for r in
                             fresh_db.conn.execute("PRAGMA table_info(call_legs)")}
                self.assertEqual(legacy_cols, fresh_cols)
                self.assertIn("school", fresh_cols)
            finally:
                legacy_db.close()
                fresh_db.close()


class SessionIdMigrationTests(unittest.TestCase):
    """An older database's call_sessions gains AUTOINCREMENT ids at start."""

    OLD_SCHEMA = """
        CREATE TABLE call_sessions (
            id INTEGER PRIMARY KEY, destination TEXT NOT NULL,
            created_at TEXT NOT NULL, state TEXT NOT NULL,
            occurrence_id INTEGER, ended_at TEXT, destination_kind TEXT,
            auto_reconnect INTEGER NOT NULL DEFAULT 1, dial_direction TEXT);
        CREATE INDEX idx_call_sessions_occurrence
            ON call_sessions(occurrence_id);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO call_sessions (id, destination, created_at, state,
                                   occurrence_id, dial_direction)
        VALUES (1001, '12345@example.org', '2026-10-01T09:00:00',
                'disconnected', 7, 'codec'),
               (1002, '12345@example.org', '2026-10-02T09:00:00',
                'active', 8, 'pexip');
        INSERT INTO settings (key, value) VALUES ('last_session_id', '2000');
    """

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "old.db"

    def _old_database(self, schema):
        import sqlite3
        conn = sqlite3.connect(str(self.path))
        conn.executescript(schema)
        conn.commit()
        conn.close()

    def _open(self):
        db = DB(self.path)
        self.addCleanup(db.close)
        return db

    def _table_sql(self, db):
        return db.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'call_sessions'"
        ).fetchone()[0]

    def test_rows_keep_their_ids_and_the_table_gains_autoincrement(self):
        self._old_database(self.OLD_SCHEMA)
        db = self._open()
        self.assertIn("AUTOINCREMENT", self._table_sql(db).upper())
        rows = db.conn.execute(
            "SELECT id, state, occurrence_id, dial_direction "
            "FROM call_sessions ORDER BY id").fetchall()
        self.assertEqual(rows, [(1001, "disconnected", 7, "codec"),
                                (1002, "active", 8, "pexip")])
        self.assertEqual(
            [r["id"] for r in db.calls.load_open_sessions()], [1002])

    def test_new_ids_start_above_every_id_an_older_process_reserved(self):
        self._old_database(self.OLD_SCHEMA)
        db = self._open()
        sid = db.calls.record_session("1@example.org", "2026-11-03T09:00:00",
                                      "connecting")
        self.assertGreater(sid, 2000)
        self.assertIsNone(db.get_setting("last_session_id"))

    def test_new_ids_start_above_a_leg_whose_session_row_is_gone(self):
        self._old_database(self.OLD_SCHEMA.replace("'2000'", "'0'") + """
            CREATE TABLE call_legs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL, device_name TEXT NOT NULL,
                state TEXT NOT NULL);
            INSERT INTO call_legs (session_id, device_name, state)
            VALUES (1500, 'Room A', 'disconnected');
        """)
        db = self._open()
        sid = db.calls.record_session("1@example.org", "2026-11-03T09:00:00",
                                      "connecting")
        self.assertEqual(sid, 1501)

    def test_a_column_the_schema_no_longer_declares_is_dropped(self):
        self._old_database(self.OLD_SCHEMA.replace(
            "dial_direction TEXT);",
            "dial_direction TEXT, retired_column TEXT DEFAULT 'x');"))
        db = self._open()
        self.assertIn("AUTOINCREMENT", self._table_sql(db).upper())
        columns = {row[1] for row in
                   db.conn.execute("PRAGMA table_info(call_sessions)")}
        self.assertNotIn("retired_column", columns)
        rows = db.conn.execute(
            "SELECT id, state, occurrence_id FROM call_sessions ORDER BY id"
        ).fetchall()
        self.assertEqual(rows, [(1001, "disconnected", 7), (1002, "active", 8)])
        self.assertGreater(
            db.calls.record_session("1@example.org", "2026-11-03T09:00:00",
                                    "connecting"), 2000)

    def test_a_second_start_changes_nothing(self):
        self._old_database(self.OLD_SCHEMA)
        first = DB(self.path)
        sid = first.calls.record_session("1@example.org", "2026-11-03T09:00:00",
                                         "connecting")
        sql = self._table_sql(first)
        first.close()
        db = self._open()
        self.assertEqual(self._table_sql(db), sql)
        self.assertEqual(
            db.conn.execute("SELECT COUNT(*) FROM call_sessions").fetchone(),
            (3,))
        self.assertGreater(
            db.calls.record_session("1@example.org", "2026-11-03T10:00:00",
                                    "connecting"), sid)

    def test_ids_are_not_reused_after_the_newest_row_is_deleted(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        first = db.calls.record_session("1@example.org", "2026-11-03T09:00:00",
                                        "connecting")
        db.conn.execute("DELETE FROM call_sessions WHERE id = ?", (first,))
        self.assertGreater(
            db.calls.record_session("1@example.org", "2026-11-03T10:00:00",
                                    "connecting"), first)


class CallLogBackfillTests(unittest.TestCase):
    """Rows written before the dial-direction and destination-kind columns
    are filled in once at startup, so restore reads them as written."""

    OLD = """
        CREATE TABLE call_sessions (
            id INTEGER PRIMARY KEY, destination TEXT NOT NULL,
            created_at TEXT NOT NULL, state TEXT NOT NULL,
            occurrence_id INTEGER, ended_at TEXT);
        CREATE TABLE call_legs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL, device_name TEXT NOT NULL,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            codec_call_id TEXT, pexip_participant_id TEXT,
            pexip_verified INTEGER NOT NULL DEFAULT 0, connected_at TEXT,
            disconnected_at TEXT, last_error TEXT, note TEXT,
            UNIQUE(session_id, device_name));
        INSERT INTO call_sessions (id, destination, created_at, state)
        VALUES (5, '12345@example.org', '2026-01-15T09:00:00', 'active'),
               (6, '81234567890@zoomcrc.com', '2026-01-15T09:00:00', 'active');
        INSERT INTO call_legs (session_id, device_name, state, codec_call_id)
        VALUES (5, 'Room A', 'connected', '3'),
               (6, 'Room A', 'connected', '4');
    """

    def setUp(self):
        import sqlite3
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "old.db"
        conn = sqlite3.connect(str(self.path))
        conn.executescript(self.OLD)
        conn.commit()
        conn.close()

    def _open(self):
        db = DB(self.path)
        self.addCleanup(db.close)
        return db

    def _sessions(self, db):
        return {r["id"]: r for r in db.calls.load_open_sessions()}

    def test_old_sessions_read_as_codec_dialled_with_a_kind(self):
        sessions = self._sessions(self._open())
        self.assertEqual(sessions[5]["dial_direction"], "codec")
        self.assertEqual(sessions[5]["destination_kind"], "vmr")
        self.assertEqual(sessions[6]["destination_kind"], "external")
        self.assertEqual([leg["dial_direction"] for leg in sessions[5]["legs"]],
                         ["codec"])

    def test_an_external_site_leg_reads_as_pexip_dialled(self):
        import sqlite3
        conn = sqlite3.connect(str(self.path))
        conn.execute("ALTER TABLE call_legs ADD COLUMN external_destination TEXT")
        conn.execute(
            "INSERT INTO call_legs (session_id, device_name, state, "
            "external_destination) VALUES (5, 'College', 'connected', "
            "'college@example.org')")
        conn.commit()
        conn.close()
        legs = {leg["device_name"]: leg["dial_direction"]
                for leg in self._sessions(self._open())[5]["legs"]}
        self.assertEqual(legs, {"Room A": "codec", "College": "pexip"})

    def test_a_restored_legacy_session_without_origin_requires_manual_cleanup(self):
        db = self._open()
        codec = FakeCodec()
        pexip = FakePexip(sees_participants=True)
        config = make_config(sip=True, dial_direction="pexip")
        orch = Orchestrator(config, codec, db, lambda m: None,
                            pexip_client=pexip)
        orch.restore_sessions()
        session = orch.session(5)
        self.assertEqual(session.dial_direction, "codec")
        self.assertEqual(session.legs[0].dial_direction, "codec")

        orch.disconnect(5, background=False)
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.participant_disconnects, [])
        self.assertEqual(orch.session_state(5), 'disconnect_failed')
        self.assertIsNone(db.calls.session_detail(5)['origin_runtime'])

    def test_a_second_start_changes_nothing(self):
        first = self._sessions(self._open())
        self.assertEqual(self._sessions(self._open()), first)


if __name__ == "__main__":
    unittest.main()
