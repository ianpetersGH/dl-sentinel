"""Nightly database backups, retention, and the maintenance heartbeat.

Driven through tick() with an injected clock, like the scheduler tests — no
test waits on a thread, and "has today's backup been taken" is exercised
directly rather than by moving a real clock.
"""

from contextlib import closing
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sentinel.constants import HEARTBEAT_MAINTENANCE
from sentinel.alerter import Alerter
from sentinel.maintenance import BACKUP_PREFIX
from sentinel.db import DB
from sentinel.maintenance import (
    LAST_BACKUP_SETTING,
    LAST_MAINTENANCE_SETTING,
    MaintenanceThread,
)
from sentinel.rollup import LAST_ROLLUP_SETTING

from fixtures import local_clock, make_config
from helpers import FakeAlerter


class MaintenanceTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.tmp = tempfile.TemporaryDirectory()
        self.backup_dir = Path(self.tmp.name) / "backups"
        self.alerter = FakeAlerter()
        self.log = []
        self.now = [datetime(2026, 7, 21, 3, 30)]     # a Tuesday, after 03:00

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def maintenance(self, **kwargs):
        kwargs.setdefault("backup_dir", self.backup_dir)
        kwargs.setdefault("config", make_config())
        return MaintenanceThread(self.db, self.log.append, self.alerter,
                                 now_fn=local_clock(lambda: self.now[0]), **kwargs)

    def backups(self):
        if not self.backup_dir.exists():
            return []
        return sorted(p.name for p in self.backup_dir.iterdir())


class BackupTests(MaintenanceTestCase):
    def test_a_backup_is_written_for_today(self):
        self.maintenance().tick()
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])

    def test_the_backup_is_a_readable_database_with_the_data_in_it(self):
        # The whole point is restoring from it, so it has to be a database
        # rather than a copy of a file that happened to be mid-write.
        self.db.schedule.insert_series("Spanish II", "12345", "09:00", "09:45",
                                       "0,2,4", "2026-09-01", "2026-12-20",
                                       json.dumps(["Room A"]))
        self.maintenance().tick()

        copy = self.backup_dir / "sentinel_history-2026-07-21.db"
        conn = sqlite3.connect(str(copy))
        try:
            names = [r[0] for r in conn.execute("SELECT name FROM series")]
        finally:
            conn.close()
        self.assertEqual(names, ["Spanish II"])

    def test_nothing_happens_before_the_backup_hour(self):
        self.now[0] = datetime(2026, 7, 21, 1, 0)
        self.maintenance().tick()
        self.assertEqual(self.backups(), [])

    def test_only_one_backup_a_day(self):
        maint = self.maintenance()
        maint.tick()
        self.now[0] = datetime(2026, 7, 21, 22, 0)
        maint.tick()
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])

    def test_the_next_day_gets_its_own_backup(self):
        maint = self.maintenance()
        maint.tick()
        self.now[0] = datetime(2026, 7, 22, 3, 30)
        maint.tick()
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db",
                                          "sentinel_history-2026-07-22.db"])

    def test_a_restart_does_not_take_a_second_backup_the_same_day(self):
        # A service that bounces hourly would otherwise roll fourteen days of
        # history off the end in an afternoon.
        self.maintenance().tick()
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            self.maintenance().tick()      # fresh object == fresh process
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])
        self.assertEqual(self.db.get_setting(LAST_BACKUP_SETTING), "2026-07-21")

    def test_an_existing_invalid_file_cannot_authorize_pruning(self):
        self.backup_dir.mkdir(parents=True)
        (self.backup_dir / "sentinel_history-2026-07-21.db").write_text("old")
        self.db.fleet.record_poll("Room A", "2020-01-01T09:00:00", "OK", 12)
        maint = self.maintenance()
        with patch.object(self.db, "backup_to", side_effect=OSError("disk full")):
            maint.tick()
        self.assertIsNone(self.db.get_setting(LAST_BACKUP_SETTING))
        self.assertIsNone(self.db.get_setting(LAST_MAINTENANCE_SETTING))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)
        self.assertEqual(self.alerter.titles(), ["Database Backup Failed"])
        [saved] = list(self.backup_dir.glob("recovery-*"))
        self.assertEqual(saved.read_text(), "old")
        self.assertFalse((self.backup_dir / "sentinel_history-2026-07-21.db").exists())
        maint.tick()
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")
        self.assertEqual(saved.read_text(), "old")

    def test_a_verified_existing_backup_resumes_unfinished_maintenance(self):
        path = self.backup_dir / "sentinel_history-2026-07-21.db"
        self.db.backup_to(path)
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            self.maintenance().tick()
        self.assertEqual(self.db.get_setting(LAST_BACKUP_SETTING), "2026-07-21")
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")

    def test_an_unrelated_valid_sqlite_file_is_not_a_backup(self):
        self.backup_dir.mkdir(parents=True)
        with closing(sqlite3.connect(self.backup_dir / "sentinel_history-2026-07-21.db")) as conn:
            conn.execute("CREATE TABLE other (value TEXT)")
        self.maintenance().tick()
        self.assertEqual(self.db.get_setting(LAST_BACKUP_SETTING), "2026-07-21")
        [saved] = list(self.backup_dir.glob("recovery-*"))
        with closing(sqlite3.connect(saved)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM other").fetchone()[0], 0)

    def test_old_polls_are_pruned_with_the_backup(self):
        # prune_old_polls existed but nothing ever called it, so poll history
        # grew without limit despite the documented retention.
        self.db.fleet.record_poll("Room A", "2020-01-01T09:00:00", "OK", 12)
        self.db.fleet.record_poll("Room A", datetime.now().isoformat(), "OK", 12)
        self.maintenance().tick()
        rows = list(self.db.conn.execute("SELECT COUNT(*) FROM polls"))
        self.assertEqual(rows[0][0], 1)


class BackupFailureTests(MaintenanceTestCase):
    def test_partial_copy_after_full_disk_is_kept_and_restart_recovers(self):
        def partial(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"partial-copy-evidence")
            raise OSError("disk full")

        self.db.fleet.record_poll("Room A", "2020-01-01T09:00:00", "OK", 12)
        with patch.object(self.db, "backup_to", side_effect=partial):
            self.maintenance().tick()
        self.assertIsNone(self.db.get_setting(LAST_BACKUP_SETTING))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)
        self.maintenance().tick()  # restart after space is made available
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")
        [saved] = list(self.backup_dir.glob("recovery-*"))
        self.assertEqual(saved.read_bytes(), b"partial-copy-evidence")

    def test_completed_staging_is_recovered_after_interrupted_publication(self):
        pending = self.backup_dir / ".sentinel_history-2026-07-21.db.pending"
        self.db.backup_to(pending)
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            self.maintenance().tick()
        self.assertFalse(pending.exists())
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")

    def test_previous_days_completed_staging_keeps_its_original_date(self):
        pending = self.backup_dir / ".sentinel_history-2026-07-20.db.pending"
        self.db.set_setting("before_restart", "old snapshot")
        self.db.backup_to(pending)
        self.db.set_setting("before_restart", "new state")
        self.maintenance().tick()
        old = self.backup_dir / "sentinel_history-2026-07-20.db"
        with closing(sqlite3.connect(old)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='before_restart'").fetchone()[0],
                             "old snapshot")
        self.assertFalse(pending.exists())

    def test_failed_publication_blocks_pruning_and_retries_without_copying(self):
        maint = self.maintenance()
        self.db.fleet.record_poll("Room A", "2020-01-01T09:00:00", "OK", 12)
        with patch.object(Path, "hardlink_to", side_effect=PermissionError("copy is in use")):
            maint.tick()
        self.assertIsNone(self.db.get_setting(LAST_BACKUP_SETTING))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            self.maintenance().tick()
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")

    def test_lost_completed_backup_is_replaced_without_repeating_rollup(self):
        maint = self.maintenance()
        maint.tick()
        (self.backup_dir / "sentinel_history-2026-07-21.db").unlink()
        with patch.object(maint.rollup, "catch_up", side_effect=AssertionError("rolled up twice")):
            maint.tick()
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])

    def test_disk_flush_failure_keeps_raw_history_and_completed_staging_for_retry(self):
        self.db.fleet.record_poll("Room A", "2020-01-01T09:00:00", "OK", 12)
        with patch("sentinel.maintenance.flush_file", side_effect=OSError("disk full")):
            self.maintenance().tick()
        self.assertIsNone(self.db.get_setting(LAST_BACKUP_SETTING))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            self.maintenance().tick()
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")

    def _break_backups(self, exc=OSError("disk is full")):  # noqa: B008 -- only raised
        def boom(path):
            raise exc
        self.db.backup_to = boom

    def test_a_failed_backup_alerts(self):
        self._break_backups()
        self.maintenance().tick()
        self.assertEqual(self.alerter.titles(), ["Database Backup Failed"])
        self.assertIn("disk is full", self.alerter.alerts[0][1])

    def test_a_failed_backup_is_retried_on_the_next_tick(self):
        # Not marking the day done is the point: a backup that silently
        # stopped working is worse than none, because it is believed.
        self._break_backups()
        maint = self.maintenance()
        maint.tick()
        self.assertIsNone(self.db.get_setting(LAST_BACKUP_SETTING))

        del self.db.backup_to               # disk comes back
        maint.tick()
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])

    def test_the_thread_survives_a_failing_backup(self):
        self._break_backups(RuntimeError("something unexpected"))
        maint = self.maintenance()
        maint.tick()                        # must not raise
        self.assertIsNotNone(
            self.db.get_heartbeats().get(HEARTBEAT_MAINTENANCE))


class RetentionTests(MaintenanceTestCase):
    def test_thirty_day_boundary_preserves_rollups_and_call_history(self):
        now = self.now[0]
        cutoff = now - timedelta(days=30)
        stamps = [cutoff - timedelta(seconds=1), cutoff,
                  now - timedelta(days=29)]
        for stamp in stamps:
            self.db.fleet.record_poll("Room A", stamp.isoformat(), "OK", 12)
        # An existing install catches up before the oldest raw poll goes.
        # Its earlier rollups and call history are retained indefinitely.
        self.db.fleet.record_poll("Room A", "2026-01-05T09:00:00", "OK", 12)
        maint = self.maintenance()
        maint.rollup.run_for_date("2026-01-05")
        self.db.set_setting(LAST_ROLLUP_SETTING,
                            (cutoff - timedelta(days=1)).strftime("%Y-%m-%d"))
        session_id = self.db.calls.record_session(
            "12345", "2026-01-05T09:00:00", "disconnected")
        self.db.calls.record_leg(session_id, "Room A", "disconnected")
        with patch("sentinel.stores.fleet.datetime") as clock:
            clock.now.return_value = now
            maint.tick()

        kept = [r[0] for r in self.db.conn.execute("SELECT ts FROM polls ORDER BY ts")]
        self.assertEqual(kept, [s.isoformat() for s in stamps[1:]])
        rows = self.db.fleet.daily_room_stats_range("2026-01-01", "2026-07-20", "Room A")
        self.assertEqual({r["date"]: r["polls"] for r in rows},
                         {"2026-01-05": 1, "2026-06-21": 2, "2026-06-22": 1})
        self.assertEqual(len(self.db.calls.session_legs(session_id)), 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM call_sessions").fetchone()[0], 1)
        # The pre-prune backup keeps the exact old raw history for recovery.
        with closing(sqlite3.connect(self.backup_dir / "sentinel_history-2026-07-21.db")) as backup:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 4)

    def _seed(self, count, keep=3):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        for day in range(1, count + 1):
            self.db.backup_to(self.backup_dir / f"{BACKUP_PREFIX}2026-06-{day:02d}.db")
        return self.maintenance(keep=keep)

    def test_only_the_newest_backups_are_kept(self):
        maint = self._seed(5, keep=3)
        maint.tick()
        # Five seeded plus today's, pruned back to the newest three.
        self.assertEqual(self.backups(), ["sentinel_history-2026-06-04.db",
                                          "sentinel_history-2026-06-05.db",
                                          "sentinel_history-2026-07-21.db"])

    def test_files_we_did_not_write_are_left_alone(self):
        # The backups folder is a plausible place for someone to park a copy
        # by hand before doing something risky.
        maint = self._seed(5, keep=1)
        (self.backup_dir / "before-the-upgrade.db").write_text("precious")
        maint.tick()
        self.assertIn("before-the-upgrade.db", self.backups())

    def test_latest_backup_reports_the_newest(self):
        maint = self._seed(3, keep=14)
        maint.tick()
        name, ts, size = maint.latest_backup()
        self.assertEqual(name, "sentinel_history-2026-07-21.db")
        self.assertGreater(size, 0)
        self.assertTrue(ts)

    def test_latest_backup_is_none_before_the_first_one(self):
        self.assertIsNone(self.maintenance().latest_backup())

    def test_invalid_newer_files_do_not_evict_valid_restore_points_or_look_healthy(self):
        maint = self._seed(3, keep=3)
        invalid = self.backup_dir / "sentinel_history-2099-01-01.db"
        invalid.write_bytes(b"broken")
        maint.tick()
        self.assertTrue(invalid.exists())
        self.assertTrue((self.backup_dir / "sentinel_history-2026-06-03.db").exists())
        self.assertEqual(maint.latest_backup()[0], "sentinel_history-2026-07-21.db")
        # A once-verified file changed on disk must be checked again.
        newest = self.backup_dir / "sentinel_history-2026-07-21.db"
        newest.write_bytes(b"now broken too")
        self.assertEqual(maint.latest_backup()[0], "sentinel_history-2026-06-03.db")

    def test_clock_correction_keeps_this_passes_restore_point(self):
        maint = self._seed(3, keep=2)
        self.now[0] = datetime(2025, 7, 21, 3, 30)
        maint.tick()
        self.assertEqual(self.backups(), ["sentinel_history-2025-07-21.db",
                                          "sentinel_history-2026-06-03.db"])

    def test_failed_backup_retention_retries_before_marking_the_day_complete(self):
        maint = self._seed(3, keep=2)
        original = Path.unlink

        def fail_old(path, *args, **kwargs):
            if path.name == "sentinel_history-2026-06-01.db":
                raise PermissionError("file is in use")
            return original(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_old):
            maint.tick()
        self.assertIsNone(self.db.get_setting(LAST_MAINTENANCE_SETTING))
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            maint.tick()
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")
        self.assertEqual(len(self.backups()), 2)


class BackupCheckBudgetTests(MaintenanceTestCase):
    """2.17.2 on prod: /healthz re-read an 806 MB backup in every request
    thread, and the first maintenance pass after a start read all 14 kept
    backups (~14 GB) before its heartbeat, past the 20-minute upgrade check."""

    def _seed_unchecked(self, count):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        for day in range(1, count + 1):
            self.db.backup_to(self.backup_dir / f"{BACKUP_PREFIX}2026-06-{day:02d}.db")

    def _counting(self):
        from sentinel import maintenance as module
        calls = []
        real = module.verify_backup

        def counted(path):
            calls.append(Path(path).name)
            return real(path)
        return calls, patch.object(module, "verify_backup", counted)

    def test_latest_backup_never_reads_a_backup(self):
        self._seed_unchecked(3)
        maint = self.maintenance()
        from sentinel import maintenance as module
        with patch.object(module, "verify_backup",
                          side_effect=AssertionError("read a backup")) as check:
            name, _ts, _size = maint.latest_backup()
        check.assert_not_called()
        # Nothing checked yet (a fresh start): the newest file, unverified.
        self.assertEqual(name, "sentinel_history-2026-06-03.db")
        self.assertFalse(maint.backup_verified(name))

    def test_a_pass_checks_at_most_one_old_backup_once_its_budget_is_spent(self):
        self._seed_unchecked(5)
        ticks = iter(range(0, 10000, 100))
        maint = self.maintenance(keep=3, verify_budget_sec=0,
                                 monotonic_fn=lambda: next(ticks))
        calls, counting = self._counting()
        with counting:
            maint.tick()
        old = [n for n in calls if n.startswith(f"{BACKUP_PREFIX}2026-06")]
        self.assertEqual(old, ["sentinel_history-2026-06-05.db"])   # newest first
        # Unchecked backups are kept, never a reason to delete a checked one.
        self.assertEqual(len([n for n in self.backups() if n.startswith(BACKUP_PREFIX)]), 6)
        with counting:
            for _ in range(4):
                maint.tick()
        self.assertEqual(sorted(n for n in calls if n.startswith(f"{BACKUP_PREFIX}2026-06")),
                         [f"sentinel_history-2026-06-0{d}.db" for d in range(1, 6)])

    def test_check_results_survive_a_restart(self):
        self._seed_unchecked(3)
        self.maintenance().tick()
        calls, counting = self._counting()
        restarted = self.maintenance()
        with counting:
            restarted._verify_some_backups()
            latest = restarted.latest_backup()
        self.assertEqual(calls, [])
        self.assertEqual(latest[0], "sentinel_history-2026-07-21.db")
        self.assertTrue(restarted.backup_verified(latest[0]))

    def test_a_bad_backup_is_checked_once_not_every_pass(self):
        self._seed_unchecked(1)
        bad = self.backup_dir / "sentinel_history-2026-06-02.db"
        bad.write_bytes(b"broken")
        maint = self.maintenance()
        calls, counting = self._counting()
        with counting:
            maint.tick()
            maint.tick()
        self.assertEqual(calls.count(bad.name), 1)
        self.assertTrue(bad.exists())

    def test_a_deferred_first_pass_beats_without_touching_backups(self):
        self._seed_unchecked(3)
        maint = self.maintenance(defer_first_pass=True)
        from sentinel import maintenance as module
        with patch.object(module, "verify_backup",
                          side_effect=AssertionError("read a backup")):
            maint.tick()
        self.assertIn(HEARTBEAT_MAINTENANCE, self.db.get_heartbeats())
        self.assertNotIn("sentinel_history-2026-07-21.db", self.backups())
        maint.tick()
        self.assertIn("sentinel_history-2026-07-21.db", self.backups())


class HeartbeatTests(MaintenanceTestCase):
    def test_every_tick_records_a_heartbeat(self):
        self.maintenance().tick()
        beat = self.db.get_heartbeats()[HEARTBEAT_MAINTENANCE]
        self.assertTrue(beat["ts"])

    def test_heartbeats_are_upserted_not_appended(self):
        maint = self.maintenance()
        maint.tick()
        maint.tick()
        rows = list(self.db.conn.execute("SELECT COUNT(*) FROM heartbeats"))
        self.assertEqual(rows[0][0], 1)


class RollupWiringTests(MaintenanceTestCase):
    """The rollup runs off the same nightly pass as the backup (reporting
    spec §4.1) — these confirm it fires at the right point, not the rollup
    math itself (see test_rollup.py)."""

    def test_a_completed_backup_rolls_up_yesterday(self):
        self.db.fleet.record_poll("Room A", "2026-07-20T08:00:00", "OK", 12)
        self.maintenance().tick()
        rows = self.db.fleet.daily_room_stats_range("2026-07-20", "2026-07-20", "Room A")
        self.assertEqual(len(rows), 1)

    def test_no_rollup_before_the_backup_hour(self):
        self.now[0] = datetime(2026, 7, 21, 1, 0)
        self.db.fleet.record_poll("Room A", "2026-07-20T08:00:00", "OK", 12)
        self.maintenance().tick()
        self.assertEqual(self.db.fleet.daily_room_stats_range("2026-07-20", "2026-07-20"), [])

    def test_a_broken_rollup_does_not_stop_the_backup_or_the_heartbeat(self):
        self.db.fleet.record_poll("Room A", "2026-07-20T08:00:00", "OK", 12)
        maint = self.maintenance()
        maint.rollup.run_for_date = lambda date: (_ for _ in ()).throw(
            RuntimeError("boom"))
        maint.tick()
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])
        self.assertIsNotNone(self.db.get_heartbeats().get(HEARTBEAT_MAINTENANCE))

    def test_without_a_config_the_rollup_is_skipped_not_crashed(self):
        maint = MaintenanceThread(self.db, self.log.append, self.alerter,
                                  backup_dir=self.backup_dir,
                                  now_fn=local_clock(lambda: self.now[0]))
        maint.tick()   # must not raise
        self.assertEqual(self.backups(), ["sentinel_history-2026-07-21.db"])

    def test_failed_rollup_keeps_raw_polls_events_and_old_restore_points(self):
        self.db.fleet.record_poll("Room A", "2026-06-19T08:00:00", "OK", 12)
        self.db.fleet.record_event("Room A", "2020-01-01T08:00:00", "transition", "DOWN", "OK")
        self.db.set_setting(LAST_ROLLUP_SETTING, "2026-06-18")
        self.backup_dir.mkdir(parents=True)
        oldest = self.backup_dir / "sentinel_history-2026-06-01.db"
        oldest.write_bytes(b"retained evidence")
        maint = self.maintenance(keep=1)
        with patch.object(maint.rollup, "run_for_date", side_effect=OSError("disk full")):
            maint.tick()

        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertEqual(oldest.read_bytes(), b"retained evidence")
        self.assertEqual(self.db.get_setting(LAST_BACKUP_SETTING), "2026-07-21")
        self.assertIsNone(self.db.get_setting(LAST_MAINTENANCE_SETTING))
        self.assertIn("Daily Rollup Failed", self.alerter.titles())
        self.assertIn("keeping raw history", "\n".join(self.log))
        # The verified copy still contains the raw row before any prune.
        with closing(sqlite3.connect(self.backup_dir / "sentinel_history-2026-07-21.db")) as copy:
            self.assertEqual(copy.execute("PRAGMA quick_check").fetchall(), [("ok",)])
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)

    def test_partial_day_retries_after_restart_without_a_second_backup(self):
        self.db.close()
        db_path = Path(self.tmp.name) / "history.db"
        self.db = DB(db_path)
        for day in ("2026-06-19", "2026-06-20"):
            for room in ("Room A", "Room B"):
                self.db.fleet.record_poll(room, day + "T08:00:00", "OK", 12)
        self.db.set_setting(LAST_ROLLUP_SETTING, "2026-06-18")
        maint = self.maintenance()
        original = maint.rollup._rollup_device_day

        def fail_second_room(name, day, school):
            if name == "Room B" and day == "2026-06-20":
                raise OSError("partial write")
            return original(name, day, school)

        with patch.object(maint.rollup, "_rollup_device_day", side_effect=fail_second_room):
            maint.tick()
        self.assertEqual(self.db.get_setting(LAST_ROLLUP_SETTING), "2026-06-19")
        self.assertEqual(len(self.db.fleet.daily_room_stats_range("2026-06-19", "2026-06-20")), 3)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 4)

        # Reopen the file: no old connection, worker or in-memory marker.
        self.db.close()
        self.db = DB(db_path)
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            self.maintenance().tick()
        rows = self.db.fleet.daily_room_stats_range("2026-06-19", "2026-06-20")
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row["polls"] == 1 for row in rows))
        self.assertEqual(self.db.get_setting(LAST_ROLLUP_SETTING), "2026-07-20")
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 0)

    def test_incomplete_catch_up_return_cannot_authorize_pruning(self):
        self.db.fleet.record_poll("Room A", "2020-01-01T09:00:00", "OK", 12)
        maint = self.maintenance()
        with patch.object(maint.rollup, "catch_up", return_value="2026-07-19"):
            maint.tick()
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0], 1)
        self.assertIsNone(self.db.get_setting(LAST_MAINTENANCE_SETTING))

    def test_retention_failure_is_retryable_the_same_day(self):
        maint = self.maintenance()
        with patch.object(self.db.fleet, "prune_old_polls", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                maint.tick()
        self.assertIsNone(self.db.get_setting(LAST_MAINTENANCE_SETTING))
        with patch.object(self.db, "backup_to", side_effect=AssertionError("copied twice")):
            maint.tick()
        self.assertEqual(self.db.get_setting(LAST_MAINTENANCE_SETTING), "2026-07-21")

    def test_rollup_alert_is_durable_deduplicated_and_resolved_on_recovery(self):
        self.db.close()
        db_path = Path(self.tmp.name) / "history.db"
        self.db = DB(db_path)
        config = make_config()
        self.alerter = Alerter(config, self.log.append, self.db)
        self.db.fleet.record_poll("Room A", "2026-07-20T08:00:00", "OK", 12)
        self.alerter.notify("Other service issue", "keep this")
        self.alerter.notify("Daily Rollup Failed", "room scoped", device_name="Room A")
        self.alerter.notify("Daily Rollup Failed", "class scoped", occurrence_id=42)
        maint = self.maintenance()
        with patch.object(maint.rollup, "run_for_date", side_effect=OSError("disk full")):
            maint.tick()
            maint.tick()
        self.assertEqual(len(self.db.alerts.active_service_alerts("Daily Rollup Failed")), 1)
        self.assertEqual(len(self.db.alerts.active_alerts()), 4)

        self.db.close()
        self.db = DB(db_path)
        self.alerter = Alerter(config, self.log.append, self.db)
        restarted = self.maintenance()
        with patch.object(restarted.rollup, "run_for_date", side_effect=OSError("still full")):
            restarted.tick()
        self.assertEqual(len(self.db.alerts.active_alerts()), 4)
        restarted.tick()
        self.assertEqual(self.db.alerts.active_service_alerts("Daily Rollup Failed"), [])
        remaining = self.db.alerts.active_alerts()
        self.assertEqual(len(remaining), 3)
        self.assertEqual({a["message"] for a in remaining},
                         {"keep this", "room scoped", "class scoped"})
        with self.db.locked():
            resolved = self.db.conn.execute(
                "SELECT resolved_how FROM alerts WHERE title = 'Daily Rollup Failed' "
                "AND device_name IS NULL AND occurrence_id IS NULL").fetchall()
        self.assertEqual(resolved, [("recovered",)])


class EventsRetentionTests(MaintenanceTestCase):
    def test_old_events_are_pruned_with_the_backup(self):
        self.db.fleet.record_event("Room A", "2020-01-01T09:00:00", "transition",
                                   "OK", "DOWN")
        self.db.fleet.record_event("Room A", datetime.now().isoformat(),
                                   "transition", "DOWN", "OK")
        self.maintenance(events_retention_days=400).tick()
        rows = list(self.db.conn.execute("SELECT COUNT(*) FROM events"))
        self.assertEqual(rows[0][0], 1)

    def test_events_within_the_window_survive(self):
        self.db.fleet.record_event("Room A", "2026-01-01T09:00:00", "transition",
                                   "OK", "DOWN")
        self.maintenance(events_retention_days=400).tick()
        rows = list(self.db.conn.execute("SELECT COUNT(*) FROM events"))
        self.assertEqual(rows[0][0], 1)

    def test_old_alerts_are_pruned_with_the_backup(self):
        self.db.alerts.insert_alert("2020-01-01T09:00:00", "critical",
                                    "Device DOWN", "ancient")
        self.db.alerts.insert_alert(datetime.now().isoformat(), "warning",
                                    "Unregistered", "fresh")
        self.maintenance().tick()
        rows = list(self.db.conn.execute("SELECT title FROM alerts"))
        self.assertEqual(rows, [("Unregistered",)])


class PausedRecheckTests(MaintenanceTestCase):
    """The daily paused-device ping sweep (#104), driven like the backup:
    once a day after its hour, marker persisted across restarts. The sweep
    itself (who gets pinged, who resumes) is tested in
    test_monitor_toggle.py — here paused_check_fn is a counter."""

    def setUp(self):
        super().setUp()
        self.calls = []

    def maintenance(self, **kwargs):
        kwargs.setdefault("paused_check_fn", lambda: self.calls.append(1))
        return super().maintenance(**kwargs)

    def test_not_before_the_recheck_hour(self):
        self.now[0] = datetime(2026, 7, 21, 5, 30)
        self.maintenance().tick()
        self.assertEqual(self.calls, [])

    def test_runs_once_a_day_after_the_hour(self):
        self.now[0] = datetime(2026, 7, 21, 6, 30)
        maint = self.maintenance()
        maint.tick()
        maint.tick()
        self.assertEqual(len(self.calls), 1)
        from sentinel.maintenance import LAST_PAUSED_CHECK_SETTING
        self.assertEqual(self.db.get_setting(LAST_PAUSED_CHECK_SETTING),
                         "2026-07-21")

    def test_marker_survives_a_restart(self):
        self.now[0] = datetime(2026, 7, 21, 6, 30)
        self.maintenance().tick()
        # A fresh thread over the same DB — a restart — must not re-run it.
        self.maintenance().tick()
        self.assertEqual(len(self.calls), 1)

    def test_runs_again_the_next_day(self):
        self.now[0] = datetime(2026, 7, 21, 6, 30)
        maint = self.maintenance()
        maint.tick()
        self.now[0] = datetime(2026, 7, 22, 6, 30)
        maint.tick()
        self.assertEqual(len(self.calls), 2)

    def test_a_failing_sweep_is_not_fatal(self):
        self.now[0] = datetime(2026, 7, 21, 6, 30)
        maint = self.maintenance(
            paused_check_fn=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        maint.tick()   # must not raise
        self.assertIsNotNone(self.db.get_heartbeats().get(HEARTBEAT_MAINTENANCE))

    def test_without_a_check_fn_nothing_happens(self):
        self.now[0] = datetime(2026, 7, 21, 6, 30)
        maint = super().maintenance(paused_check_fn=None)
        maint.tick()   # must not raise
        from sentinel.maintenance import LAST_PAUSED_CHECK_SETTING
        self.assertIsNone(self.db.get_setting(LAST_PAUSED_CHECK_SETTING))


class FeedbackCheckTests(MaintenanceTestCase):
    """The hourly HttpFeedback slot health sweep (#271). Interval-gated
    rather than daily, marker persisted across restarts, and — like the
    paused recheck — the sweep itself is tested elsewhere
    (test_feedback_health.py); here feedback_check_fn is a counter."""

    def setUp(self):
        super().setUp()
        self.checks = []

    def maintenance(self, **kwargs):
        kwargs.setdefault("feedback_check_fn", lambda: self.checks.append(1))
        kwargs.setdefault("monotonic_fn", lambda: self.now[0].timestamp())
        return super().maintenance(**kwargs)

    def test_the_first_tick_runs_the_sweep_and_stamps_the_marker(self):
        self.maintenance().tick()
        self.assertEqual(len(self.checks), 1)
        from sentinel.maintenance import LAST_FEEDBACK_CHECK_SETTING
        self.assertEqual(self.db.get_setting(LAST_FEEDBACK_CHECK_SETTING),
                         local_clock(lambda: self.now[0])().astimezone(timezone.utc).isoformat())

    def test_not_again_within_the_interval(self):
        maint = self.maintenance()
        maint.tick()
        self.now[0] += timedelta(minutes=5)
        maint.tick()
        self.assertEqual(len(self.checks), 1)

    def test_again_after_the_interval(self):
        maint = self.maintenance()
        maint.tick()
        self.now[0] += timedelta(minutes=61)
        maint.tick()
        self.assertEqual(len(self.checks), 2)

    def test_marker_survives_a_restart(self):
        self.maintenance().tick()
        self.now[0] += timedelta(minutes=5)
        # A fresh thread over the same DB — a restart — must not
        # immediately re-read forty codecs.
        self.maintenance().tick()
        self.assertEqual(len(self.checks), 1)

    def test_a_failing_sweep_is_not_fatal_and_not_retried(self):
        sweeps = []

        def failing():
            sweeps.append(1)
            raise RuntimeError("boom")

        maint = self.maintenance(feedback_check_fn=failing)
        maint.tick()   # must not raise
        self.assertIsNotNone(self.db.get_heartbeats().get(HEARTBEAT_MAINTENANCE))
        self.now[0] += timedelta(minutes=5)
        maint.tick()   # marker was set before the sweep: no retry storm
        self.assertEqual(len(sweeps), 1)

    def test_without_a_check_fn_nothing_happens(self):
        maint = super().maintenance(feedback_check_fn=None)
        maint.tick()   # must not raise
        from sentinel.maintenance import LAST_FEEDBACK_CHECK_SETTING
        self.assertIsNone(self.db.get_setting(LAST_FEEDBACK_CHECK_SETTING))


class MaintenanceThreadLifecycleTests(unittest.TestCase):
    def test_timeout_blocks_duplicate_then_allows_clean_restart(self):
        """Maintenance follows the scheduler's bounded lifecycle contract."""
        db = DB(Path(":memory:"))
        log = []
        entered = threading.Event()
        release = threading.Event()
        restarted = threading.Event()
        maint = MaintenanceThread(db, log.append, poll_interval=60)

        def blocked_tick():
            entered.set()
            release.wait(timeout=5)

        maint.tick = blocked_tick
        try:
            self.assertTrue(maint.start())
            self.assertTrue(entered.wait(timeout=1))
            original = maint._thread

            self.assertFalse(maint.stop(timeout=0.01))
            self.assertIs(maint._thread, original)
            self.assertTrue(original.is_alive())
            self.assertTrue(maint._stop_event.is_set())

            self.assertFalse(maint.start())
            self.assertIs(maint._thread, original)

            maint.tick = lambda: restarted.set()
            release.set()
            original.join(timeout=1)
            self.assertFalse(original.is_alive())

            self.assertFalse(maint.start())  # queued enable already restarted it
            self.assertIsNot(maint._thread, original)
            self.assertTrue(restarted.wait(timeout=1))
            self.assertTrue(maint.stop(timeout=1))
            self.assertIsNone(maint._thread)
        finally:
            release.set()
            maint.stop(timeout=1)
            db.close()


if __name__ == "__main__":
    unittest.main()
