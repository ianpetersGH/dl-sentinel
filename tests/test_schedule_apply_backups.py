"""File-backed online schedule backups, concurrency and retention (#589)."""

import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sentinel import schedule_apply as apply_mod
from sentinel import schedule_export, schedule_files as sf
from sentinel.db import DB

from fixtures import make_config


class ScheduleApplyBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = DB(self.root / "sentinel_history.db")
        self.addCleanup(self.db.close)
        self.service = SimpleNamespace(
            db=self.db, config=make_config(),
            orchestrator=SimpleNamespace(pexip=None),
            trigger_materialize=Mock(), log=Mock())
        self.vmr_id = self.db.schedule.insert_vmr("Before", "60001")
        self.backups = self.root / "backups"

    def rename_files(self, name="After"):
        files = schedule_export.export_files(self.db)
        fingerprint = sf.schedule_fingerprint(files)
        rows = sf.read_schedule_csv(sf.ROOMS_FILE, files[sf.ROOMS_FILE])
        rows[0]["name"] = name
        files[sf.ROOMS_FILE] = sf.write_csv(sf.ROOM_COLUMNS, rows)
        return files, fingerprint

    def apply(self, files, fingerprint=None, **kwargs):
        return apply_mod.apply_online(
            self.service, files, base_fingerprint=fingerprint, **kwargs)

    def test_reads_and_writes_proceed_during_the_real_backup_copy(self):
        files, fingerprint = self.rename_files()
        self.db.set_setting("before", "read while copying")
        entered = threading.Event()
        release = threading.Event()
        read_done = threading.Event()
        write_done = threading.Event()
        errors = []
        outcomes = []
        reads = []
        connect = sqlite3.connect

        def progress():
            if not entered.is_set():
                entered.set()
                if not release.wait(timeout=10):
                    return 1
            return 0

        def paused_copy(*args, **kwargs):
            conn = connect(*args, **kwargs)
            if args[0] == str(self.db.path):
                # Pause an executing VACUUM, not a mock of backup_to.
                conn.set_progress_handler(progress, 1)
            return conn

        def run(fn, done=None):
            try:
                fn()
            except Exception as e:
                errors.append(e)
            finally:
                if done is not None:
                    done.set()

        apply_thread = threading.Thread(
            target=run, args=(lambda: outcomes.append(
                self.apply(files, fingerprint)),))
        reader = threading.Thread(target=run, args=(lambda: reads.append(
            self.db.get_setting("before")), read_done))
        writer = threading.Thread(target=run, args=(lambda:
            self.db.record_heartbeat("poller", detail="during copy"),
            write_done))
        threads = [apply_thread, reader, writer]
        with patch.object(sqlite3, "connect", side_effect=paused_copy):
            try:
                apply_thread.start()
                self.assertTrue(entered.wait(timeout=3), "copy never started")
                reader.start()
                writer.start()
                self.assertTrue(read_done.wait(timeout=3), "read blocked")
                self.assertTrue(write_done.wait(timeout=3), "write blocked")
                self.assertTrue(apply_thread.is_alive())
            finally:
                release.set()
                for thread in threads:
                    if thread.ident is not None:
                        thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(reads, ["read while copying"])
        outcome, result = outcomes[0]
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        self.assertEqual(self.db.get_heartbeats()["poller"]["detail"],
                         "during copy")
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"], "After")
        # The copy is independently readable and contains the pre-apply room.
        with closing(connect(Path(result["backup"]) / self.db.path.name)) as saved:
            self.assertEqual(saved.execute("PRAGMA integrity_check").fetchone(),
                             ("ok",))
            self.assertEqual(saved.execute(
                "SELECT name FROM vmrs WHERE id = ?", (self.vmr_id,)).fetchone(),
                ("Before",))

    def test_schedule_edits_during_backup_are_refused_even_when_forced(self):
        backup = self.db.backup_to

        def edited_copy(path):
            self.db.schedule.update_vmr(self.vmr_id, "Concurrent edit")
            return backup(path)

        for force, has_base in ((False, True), (True, True), (False, False)):
            with self.subTest(force=force, has_base=has_base):
                self.db.schedule.update_vmr(self.vmr_id, "Before")
                files, fingerprint = self.rename_files()
                with patch.object(self.db, "backup_to", side_effect=edited_copy):
                    outcome, result = self.apply(
                        files, fingerprint if has_base else None, force=force)
                self.assertEqual(outcome, apply_mod.STALE, result)
                self.assertFalse(result["applied"])
                self.assertIn("Concurrent edit", result["diff"])
                self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"],
                                 "Concurrent edit")
        self.service.trigger_materialize.assert_not_called()

    def test_saved_copy_must_match_even_if_the_live_edit_is_reverted(self):
        files, fingerprint = self.rename_files()
        backup = self.db.backup_to

        def changed_snapshot(path):
            self.db.schedule.update_vmr(self.vmr_id, "Temporary edit")
            size = backup(path)
            self.db.schedule.update_vmr(self.vmr_id, "Before")
            return size

        with patch.object(self.db, "backup_to", side_effect=changed_snapshot):
            outcome, result = self.apply(files, fingerprint, force=True)
        self.assertEqual(outcome, apply_mod.STALE, result)
        self.assertFalse(result["applied"])
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"], "Before")
        self.service.trigger_materialize.assert_not_called()

    def test_plan_is_revalidated_if_a_class_goes_on_air_during_backup(self):
        series_id = self.db.schedule.insert_series(
            "Class", "60001", "09:00", "09:45", "0,1,2,3,4",
            "2026-09-01", "2027-06-01", '["Room A", "Room B"]')
        files = schedule_export.export_files(self.db)
        fingerprint = sf.schedule_fingerprint(files)
        files[sf.CLASSES_FILE] = sf.write_csv(sf.CLASS_COLUMNS, [])
        backup = self.db.backup_to

        def start_class(path):
            size = backup(path)
            self.db.schedule.add_occurrence(series_id, "2026-12-03",
                                            status="active")
            return size

        with patch.object(self.db, "backup_to", side_effect=start_class), \
                patch.object(apply_mod, "local_today", return_value="2026-12-03"):
            outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.INVALID, result)
        self.assertIn("active", "\n".join(result["errors"]))
        self.assertTrue(self.db.schedule.list_series()[0]["active"])
        self.service.trigger_materialize.assert_not_called()

    def test_a_changed_retired_class_cannot_be_silently_reactivated(self):
        series_id = self.db.schedule.insert_series(
            "Class", "60001", "09:00", "09:45", "0,1,2,3,4",
            "2026-09-01", "2027-06-01", '["Room A", "Room B"]')
        files = schedule_export.export_files(self.db)
        self.db.schedule.deactivate_series(series_id, "2026-12-03")
        fingerprint = schedule_export.fingerprint(self.db)
        backup = self.db.backup_to

        def edit_retired_class(path):
            size = backup(path)
            self.db.schedule.update_series(
                series_id, "Edited while retired", "60001", "09:00", "09:45",
                "0,1,2,3,4", "2026-09-01", "2027-06-01",
                '["Room A", "Room B"]', "2026-12-03")
            return size

        with patch.object(self.db, "backup_to", side_effect=edit_retired_class), \
                patch.object(apply_mod, "local_today", return_value="2026-12-03"):
            outcome, result = self.apply(files, fingerprint, force=True)
        self.assertEqual(outcome, apply_mod.STALE, result)
        self.assertFalse(result["applied"])
        self.assertIn("Edited while retired", result["plan"])
        self.assertEqual(self.db.schedule.list_series(), [])
        self.assertEqual(self.db.schedule.list_series(include_inactive=True)[0]["name"],
                         "Edited while retired")
        self.service.trigger_materialize.assert_not_called()

    def seed_old_backups(self, count=12):
        self.backups.mkdir()
        copies = []
        for day in range(1, count + 1):
            path = self.backups / f"schedule_apply_202601{day:02d}_090000"
            path.mkdir()
            (path / "apply_report.txt").write_text("older copy\n")
            self.db.backup_to(path / self.db.path.name)
            copies.append(path)
        return copies

    def test_apply_keeps_exactly_the_newest_ten_schedule_backups(self):
        old = self.seed_old_backups()
        other = self.backups / "nightly_20250101"
        other.mkdir()
        pending = self.backups / ".schedule_apply_20250101_090000_pending"
        pending.mkdir()
        unrelated_file = self.backups / "schedule_apply_notes.txt"
        unrelated_file.write_text("keep")
        files, fingerprint = self.rename_files()
        outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        retained = {p for p in self.backups.glob("schedule_apply_*")
                    if p.is_dir()}
        self.assertEqual(retained, {*old[-9:], Path(result["backup"])})
        self.assertEqual(len(retained), 10)
        self.assertTrue(other.is_dir())
        self.assertFalse(pending.exists())
        self.assertEqual(len(list(self.backups.glob("recovery-*"))), 1)
        self.assertEqual(unrelated_file.read_text(), "keep")

    def test_same_timestamp_applies_get_distinct_valid_copies(self):
        copies = []
        with patch.object(apply_mod, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 3, 9, 0)
            for name in ("First apply", "Second apply"):
                files, fingerprint = self.rename_files(name)
                outcome, result = self.apply(files, fingerprint)
                self.assertEqual(outcome, apply_mod.APPLIED, result)
                copies.append(Path(result["backup"]))
        self.assertNotEqual(copies[0], copies[1])
        for path, expected in zip(copies, ("Before", "First apply"), strict=True):
            with closing(sqlite3.connect(path / self.db.path.name)) as saved:
                self.assertEqual(saved.execute(
                    "SELECT name FROM vmrs WHERE id = ?",
                    (self.vmr_id,)).fetchone(), (expected,))

    def test_clock_correction_cannot_prune_the_current_undo(self):
        old = self.seed_old_backups()
        files, fingerprint = self.rename_files()
        with patch.object(apply_mod, "datetime") as clock:
            clock.now.return_value = datetime(2025, 12, 3, 9, 0)
            outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        self.assertEqual(set(self.backups.iterdir()),
                         {*old[-9:], Path(result["backup"])})
        self.assertTrue((Path(result["backup"]) / self.db.path.name).is_file())

    def test_prune_failure_is_reported_without_failing_the_apply(self):
        self.seed_old_backups(count=10)
        files, fingerprint = self.rename_files()
        with patch.object(apply_mod.shutil, "rmtree",
                          side_effect=PermissionError("copy is in use")), \
                self.assertLogs("sentinel.schedule_apply", level="WARNING") as logs:
            outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        self.assertIn("Could not prune schedule backup", "\n".join(logs.output))
        self.assertIn("copy is in use", "\n".join(logs.output))
        self.assertTrue((Path(result["backup"]) / self.db.path.name).is_file())

    def test_failed_backup_preserves_schedule_and_all_older_copies(self):
        old = self.seed_old_backups()
        files, fingerprint = self.rename_files()

        def failed_copy(path):
            path.write_bytes(b"partial")
            raise OSError("disk full")

        with patch.object(self.db, "backup_to", side_effect=failed_copy):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.apply(files, fingerprint)
        self.assertTrue(set(old) <= set(self.backups.iterdir()))
        [saved] = list(self.backups.glob("recovery-*"))
        self.assertEqual((saved / self.db.path.name).read_bytes(), b"partial")
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"], "Before")
        self.service.trigger_materialize.assert_not_called()

    def test_invalid_completed_directories_do_not_displace_valid_undo_copies(self):
        old = self.seed_old_backups(count=9)
        invalid = self.backups / "schedule_apply_20990101_090000"
        invalid.mkdir()
        (invalid / self.db.path.name).write_bytes(b"bad")
        (invalid / "apply_report.txt").write_text("interrupted")
        files, fingerprint = self.rename_files()
        outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        self.assertTrue(all(path.exists() for path in old))
        self.assertEqual((invalid / self.db.path.name).read_bytes(), b"bad")

    def test_interrupted_complete_staging_is_preserved_without_reapplying_it(self):
        self.backups.mkdir()
        pending = self.backups / ".schedule_apply_20260101_090000_interrupted"
        pending.mkdir()
        self.db.backup_to(pending / self.db.path.name)
        (pending / "apply_report.txt").write_text("uncommitted old plan")
        files, fingerprint = self.rename_files("New requested state")
        outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        [saved] = list(self.backups.glob("recovery-*"))
        self.assertFalse(pending.exists())
        self.assertEqual((saved / "apply_report.txt").read_text(), "uncommitted old plan")
        with closing(sqlite3.connect(saved / self.db.path.name)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM vmrs").fetchone()[0], "Before")
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"], "New requested state")

    def test_missing_apply_report_is_retained_but_not_counted(self):
        old = self.seed_old_backups(count=10)
        (old[-1] / "apply_report.txt").unlink()
        files, fingerprint = self.rename_files()
        outcome, result = self.apply(files, fingerprint)
        self.assertEqual(outcome, apply_mod.APPLIED, result)
        self.assertTrue(all(path.exists() for path in old))


if __name__ == "__main__":
    unittest.main()
