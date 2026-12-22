"""Store commits participate in the owner's atomic SQLite transaction."""

import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sentinel.db import DB
from sentinel.tutoring.store import TutoringStore
from sentinel import schedule_apply as apply_mod
from test_schedule_apply import ApplyTestCase, class_row
from test_schedule_apply_backups import ScheduleApplyBackupTests


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DB(Path(self.tmp.name) / "scratch.db")
        self.addCleanup(self.db.close)

    def test_store_commits_roll_back_together_on_any_exit(self):
        before = list(self.db.conn.iterdump())
        with self.assertRaises(KeyboardInterrupt), self.db.transaction():
            self.db.schedule.insert_vmr("Scratch", "60001")
            self.db.schedule.add_exception_day("2026-12-07", "Snow")
            self.db.set_setting("scratch", "value")
            self.db.fleet.record_poll("Room A", "2026-12-04T12:00:00", "OK", 5)
            self.db.alerts.insert_alert("2026-12-04T12:00:00", "info", "Test", "Test")
            self.db.calls.record_session("60001", "2026-12-04T12:00:00", "active")
            raise KeyboardInterrupt()
        self.assertEqual(list(self.db.conn.iterdump()), before)
        self.db.set_setting("after", "commits normally")
        with closing(sqlite3.connect(self.db.path)) as reader:
            self.assertEqual(reader.execute("SELECT value FROM settings").fetchone(),
                             ("commits normally",))

    def test_nested_failure_is_a_savepoint_not_an_outer_commit(self):
        with self.db.transaction():
            self.db.set_setting("before", "kept")
            with self.assertRaises(ValueError), self.db.transaction():
                self.db.set_setting("inner", "discarded")
                raise ValueError("inner failure")
            self.db.set_setting("after", "kept")
        self.assertIsNone(self.db.get_setting("inner"))
        self.assertEqual(self.db.get_setting("before"), "kept")
        self.assertEqual(self.db.get_setting("after"), "kept")

    def test_second_connection_never_sees_partial_schedule(self):
        ready = threading.Event()
        release = threading.Event()
        errors = []

        def writer():
            try:
                with self.db.transaction():
                    self.db.schedule.insert_vmr("Scratch", "60001")
                    ready.set()
                    if not release.wait(5):
                        raise AssertionError("reader did not finish")
                    self.db.schedule.add_exception_day("2026-12-07", "Snow")
            except BaseException as e:
                errors.append(e)

        worker = threading.Thread(target=writer)
        worker.start()
        try:
            self.assertTrue(ready.wait(5))
            with closing(sqlite3.connect(self.db.path)) as reader:
                self.assertEqual(reader.execute("SELECT COUNT(*) FROM vmrs").fetchone(), (0,))
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        with closing(sqlite3.connect(self.db.path)) as reader:
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM vmrs").fetchone(), (1,))
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM exception_days").fetchone(), (1,))

    def test_implicit_commit_operations_refuse_owned_transaction(self):
        for operation in (lambda: self.db.backup_to(Path(self.tmp.name) / "copy.db"),
                          lambda: self.db.register_schema("CREATE TABLE no(x);")):
            with self.subTest(operation=operation), self.assertRaises(RuntimeError), self.db.transaction():
                self.db.set_setting("before", "must roll back")
                operation()
            self.assertIsNone(self.db.get_setting("before"))

    def test_unmanaged_pending_write_is_not_silently_adopted(self):
        self.db.conn.execute("INSERT INTO settings VALUES ('pending', 'raw')")
        with self.assertRaisesRegex(RuntimeError, "uncommitted"), self.db.transaction():
            self.fail("must refuse before entering")
        self.db.conn.rollback()

    def test_commit_failure_rolls_back_and_releases_ownership(self):
        self.db.conn.execute("PRAGMA foreign_keys = ON")
        self.db.register_schema("CREATE TABLE parent(id INTEGER PRIMARY KEY);"
                                "CREATE TABLE child(parent INTEGER REFERENCES parent(id) "
                                "DEFERRABLE INITIALLY DEFERRED);")
        with self.assertRaises(sqlite3.IntegrityError), self.db.transaction() as conn:
            self.db.set_setting("pending", "must roll back")
            conn.execute("INSERT INTO child VALUES (7)")
        self.assertIsNone(self.db.get_setting("pending"))
        self.assertFalse(self.db.conn.in_transaction)
        with self.db.transaction():
            self.db.set_setting("next", "works")
        self.assertEqual(self.db.get_setting("next"), "works")

    def test_failed_standalone_store_write_does_not_strand_transaction(self):
        tutoring = TutoringStore(self.db)
        self.db.schedule.insert_vmr("A", "60001")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.schedule.insert_vmr("B", "60001")
        self.assertFalse(self.db.conn.in_transaction)
        with self.db.transaction():
            self.db.schedule.insert_vmr("C", "60002")
        self.assertEqual(tutoring.replace_weeks([], "America/New_York",
                                               weeks_in_file=["2026-12-07"]),
                         {"2026-12-07": {"added": 0, "kept": 0, "removed": 0}})

    def test_failed_store_write_does_not_rollback_caller_owned_work(self):
        self.db.schedule.insert_vmr("A", "60001")
        with self.db.transaction():
            self.db.set_setting("before", "keep")
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.schedule.insert_vmr("B", "60001")
            self.db.set_setting("after", "keep")
        self.assertEqual(self.db.get_setting("before"), "keep")
        self.assertEqual(self.db.get_setting("after"), "keep")


class AtomicPlanTests(ApplyTestCase):
    def test_last_write_failure_rolls_back_earlier_helper_commits(self):
        files = self.baseline(classes=[class_row(name="Changed")],
                              no_school=[{"date": "2026-12-07", "reason": "Snow"}],
                              cancellations=[{"class_key": "algebra-2", "date": "2026-12-08", "reason": "Away"}])
        plan = self.plan(files)
        self.assertEqual(plan.errors, [])
        before = list(self.db.conn.iterdump())
        with patch.object(self.db.schedule, "add_cancellation", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk full"):
                apply_mod.apply_plan(self.db, plan, "2026-12-04")
        self.assertEqual(list(self.db.conn.iterdump()), before)


class AtomicOnlineTests(ScheduleApplyBackupTests):
    def test_failed_write_neither_materializes_nor_prunes_restore_points(self):
        files, fingerprint = self.rename_files()
        original = self.db.schedule.update_vmr

        def fail_after_write(*args, **kwargs):
            original(*args, **kwargs)
            raise sqlite3.OperationalError("disk full")

        with patch.object(self.db.schedule, "update_vmr", side_effect=fail_after_write), \
                patch.object(apply_mod, "_prune_backups") as prune:
            outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.FAILED)
        self.assertFalse(result["applied"])
        self.assertIn("rolled back", result["description"])
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"], "Before")
        self.service.trigger_materialize.assert_not_called()
        prune.assert_not_called()

    def test_remote_materialization_failure_reports_committed_database(self):
        files, fingerprint = self.rename_files()
        self.service.trigger_materialize.side_effect = RuntimeError("synthetic network failure")
        outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED)
        self.assertTrue(result["applied"])
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"], "After")
        self.assertIn("Schedule committed, but materialization failed", "\n".join(result["notes"]))
