"""The DB core against SQLite: connection, settings, schema migrations
and backups, plus format_age. The stores have their own test_store_*."""

import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

from sentinel.timeutil import format_age
from sentinel.db import DB


class DBTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_parse_json_list_is_defensive_in_both_directions(self):
        # #180: the one parser behind participants/external_sites columns.
        from sentinel.db import parse_json_list
        self.assertEqual(parse_json_list('["Room A"]'), ["Room A"])
        self.assertEqual(parse_json_list(["Room A"]), ["Room A"])
        self.assertIsNone(parse_json_list("not json"))
        self.assertIsNone(parse_json_list(None))
        self.assertIsNone(parse_json_list('{"a": 1}'))   # a dict is not a list

    def test_settings_roundtrip_and_default(self):
        self.assertEqual(self.db.get_setting("muted", "0"), "0")
        self.db.set_setting("muted", "1")
        self.assertEqual(self.db.get_setting("muted"), "1")
        self.db.set_setting("muted", "0")
        self.assertEqual(self.db.get_setting("muted"), "0")

    def test_wal_mode_and_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_db = DB(Path(tmp_dir) / "test.db")
            try:
                journal_mode = file_db.conn.execute("PRAGMA journal_mode").fetchone()[0]
                busy_timeout = file_db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(journal_mode.lower(), "wal")
                self.assertEqual(busy_timeout, 5000)
            finally:
                file_db.close()

    def test_concurrent_threads_reading_and_writing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_db = DB(Path(tmp_dir) / "test_concurrent.db")
            try:
                errors = []
                now = datetime.now()

                def worker(device_id):
                    try:
                        for i in range(20):
                            ts = (now + timedelta(seconds=i)).isoformat()
                            file_db.fleet.record_poll(f"dev_{device_id}", ts, "OK", 10 + i)
                            file_db.fleet.upsert_seen(f"dev_{device_id}", ts, "OK")
                            file_db.set_setting(f"key_{device_id}", f"val_{i}")
                            _ = file_db.get_setting(f"key_{device_id}")
                            _ = file_db.fleet.uptime_pct(f"dev_{device_id}", 24)
                    except Exception as e:
                        errors.append(e)

                threads = [threading.Thread(target=worker, args=(t,), name=f"dev_{t}")
                           for t in range(5)]
                for t in threads:
                    t.start()
                # Bounded join, then *assert* the workers finished (#299). The
                # bound is here so a genuine deadlock in the store fails CI
                # instead of hanging it forever -- but a bare join(timeout=...)
                # contradicts the last_seen assertion below, which only holds if
                # every worker got all the way to i == 19: the timeout permits
                # exactly the outcome the assertion forbids. On a loaded
                # windows-latest runner dev_0 had only reached i == 17 when the
                # old 5 s expired, and the failure surfaced as a baffling
                # two-second timestamp mismatch instead of "a thread was too
                # slow". So do not reinstate a bare join here. One shared
                # deadline rather than a per-thread timeout keeps the worst case
                # at WORKER_DEADLINE rather than five times it, and the budget is
                # deliberately far larger than the ~1 s this takes on a healthy
                # machine -- it exists to catch a hang, not to time the DB.
                WORKER_DEADLINE = 60.0
                deadline = time.monotonic() + WORKER_DEADLINE
                for t in threads:
                    t.join(timeout=max(0.0, deadline - time.monotonic()))
                unfinished = [t.name for t in threads if t.is_alive()]
                self.assertEqual(
                    unfinished, [],
                    f"worker thread(s) {unfinished} did not finish within "
                    f"{WORKER_DEADLINE}s -- the assertions below cannot say "
                    "anything about concurrent access until every worker has "
                    "run its 20 iterations")

                self.assertEqual(errors, [])
                self.assertEqual(file_db.fleet.last_seen("dev_0"), (now + timedelta(seconds=19)).isoformat())
            finally:
                file_db.close()


class AutoReconnectMigrationTests(unittest.TestCase):
    """#114: an existing database must come up with auto-reconnect enabled
    on every series and session it already has, which is exactly what those
    rows did before the column existed."""

    def _open_old_shape(self, path):
        """A database whose series/call_sessions tables predate the column."""
        import sqlite3
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE series (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL, vmr_alias TEXT NOT NULL, "
            "start_time TEXT NOT NULL, end_time TEXT NOT NULL, "
            "days_of_week TEXT NOT NULL, start_date TEXT NOT NULL, "
            "end_date TEXT NOT NULL, participants TEXT NOT NULL, "
            "active INTEGER NOT NULL DEFAULT 1)")
        conn.execute(
            "INSERT INTO series (name, vmr_alias, start_time, end_time, "
            "days_of_week, start_date, end_date, participants) "
            "VALUES ('Old Class', '12345', '09:00', '10:00', '0', "
            "'2026-01-01', '2026-06-01', '[\"Room A\"]')")
        conn.execute(
            "CREATE TABLE call_sessions (id INTEGER PRIMARY KEY, "
            "destination TEXT NOT NULL, created_at TEXT NOT NULL, "
            "state TEXT NOT NULL, occurrence_id INTEGER, ended_at TEXT)")
        conn.execute(
            "INSERT INTO call_sessions (id, destination, created_at, state) "
            "VALUES (7, '12345@example.org', '2026-01-01T09:00:00', 'active')")
        conn.commit()
        conn.close()

    def test_existing_rows_migrate_to_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._open_old_shape(path)

            db = DB(path)
            try:
                self.assertEqual(db.schedule.get_series(1)["auto_reconnect"], 1)
                row = next(r for r in db.calls.load_open_sessions() if r["id"] == 7)
                self.assertEqual(row["auto_reconnect"], 1)
            finally:
                db.close()

    def test_an_existing_session_reads_as_codec_dialled(self):
        # #338: a session written when only the codec dialled. The
        # migration must not stamp today's default onto history.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._open_old_shape(path)

            db = DB(path)
            try:
                row = next(r for r in db.calls.load_open_sessions() if r["id"] == 7)
                self.assertEqual(row["dial_direction"], "codec")
            finally:
                db.close()

    def test_an_existing_series_has_no_layout_of_its_own(self):
        # #116: NULL means "use the configured default", so an old series
        # needs no backfill and no guess about what layout it meant.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._open_old_shape(path)

            db = DB(path)
            try:
                self.assertIsNone(db.schedule.get_series(1)["host_view"])
                db.schedule.update_series(1, "Old Class", "12345", "09:00", "10:00",
                                          "0", "2026-01-01", "2026-06-01",
                                          '["Room A"]', today="2026-01-01",
                                          host_view="four_mains_zero_pips")
                self.assertEqual(db.schedule.get_series(1)["host_view"],
                                 "four_mains_zero_pips")
            finally:
                db.close()


class LastSeenMigrationTests(unittest.TestCase):
    """#212: on upgrade, every stored last_seen is really a last-polled
    timestamp. Leaving them alone would leave a room that has been down for
    months claiming it was seen at upgrade time — permanently, since the
    column stops advancing the moment the meaning changes."""

    UP = "2026-03-01T08:00:00"
    DOWN = "2026-03-08T08:00:00"

    def _old_shape(self, path):
        """A devices_seen table from before last_polled existed, with the
        poll history that says what really happened."""
        import sqlite3
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE devices_seen (device_name TEXT PRIMARY KEY, "
            "first_seen TEXT, last_seen TEXT, last_status TEXT)")
        conn.execute(
            "CREATE TABLE polls (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "device_name TEXT NOT NULL, ts TEXT NOT NULL, "
            "status TEXT NOT NULL, latency_ms INTEGER)")
        # A room last actually up a week before the last poll of it.
        conn.execute(
            "INSERT INTO devices_seen VALUES ('Dead Room', ?, ?, 'DOWN')",
            (self.UP, self.DOWN))
        for ts, status in ((self.UP, "OK"), (self.DOWN, "DOWN")):
            conn.execute("INSERT INTO polls (device_name, ts, status) "
                         "VALUES ('Dead Room', ?, ?)", (ts, status))
        # A room with no up poll on file at all.
        conn.execute(
            "INSERT INTO devices_seen VALUES ('Never Up', ?, ?, 'DOWN')",
            (self.DOWN, self.DOWN))
        conn.execute("INSERT INTO polls (device_name, ts, status) "
                     "VALUES ('Never Up', ?, 'DOWN')", (self.DOWN,))
        conn.commit()
        conn.close()

    def test_last_seen_is_rederived_from_the_poll_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._old_shape(path)
            db = DB(path)
            try:
                self.assertEqual(db.fleet.last_seen("Dead Room"), self.UP)
                # The old value is not lost, it just moves to the column
                # whose name it was always telling the truth about.
                self.assertEqual(db.fleet.last_polled("Dead Room"), self.DOWN)
            finally:
                db.close()

    def test_no_up_poll_on_file_reads_as_never(self):
        """"Never" is a fact; a wrong timestamp is not."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._old_shape(path)
            db = DB(path)
            try:
                self.assertIsNone(db.fleet.last_seen("Never Up"))
                self.assertEqual(db.fleet.last_polled("Never Up"), self.DOWN)
            finally:
                db.close()

    def test_the_backfill_does_not_run_twice(self):
        """Reopening must not re-derive from a poll table that has since
        been pruned, which would blank a perfectly good last_seen."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._old_shape(path)
            DB(path).close()

            db = DB(path)
            try:
                db.conn.execute("DELETE FROM polls")
                db.conn.commit()
            finally:
                db.close()

            db = DB(path)
            try:
                self.assertEqual(db.fleet.last_seen("Dead Room"), self.UP)
            finally:
                db.close()


class BackupLockScopeTests(unittest.TestCase):
    """F16: VACUUM INTO sat inside self._lock, which every other DB method
    also takes — so the poller/scheduler/`/healthz` all stalled for the
    whole copy, neutralising the reason VACUUM INTO (a non-blocking backup)
    was chosen in the first place. Only reproducible against a file-backed
    DB — an in-memory one has no second connection to open."""

    def test_a_write_proceeds_while_a_file_backed_backup_is_in_flight(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = DB(Path(tmp.name) / "sentinel_history.db")
        self.addCleanup(db.close)
        db.fleet.record_event("Room A", "2026-01-15T09:00:00", "transition")

        entered = threading.Event()
        release = threading.Event()
        original_connect = db._sqlite3.connect

        def blocking_connect(*args, **kwargs):
            entered.set()
            release.wait(timeout=5)
            return original_connect(*args, **kwargs)

        db._sqlite3.connect = blocking_connect
        self.addCleanup(setattr, db._sqlite3, "connect", original_connect)

        backup_path = Path(tmp.name) / "backup.db"
        t = threading.Thread(target=db.backup_to, args=(backup_path,))
        t.start()
        self.addCleanup(t.join, 5)
        self.assertTrue(entered.wait(timeout=2),
                        "backup_to never reached its second connection")

        # If backup_to were still holding self._lock here (the bug), this
        # write would hang until backup_to finished — release() below would
        # never fire in time and the thread join would time out.
        wrote = threading.Event()

        def write():
            db.fleet.record_event("Room A", "2026-01-15T09:05:00", "transition")
            wrote.set()

        writer = threading.Thread(target=write)
        writer.start()
        self.assertTrue(wrote.wait(timeout=2),
                        "a concurrent write was blocked by an in-flight backup")
        writer.join(timeout=2)

        release.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())


class FormatAgeTests(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(format_age(timedelta(seconds=30)), "<1m")
        self.assertEqual(format_age(timedelta(minutes=47)), "47m")
        self.assertEqual(format_age(timedelta(hours=2, minutes=14)), "2h14m")
        self.assertEqual(format_age(timedelta(hours=3)), "3h")
        self.assertEqual(format_age(timedelta(days=3, hours=2)), "3d2h")
        self.assertEqual(format_age(timedelta(days=2)), "2d")

    def test_negative_clamps(self):
        self.assertEqual(format_age(timedelta(seconds=-5)), "<1m")


class GoldenScheduleMigrationTests(unittest.TestCase):
    """#312: a deployed sentinel_history.db predates source_key and the
    cancellations table, and CREATE TABLE IF NOT EXISTS leaves an existing
    series table alone forever."""

    def _old_shape(self, path):
        """A series table from before the golden schedule existed, holding
        one class that must survive the upgrade untouched."""
        import sqlite3
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE series (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL, vmr_alias TEXT NOT NULL, "
            "start_time TEXT NOT NULL, end_time TEXT NOT NULL, "
            "days_of_week TEXT NOT NULL, start_date TEXT NOT NULL, "
            "end_date TEXT NOT NULL, participants TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO series (name, vmr_alias, start_time, end_time, "
            "days_of_week, start_date, end_date, participants) VALUES "
            "('Spanish II', '60001', '09:00', '10:00', '0,2,4', "
            "'2026-09-01', '2026-12-20', '[\"Riverbend HS\"]')")
        conn.commit()
        conn.close()

    def _open(self, tmp):
        path = Path(tmp) / "old.db"
        self._old_shape(path)
        return DB(path)

    def test_the_new_column_and_table_arrive_on_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._open(tmp)
            try:
                columns = {r[1] for r in
                           db.conn.execute("PRAGMA table_info(series)")}
                self.assertIn("source_key", columns)
                self.assertEqual(db.schedule.get_cancellations(), [])
            finally:
                db.close()

    def test_the_existing_class_survives_unkeyed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._open(tmp)
            try:
                rows = db.schedule.list_series()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["name"], "Spanish II")
                self.assertIsNone(rows[0]["source_key"])
            finally:
                db.close()

    def test_reopening_an_upgraded_database_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._open(tmp).close()
            db = DB(Path(tmp) / "old.db")
            try:
                sid = db.schedule.list_series()[0]["id"]
                db.schedule.set_series_source_key(sid, "spanish-ii")
            finally:
                db.close()
            db = DB(Path(tmp) / "old.db")
            try:
                self.assertEqual(db.schedule.list_series()[0]["source_key"],
                                 "spanish-ii")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
