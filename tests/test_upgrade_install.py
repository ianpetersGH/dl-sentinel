"""Tests for the in-place upgrader (tools/upgrade_install.py).

The upgrader's whole job is knowing which files are code and which are the
install's own state, so the tests that matter are the ones that prove state
survives and stale code does not.
"""

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import upgrade_install                                   # noqa: E402


def make_package(root: Path, version="2.3.0", devices=None, extra=None):
    """A directory shaped like a DL Sentinel package or install."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "sentinel").mkdir(exist_ok=True)
    (root / "sentinel" / "__init__.py").write_text(
        f'"""pkg."""\n\n__version__ = "{version}"\n', encoding="utf-8")
    (root / "dl_sentinel.py").write_text("# launcher\n", encoding="utf-8")
    config = {"school_hours": "07:30-15:30",
              "devices": devices if devices is not None else
              [{"name": "Room A", "ip": "10.0.0.1", "monitor": True}]}
    if extra:
        config.update(extra)
    (root / "sentinel_config.json").write_text(json.dumps(config, indent=2),
                                               encoding="utf-8")
    return root


class VersionAndShapeTests(unittest.TestCase):
    def test_read_version_parses_without_importing(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = make_package(Path(tmp) / "pkg", version="9.9.9")
            self.assertEqual(upgrade_install.read_version(pkg), "9.9.9")

    def test_read_version_is_none_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty"
            empty.mkdir()
            self.assertIsNone(upgrade_install.read_version(empty))

    def test_the_repo_itself_reads_as_an_install(self):
        # Guards the layout assumption: the script defaults --source to its
        # own parent, so that parent must satisfy looks_like_install().
        self.assertTrue(upgrade_install.looks_like_install(ROOT))
        self.assertIsNotNone(upgrade_install.read_version(ROOT))

    def test_a_directory_that_is_not_an_install_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            stranger = Path(tmp) / "documents"
            stranger.mkdir()
            (stranger / "taxes.txt").write_text("nope", encoding="utf-8")
            self.assertFalse(upgrade_install.looks_like_install(stranger))


class PlanTests(unittest.TestCase):
    def test_plan_replaces_code_preserves_state_and_reports_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            (source / "tools").mkdir()
            target = make_package(Path(tmp) / "install")
            (target / "sentinel_history.db").write_text("db", encoding="utf-8")
            (target / "reports").mkdir()
            (target / "operator_notes.txt").write_text("mine", encoding="utf-8")

            plan = upgrade_install.plan_upgrade(source, target)

            self.assertIn("sentinel", plan["replace"])
            self.assertIn("dl_sentinel.py", plan["replace"])
            self.assertIn("tools", plan["replace"])
            self.assertNotIn("sentinel_config.json", plan["replace"])
            self.assertIn("sentinel_config.json", plan["preserve"])
            self.assertIn("sentinel_history.db", plan["preserve"])
            self.assertIn("reports", plan["preserve"])
            self.assertEqual(plan["stale"], ["operator_notes.txt"])

    def test_the_boot_task_files_are_state_not_review_items(self):
        """INSTALL_BOOT_TASK.bat writes RUN_AT_BOOT.bat into the install, and
        the 'DL Sentinel' task runs it at every boot; the wrapper rotates the
        previous run's log to sentinel_log.prev.txt. Listed as stale, they
        invite a tidy-up that silently stops the server starting on boot."""
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            target = make_package(Path(tmp) / "install")
            for name in ("RUN_AT_BOOT.bat", "sentinel_log.txt",
                         "sentinel_log.prev.txt"):
                (target / name).write_text("server's own", encoding="utf-8")

            plan = upgrade_install.plan_upgrade(source, target)

            for name in ("RUN_AT_BOOT.bat", "sentinel_log.txt",
                         "sentinel_log.prev.txt"):
                self.assertIn(name, plan["preserve"])
            self.assertEqual(plan["stale"], [])

    def test_the_packaged_config_is_never_scheduled_for_replacement(self):
        # The regression this script exists to prevent.
        self.assertIn("sentinel_config.json", upgrade_install.PRESERVED)
        self.assertIn("sentinel_history.db", upgrade_install.PRESERVED)

    def test_the_golden_schedule_is_replaced_but_the_database_is_not(self):
        """The two halves of how a schedule change reaches a server.

        `schedule/` is files the package is the golden source of, so the
        upgrade replaces them like any other shipped directory. The rows
        those files describe live in `sentinel_history.db`, which stays
        preserved: applying them is SYNC_SCHEDULE.bat's job, run separately
        with the service stopped, and never a side effect of an upgrade.
        """
        self.assertNotIn("schedule", upgrade_install.PRESERVED)
        self.assertIn("sentinel_history.db", upgrade_install.PRESERVED)
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            (source / "schedule").mkdir()
            (source / "schedule" / "classes.csv").write_text(
                "key,name\nspanish-ii,Spanish II\n", encoding="utf-8")
            target = make_package(Path(tmp) / "install")
            (target / "sentinel_history.db").write_text("db", encoding="utf-8")
            (target / "schedule").mkdir()
            (target / "schedule" / "classes.csv").write_text(
                "key,name\nold-class,Old\n", encoding="utf-8")

            plan = upgrade_install.plan_upgrade(source, target)
            self.assertIn("schedule", plan["replace"])
            self.assertIn("sentinel_history.db", plan["preserve"])

            upgrade_install.perform_upgrade(source, target, plan,
                                            Path(tmp) / "backup")
            self.assertEqual(
                (target / "schedule" / "classes.csv").read_text(),
                "key,name\nspanish-ii,Spanish II\n")
            self.assertEqual((target / "sentinel_history.db").read_text(), "db")


class ConfigComparisonTests(unittest.TestCase):
    def test_reports_added_keys_and_monitor_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(
                Path(tmp) / "new",
                devices=[{"name": "Room A", "ip": "10.0.0.1", "monitor": True},
                         {"name": "Room C", "ip": "10.0.0.3", "monitor": True}],
                extra={"agent_tokens": []})
            target = make_package(
                Path(tmp) / "install",
                devices=[{"name": "Room A", "ip": "10.0.0.1", "monitor": False},
                         {"name": "Room B", "ip": "10.0.0.2", "monitor": True}])

            diff = upgrade_install.compare_configs(
                source / "sentinel_config.json", target / "sentinel_config.json")

            self.assertEqual(diff["keys_added"], ["agent_tokens"])
            self.assertEqual(diff["devices_added"], ["Room C"])
            self.assertEqual(diff["devices_removed"], ["Room B"])
            self.assertEqual(diff["monitor_differs"], ["Room A"])

    def test_identical_configs_report_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            target = make_package(Path(tmp) / "install")
            diff = upgrade_install.compare_configs(
                source / "sentinel_config.json", target / "sentinel_config.json")
            self.assertFalse(any(diff.values()))

    def test_unreadable_config_returns_none_rather_than_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            broken = Path(tmp) / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            self.assertIsNone(upgrade_install.compare_configs(
                source / "sentinel_config.json", broken))
            self.assertIsNone(upgrade_install.compare_configs(
                source / "sentinel_config.json", Path(tmp) / "missing.json"))


class PerformUpgradeTests(unittest.TestCase):
    def test_state_survives_and_removed_modules_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new", version="2.3.0")
            (source / "sentinel" / "alerter.py").write_text("new code\n",
                                                            encoding="utf-8")

            target = make_package(Path(tmp) / "install", version="2.2.0")
            (target / "sentinel" / "alerter.py").write_text("old code\n",
                                                            encoding="utf-8")
            # A module this release drops, plus the stale bytecode beside it.
            (target / "sentinel" / "retired.py").write_text("gone\n",
                                                            encoding="utf-8")
            (target / "sentinel" / "__pycache__").mkdir()
            live_config = {"school_hours": "08:00-14:00",
                           "devices": [{"name": "Room A", "ip": "10.0.0.1",
                                        "monitor": False}]}
            (target / "sentinel_config.json").write_text(
                json.dumps(live_config), encoding="utf-8")
            (target / "sentinel_history.db").write_text("history",
                                                        encoding="utf-8")
            (target / "reports").mkdir()
            (target / "reports" / "digest.html").write_text("<p>kept</p>",
                                                            encoding="utf-8")

            plan = upgrade_install.plan_upgrade(source, target)
            backup = target / "backups" / "upgrade_test"
            upgrade_install.perform_upgrade(source, target, plan, backup)

            # Code replaced, stale module and bytecode gone.
            self.assertEqual((target / "sentinel" / "alerter.py").read_text(),
                             "new code\n")
            self.assertFalse((target / "sentinel" / "retired.py").exists())
            self.assertFalse((target / "sentinel" / "__pycache__").exists())
            self.assertEqual(upgrade_install.read_version(target), "2.3.0")

            # State untouched — the monitor toggle made on the server holds.
            kept = json.loads((target / "sentinel_config.json").read_text())
            self.assertEqual(kept["school_hours"], "08:00-14:00")
            self.assertFalse(kept["devices"][0]["monitor"])
            self.assertEqual((target / "sentinel_history.db").read_text(),
                             "history")
            self.assertEqual((target / "reports" / "digest.html").read_text(),
                             "<p>kept</p>")

            # The config as it was, saved before anything moved.
            self.assertEqual(
                json.loads((backup / "sentinel_config.json").read_text()),
                live_config)

    def test_the_database_is_only_copied_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            target = make_package(Path(tmp) / "install")
            live = sqlite3.connect(target / "sentinel_history.db")
            self.addCleanup(live.close)
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("CREATE TABLE history (value TEXT)")
            live.execute("INSERT INTO history VALUES ('committed WAL data')")
            live.commit()
            self.assertGreater((target / "sentinel_history.db-wal").stat().st_size, 0)
            plan = upgrade_install.plan_upgrade(source, target)

            default_backup = target / "backups" / "default"
            upgrade_install.perform_upgrade(source, target, plan, default_backup)
            self.assertFalse((default_backup / "sentinel_history.db").exists())

            asked_backup = target / "backups" / "asked"
            upgrade_install.perform_upgrade(source, target, plan, asked_backup,
                                            backup_db=True)
            copied = sqlite3.connect(asked_backup / "sentinel_history.db")
            try:
                self.assertEqual(copied.execute("SELECT value FROM history").fetchall(),
                                 [("committed WAL data",)])
                self.assertEqual(copied.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            finally:
                copied.close()
                live.close()

    def test_existing_backup_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new", version="2.3.0")
            target = make_package(Path(tmp) / "install", version="2.2.0")
            backup = Path(tmp) / "backup"
            backup.mkdir()
            evidence = backup / "sentinel_config.json"
            evidence.write_text("previous backup")
            with self.assertRaises(FileExistsError):
                upgrade_install.perform_upgrade(source, target,
                    upgrade_install.plan_upgrade(source, target), backup)
            self.assertEqual(evidence.read_text(), "previous backup")
            self.assertEqual(upgrade_install.read_version(target), "2.2.0")


class MainGuardTests(unittest.TestCase):
    """The refusals. Each one is a way to lose the install's state."""

    def _run(self, **kwargs):
        argv = []
        for key, value in kwargs.items():
            argv += [f"--{key.replace('_', '-')}", str(value)]
        return upgrade_install.main(argv)

    def test_missing_target_is_refused_and_says_to_extract_instead(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            result = self._run(source=source, target=Path(tmp) / "nowhere")
            self.assertIsInstance(result, str)
            self.assertIn("does not exist", result)

    def test_a_target_that_is_not_an_install_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            stranger = Path(tmp) / "documents"
            stranger.mkdir()
            result = self._run(source=source, target=stranger)
            self.assertIsInstance(result, str)
            self.assertIn("Refusing", result)

    def test_upgrading_a_directory_onto_itself_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            both = make_package(Path(tmp) / "same")
            result = self._run(source=both, target=both)
            self.assertIsInstance(result, str)
            self.assertIn("same directory", result)

    def test_dry_run_is_the_default_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new", version="2.3.0")
            target = make_package(Path(tmp) / "install", version="2.2.0")

            self.assertEqual(self._run(source=source, target=target), 0)

            self.assertEqual(upgrade_install.read_version(target), "2.2.0")
            self.assertFalse((target / "backups").exists())

    def test_apply_refuses_while_the_service_is_listening(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new", version="2.3.0")
            target = make_package(Path(tmp) / "install", version="2.2.0")
            original = upgrade_install.service_is_running
            upgrade_install.service_is_running = lambda *a, **kw: True
            try:
                result = upgrade_install.main(
                    ["--source", str(source), "--target", str(target), "--apply"])
            finally:
                upgrade_install.service_is_running = original
            self.assertIsInstance(result, str)
            self.assertIn("STOP_DLSENTINEL.bat", result)
            self.assertEqual(upgrade_install.read_version(target), "2.2.0")

    def test_apply_upgrades_and_records_a_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new", version="2.3.0")
            target = make_package(Path(tmp) / "install", version="2.2.0")
            original = upgrade_install.service_is_running
            upgrade_install.service_is_running = lambda *a, **kw: False
            try:
                result = upgrade_install.main(
                    ["--source", str(source), "--target", str(target), "--apply"])
            finally:
                upgrade_install.service_is_running = original

            self.assertEqual(result, 0)
            self.assertEqual(upgrade_install.read_version(target), "2.3.0")
            reports = list((target / "backups").glob("upgrade_*/upgrade_report.txt"))
            self.assertEqual(len(reports), 1)
            self.assertIn("DL Sentinel upgrade plan", reports[0].read_text())


class RenderTests(unittest.TestCase):
    def test_the_plan_names_the_versions_and_the_preserved_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new", version="2.3.0")
            target = make_package(Path(tmp) / "install", version="2.2.0")
            plan = upgrade_install.plan_upgrade(source, target)
            diff = upgrade_install.compare_configs(
                source / "sentinel_config.json", target / "sentinel_config.json")
            text = upgrade_install.render_plan(source, target, plan, diff,
                                               "2.2.0", "2.3.0")
            self.assertIn("2.2.0", text)
            self.assertIn("2.3.0", text)
            self.assertIn("kept as-is", text)
            self.assertIn("No differences", text)

    def test_an_unreadable_config_is_called_out_rather_than_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_package(Path(tmp) / "new")
            target = make_package(Path(tmp) / "install")
            plan = upgrade_install.plan_upgrade(source, target)
            text = upgrade_install.render_plan(source, target, plan, None,
                                               None, None)
            self.assertIn("compare them by hand", text)
            self.assertIn("unknown", text)


class SwapRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = make_package(self.root / "new", version="2.13.0")
        self.target = make_package(self.root / "install", version="2.12.0")
        self.backup = self.root / "backup"
        self.config = (self.target / "sentinel_config.json").read_bytes()
        patcher = mock.patch.object(upgrade_install.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def apply(self, names):
        upgrade_install.perform_upgrade(self.source, self.target,
                                        {"replace": names}, self.backup)

    def test_held_file_is_retried_without_recopying_the_backup(self):
        real = shutil.copy2
        tries = []
        backups = []
        def held(src, dst, *args, **kwargs):
            if Path(src).name == "sentinel_config.json":
                backups.append(Path(dst))
            if Path(dst) == self.target / "dl_sentinel.py":
                tries.append(1)
                if len(tries) < 3:
                    raise PermissionError("file held")
            return real(src, dst, *args, **kwargs)
        with mock.patch.object(upgrade_install.shutil, "copy2", side_effect=held):
            self.apply(["dl_sentinel.py"])
        self.assertEqual(len(tries), 3)
        self.assertEqual(backups, [self.backup / "sentinel_config.json"])
        self.assertEqual((self.backup / "sentinel_config.json").read_bytes(), self.config)
        self.assertEqual(self.sleep.call_args_list, [mock.call(.25), mock.call(.5)])

    def test_partial_removal_and_partial_copy_finish_without_stale_files(self):
        target = self.target / "sentinel"
        (target / "stale.py").write_text("old only")
        remove, copy = shutil.rmtree, shutil.copytree
        removals, copies = [], []
        def held_remove(path, *args, **kwargs):
            removals.append(1)
            if len(removals) == 1:
                (Path(path) / "__init__.py").unlink()
                raise PermissionError("directory held")
            return remove(path, *args, **kwargs)
        def held_copy(src, dst, *args, **kwargs):
            copies.append(1)
            if len(copies) == 1:
                Path(dst).mkdir()
                (Path(dst) / "__init__.py").write_text("partial")
                raise shutil.Error([(str(src), str(dst), "file held")])
            return copy(src, dst, *args, **kwargs)
        with mock.patch.object(upgrade_install.shutil, "rmtree", side_effect=held_remove), \
                mock.patch.object(upgrade_install.shutil, "copytree", side_effect=held_copy):
            self.apply(["sentinel"])
        self.assertEqual(len(removals), 2)
        self.assertEqual(len(copies), 2)
        self.assertFalse((target / "stale.py").exists())
        self.assertEqual((target / "__init__.py").read_bytes(),
                         (self.source / "sentinel" / "__init__.py").read_bytes())
        self.assertEqual((self.backup / "sentinel_config.json").read_bytes(), self.config)

    def test_persistent_held_file_stops_after_four_attempts(self):
        real = shutil.copy2
        tries = []
        def held(src, dst, *args, **kwargs):
            if Path(dst) == self.target / "dl_sentinel.py":
                tries.append(1)
                Path(dst).write_text("partial")
                raise PermissionError("still held")
            return real(src, dst, *args, **kwargs)
        with mock.patch.object(upgrade_install.shutil, "copy2", side_effect=held):
            with self.assertRaises(PermissionError):
                self.apply(["dl_sentinel.py"])
        self.assertEqual(len(tries), 4)
        self.assertEqual(self.sleep.call_args_list,
                         [mock.call(.25), mock.call(.5), mock.call(1.0)])
        self.assertEqual((self.backup / "sentinel_config.json").read_bytes(), self.config)

    def test_unrelated_file_errors_are_not_retried(self):
        with self.assertRaises(FileNotFoundError):
            self.apply(["missing.py"])
        self.sleep.assert_not_called()


class UpgradeStateDirsTests(unittest.TestCase):
    def test_staging_and_the_updater_launcher_are_install_state(self):
        # Replacing updater\RUN_UPDATER.bat while the task runs it would
        # break cmd mid-file; staging\ holds the package being installed.
        self.assertIn("staging", upgrade_install.PRESERVED)
        self.assertIn("updater", upgrade_install.PRESERVED)


if __name__ == "__main__":
    unittest.main()
