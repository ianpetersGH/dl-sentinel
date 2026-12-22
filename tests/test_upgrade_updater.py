"""The updater (#551): back up (hot), stop, swap, patch config, start, health
gate, restore on failure, prune. Driven end to end against a temporary
install tree and a fake Windows (tests/upgrade_fixtures.py)."""

import hashlib
import json
import shutil
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from upgrade_fixtures import (T0, FakeSystem, db_rows, installed_version,
                              load_installer, make_install, stale_backup_health,
                              write_tree)

from sentinel.upgrade import journal as journal_mod
from sentinel.upgrade.health import baseline
from sentinel.upgrade.updater import Updater


class UpdaterTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        self.install = make_install(self.root / "install", "2.12.0", "aaa1111")
        self.sys = FakeSystem(self.install)
        self.installer = load_installer()

    def stage(self, version="2.13.0", commit="bbb2222", patches=None,
              extra=None):
        staging = self.install / "staging" / f"{version}-{commit}"
        pkg = write_tree(staging / "package", version, commit, extra)
        if patches:
            (pkg / "config_patches").mkdir()
            for p in patches:
                (pkg / "config_patches" / f"{p['version']}.json").write_text(
                    json.dumps(p), "utf-8")
        with zipfile.ZipFile(staging / "package.zip", "w") as archive:
            for path in sorted(pkg.rglob("*")):
                archive.write(path, "DLSentinel-Windows/" + path.relative_to(pkg).as_posix())
        data = (staging / "package.zip").read_bytes()
        return staging, {"version": version, "commit": commit,
                         "sha256": hashlib.sha256(data).hexdigest(),
                         "size": len(data)}

    def request(self, staging=None, manifest=None, **extra):
        if staging is None:
            staging, manifest = self.stage()
        req = {"upgrade_id": "u1", "mode": "upgrade",
               "install_dir": str(self.install), "staging_dir": str(staging),
               "manifest": manifest,
               "from": {"version": "2.12.0", "commit": "aaa1111"},
               "to": {"version": manifest["version"],
                      "commit": manifest["commit"]},
               "requested_at": (self.sys.now() - timedelta(seconds=20))
               .isoformat(timespec="seconds"),
               "health_timeout_sec": 60, "keep_versions": 2}
        req.update(extra)
        return req

    def run_updater(self, req):
        return Updater(req, self.sys, installer=self.installer).run()

    def steps(self, journal):
        return {s["name"]: s["status"] for s in journal.data["steps"]}


class UpdaterExclusionTests(UpdaterTestCase):
    def test_run_holds_the_lock_and_refuses_a_second_updater(self):
        from sentinel.upgrade.activity import UpdaterBusy, updater_lock
        updater = Updater(self.request(), self.sys, installer=self.installer)
        def run_locked():
            with self.assertRaises(UpdaterBusy), updater_lock(self.install):
                self.fail("lock was not held")
            with self.assertRaises(UpdaterBusy):
                Updater(updater.req, self.sys, installer=self.installer).run()
        with mock.patch.object(updater, "_run_locked", side_effect=run_locked):
            updater.run()
        with updater_lock(self.install):
            pass
        self.assertEqual(list((self.install / "backups").iterdir()), [])


class SuccessTests(UpdaterTestCase):
    def test_exhausted_swap_retries_restore_the_untouched_old_backup(self):
        updater = Updater(self.request(), self.sys, installer=self.installer)
        copy = shutil.copytree
        def held(src, dst, *args, **kwargs):
            if Path(src) == Path(updater.req["staging_dir"]) / "package" / "sentinel":
                Path(dst).mkdir(exist_ok=True)
                (Path(dst) / "__init__.py").write_text("partial candidate")
                raise shutil.Error([(str(src), str(dst), "held")])
            return copy(src, dst, *args, **kwargs)
        with mock.patch.object(self.installer.shutil, "copytree", side_effect=held), \
                mock.patch.object(self.installer.time, "sleep") as sleep:
            journal = updater.run()
        self.assertEqual(journal.state, journal_mod.ROLLED_BACK, journal.data)
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertEqual(installed_version(journal.dir / "code"), "2.12.0")
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(db_rows(journal.dir), 3)
        self.assertTrue(json.loads((journal.dir / "manifest.json").read_text())["complete"])

    def test_a_good_package_goes_live_and_the_backup_holds_the_old_one(self):
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.SUCCEEDED, j.data)
        self.assertEqual(installed_version(self.install), "2.13.0")
        self.assertTrue(self.sys.running)
        self.assertTrue(all(s == "done" for s in self.steps(j).values()),
                        self.steps(j))
        manifest = json.loads((j.dir / "manifest.json").read_text())
        self.assertTrue(manifest["complete"])
        self.assertEqual(manifest["from"]["version"], "2.12.0")
        # The backup is the old code, config and a sound DB.
        self.assertIn('"2.12.0"', (j.dir / "code" / "sentinel" /
                                   "__init__.py").read_text())
        self.assertTrue((j.dir / "sentinel_config.json").exists())
        self.assertEqual(db_rows(j.dir), 3)
        # State is untouched.
        self.assertEqual(db_rows(self.install), 3)
        self.assertEqual(self.sys.calls[0], ("end_task", "DL Sentinel"))
        self.assertIn(("run_task", "DL Sentinel"), self.sys.calls)

    def test_config_patches_newer_than_the_running_version_apply(self):
        patches = [
            {"version": "2.12.0", "ops": [{"op": "set", "path": "old",
                                           "value": True}]},
            {"version": "2.13.0", "ops": [
                {"op": "add_if_absent", "path": "web.deploy_token",
                 "value": "${laptop:web.deploy_token}"},
                {"op": "upsert_device", "name": "Room B",
                 "fields": {"ip": "10.0.0.2"}}]}]
        staging, manifest = self.stage(patches=patches)
        req = self.request(staging, manifest, config_values={
            "web": {"deploy_token": "d" * 40}})
        j = self.run_updater(req)
        self.assertEqual(j.state, journal_mod.SUCCEEDED, j.data)
        cfg = json.loads((self.install / "sentinel_config.json").read_text())
        self.assertEqual(cfg["web"]["deploy_token"], "d" * 40)
        self.assertNotIn("old", cfg)              # 2.12.0 is not newer
        self.assertEqual([d["name"] for d in cfg["devices"]],
                         ["Room A", "Room B"])

    def test_prune_keeps_the_last_two_versions_backups_only(self):
        backups = self.install / "backups"
        for stamp, frm in (("20261101_160000", "2.9.0"),
                           ("20261110_160000", "2.10.0"),
                           ("20261120_160000", "2.11.0")):
            d = backups / f"upgrade_{stamp}_{frm}-to-x"
            d.mkdir()
            (d / "manifest.json").write_text(json.dumps(
                {"from": {"version": frm}, "complete": True}))
        nightly = backups / "sentinel_history-2026-12-02.db"
        nightly.write_bytes(b"x")
        sched = backups / "schedule_apply_20261120_100000"
        sched.mkdir()
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.SUCCEEDED, j.data)
        left = sorted(p.name for p in backups.iterdir())
        self.assertIn(j.dir.name, left)                         # 2.12.0
        self.assertIn("upgrade_20261120_160000_2.11.0-to-x", left)
        self.assertNotIn("upgrade_20261110_160000_2.10.0-to-x", left)
        self.assertNotIn("upgrade_20261101_160000_2.9.0-to-x", left)
        self.assertIn(nightly.name, left)
        self.assertIn(sched.name, left)
        self.assertEqual(sorted(j.data["pruned"]["backups"]),
                         ["upgrade_20261101_160000_2.9.0-to-x",
                          "upgrade_20261110_160000_2.10.0-to-x"])

    def test_old_staged_packages_are_pruned_after_success(self):
        for name in ("2.10.0-c", "2.11.0-d"):
            (self.install / "staging" / name).mkdir(parents=True)
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.SUCCEEDED)
        left = {p.name for p in (self.install / "staging").iterdir()
                if p.is_dir()}
        self.assertIn("2.13.0-bbb2222", left)
        self.assertLessEqual(len(left), 2)

    def test_the_backup_runs_hot_and_the_config_is_copied_after_the_stop(self):
        # #583 A1: code and DB while the service runs; config once stopped.
        updater = Updater(self.request(), self.sys, installer=self.installer)
        seen = {}
        real_db = updater._backup_db

        def backup_db(dest):
            seen["running_during_db_copy"] = self.sys.running
            return real_db(dest)
        updater._backup_db = backup_db
        real_end = self.sys.end_task

        def end_and_pause(name):
            real_end(name)
            # A pause the service wrote as it went down.
            cfg = self.install / "sentinel_config.json"
            data = json.loads(cfg.read_text())
            data["paused_note"] = "written while running"
            cfg.write_text(json.dumps(data))
        self.sys.end_task = end_and_pause
        j = updater.run()
        self.assertEqual(j.state, journal_mod.SUCCEEDED, j.data)
        self.assertTrue(seen["running_during_db_copy"])
        names = [s["name"] for s in j.data["steps"]]
        self.assertEqual(names[:5], ["preflight", "backup", "stop",
                                     "backup config", "swap"])
        saved = json.loads((j.dir / "sentinel_config.json").read_text())
        self.assertEqual(saved["paused_note"], "written while running")
        manifest = json.loads((j.dir / "manifest.json").read_text())
        self.assertTrue(manifest["complete"])
        self.assertTrue(manifest["hot"])
        self.assertEqual(manifest["config_sha256"], hashlib.sha256(
            (j.dir / "sentinel_config.json").read_bytes()).hexdigest())
        self.assertEqual(len(manifest["db"]["layout"]), 64)
        self.assertEqual(set(manifest["seconds"]), {
            "code_copy", "db_copy", "integrity", "hash", "config_copy"})
        self.assertGreater(manifest["sizes_before"]["db"], 0)

    def test_the_backup_step_says_what_it_took(self):
        # #583 A3: sizes and sub-timings in the detail and the log.
        j = self.run_updater(self.request())
        steps = {s["name"]: s for s in j.data["steps"]}
        detail = steps["backup"]["detail"]
        for words in ("hot", "code ", "db ", "wal ", "copy ", "integrity ",
                      "hash "):
            self.assertIn(words, detail)
        self.assertIn("backup complete", steps["backup config"]["detail"])
        log = (j.dir / "updater_log.txt").read_text()
        self.assertIn("integrity", log)
        self.assertIn("config copied in", log)


class HealthGateTests(UpdaterTestCase):
    def install_health(self, change):
        real = self.sys.healthz

        def health(port):
            status, body = real(port)
            return change(status, body)
        self.sys.healthz = health

    def monitoring_only(self):
        def change(status, body):
            body["components"]["scheduler"] = {
                "expected": False, "alive": False, "last_ok": None}
            return status, body
        self.install_health(change)

    def stale_backup(self):
        def change(status, body):
            body.update(stale_backup_health())
            return 503, body
        self.install_health(change)

    def test_monitoring_only_upgrade_succeeds(self):
        self.monitoring_only()
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.SUCCEEDED, j.data)

    def test_monitoring_only_drill_restores_successfully(self):
        self.monitoring_only()
        j = self.run_updater(self.request(simulate_health_failure=True))
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertEqual(self.steps(j)["health (restored)"], "done")

    def test_legacy_request_captures_stale_backup_before_stopping(self):
        self.stale_backup()
        req = self.request()
        self.assertNotIn("health_baseline", req)
        real = self.sys.healthz
        reads = []

        def health(port):
            reads.append(list(self.sys.calls))
            return real(port)
        self.sys.healthz = health
        j = self.run_updater(req)
        self.assertEqual(j.state, journal_mod.SUCCEEDED, j.data)
        self.assertEqual(reads[0], [])
        self.assertEqual(j.data["request"]["health_baseline"],
                         baseline(503, stale_backup_health()))
        detail = next(s["detail"] for s in j.data["steps"] if s["name"] == "health")
        self.assertIn("pre-existing backup problem remains", detail)

    def test_stale_backup_does_not_break_automatic_restore(self):
        self.stale_backup()
        j = self.run_updater(self.request(simulate_health_failure=True))
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertEqual(self.steps(j)["health (restored)"], "done")

    def test_new_backup_problem_after_healthy_prepare_rolls_back(self):
        real = self.sys.healthz

        def health(port):
            status, body = real(port)
            if body["build"]["version"] == "2.13.0":
                body.update(stale_backup_health())
                status = 503
            return status, body
        self.sys.healthz = health
        j = self.run_updater(self.request(health_baseline=baseline(200, {})))
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertIn("newest database backup", j.data["reason"])

    def test_down_new_service_rolls_back_despite_preexisting_backup_problem(self):
        self.stale_backup()
        real = self.sys.healthz

        def health(port):
            if installed_version(self.install) == "2.13.0":
                return None, None
            return real(port)
        self.sys.healthz = health
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertIn("no answer", j.data["reason"])

    def test_same_backup_with_older_age_text_is_allowed(self):
        self.stale_backup()
        updater = Updater(self.request(health_baseline=baseline(
            503, stale_backup_health(age="2d"))), self.sys)
        ok, why = updater._healthy(updater.req["from"], T0)
        self.assertTrue(ok, why)

    def test_empty_or_healthy_prepare_baseline_never_accepts_stale_backup(self):
        self.stale_backup()
        for before in ({}, None, baseline(200, {})):
            with self.subTest(before=before):
                updater = Updater(self.request(health_baseline=before), self.sys)
                ok, _why = updater._healthy(updater.req["from"], T0)
                self.assertFalse(ok)

    def test_changed_backup_or_unknown_problem_is_never_allowed(self):
        self.stale_backup()
        _status, original = self.sys.healthz(8090)
        updater = Updater(self.request(health_baseline=baseline(503, original)), self.sys)
        cases = [
            {"backup": {**original["backup"], "last": "2026-11-29T03:00:00"}},
            stale_backup_health(name="sentinel_history-2026-11-29.db"),
            {"backup": {"stale": True, "name": None, "last": None},
             "problems": ["no database backup has ever been written"]},
            {"problems": original["problems"] + ["a new health fault"]},
            {"problems": ["unknown backup problem"]},
            {"problems": []},
        ]
        for changed in cases:
            with self.subTest(changed=changed), mock.patch.object(
                    self.sys, "healthz", return_value=(503, {**original, **changed})):
                ok, _why = updater._healthy(updater.req["from"], T0)
                self.assertFalse(ok)

    def test_unknown_preexisting_problem_is_not_excused(self):
        self.stale_backup()
        _status, body = self.sys.healthz(8090)
        body["problems"].append("a persistent unknown health fault")
        updater = Updater(self.request(health_baseline=baseline(503, body)), self.sys)
        with mock.patch.object(self.sys, "healthz", return_value=(503, body)):
            ok, _why = updater._healthy(updater.req["from"], T0)
        self.assertFalse(ok)

    def test_expected_workers_must_be_present_alive_and_fresh(self):
        self.stale_backup()
        _status, body = self.sys.healthz(8090)
        updater = Updater(self.request(health_baseline=baseline(503, body)), self.sys)
        for name in ("poller", "scheduler", "maintenance"):
            for comp in (None, {"alive": False}, {"alive": True, "last_ok": None},
                         {"alive": True, "last_ok": (T0 - timedelta(minutes=5)).isoformat()},
                         {"alive": True, "last_ok": T0.isoformat(), "stale": True}):
                changed = {**body, "components": {**body["components"], name: comp}}
                with self.subTest(name=name, comp=comp), mock.patch.object(
                        self.sys, "healthz", return_value=(503, changed)):
                    ok, _why = updater._healthy(updater.req["from"], T0)
                    self.assertFalse(ok)

    def test_unavailable_unreadable_or_unexpected_status_still_fails(self):
        self.stale_backup()
        _status, body = self.sys.healthz(8090)
        updater = Updater(self.request(health_baseline=baseline(503, body)), self.sys)
        for response in ((None, None), (503, "not JSON"), (500, body)):
            with self.subTest(response=response), mock.patch.object(
                    self.sys, "healthz", return_value=response):
                ok, _why = updater._healthy(updater.req["from"], T0)
                self.assertFalse(ok)

    def test_old_no_backup_condition_is_allowed(self):
        _status, body = self.sys.healthz(8090)
        body.update(backup={"stale": True, "name": None, "last": None},
                    problems=["no database backup has ever been written"])
        updater = Updater(self.request(health_baseline=baseline(503, body)), self.sys)
        with mock.patch.object(self.sys, "healthz", return_value=(503, body)):
            ok, why = updater._healthy(updater.req["from"], T0)
        self.assertTrue(ok, why)


class RefusedTests(UpdaterTestCase):
    def test_a_stale_request_changes_nothing(self):
        req = self.request(requested_at=(T0 - timedelta(minutes=30))
                           .isoformat(timespec="seconds"))
        j = self.run_updater(req)
        self.assertEqual(j.state, journal_mod.REFUSED)
        self.assertIn("old", j.data["reason"])
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertNotIn(("end_task", "DL Sentinel"), self.sys.calls)

    def test_a_port_held_by_something_else_changes_nothing(self):
        self.sys.foreign_pid = True
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.REFUSED)
        self.assertIn("other.exe", j.data["reason"])
        self.assertEqual(self.sys.calls, [])

    def test_short_disk_changes_nothing(self):
        self.sys.disk = 10
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.REFUSED)
        self.assertIn("disk", j.data["reason"])

    def test_a_tampered_staged_package_is_refused(self):
        staging, manifest = self.stage()
        (staging / "package.zip").write_bytes(b"something else")
        j = self.run_updater(self.request(staging, manifest))
        self.assertEqual(j.state, journal_mod.REFUSED)
        self.assertIn("manifest", j.data["reason"])

    def assert_payload_gone(self, j):
        # #583 A4: the journal and log stay; the backup does not.
        left = sorted(p.name for p in j.dir.iterdir())
        self.assertEqual(left, ["journal.json", "updater_log.txt"])

    def test_a_failed_backup_leaves_the_service_running_unchanged(self):
        def boom(dest):
            raise OSError("disk went away")
        updater = Updater(self.request(), self.sys, installer=self.installer)
        updater._backup_db = boom
        j = updater.run()
        self.assertEqual(j.state, journal_mod.REFUSED)
        self.assertIn("backup failed", j.data["reason"])
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertTrue(self.sys.running)
        self.assertNotIn(("end_task", "DL Sentinel"), self.sys.calls)
        self.assert_payload_gone(j)
        steps = self.steps(j)
        self.assertEqual(steps["backup"], "failed")
        self.assertEqual(steps["stop"], "skipped")

    def test_a_refused_stop_after_the_hot_backup_changes_nothing(self):
        real_end = self.sys.end_task

        def end_then_squat(name):
            real_end(name)
            self.sys.foreign_pid = True
        self.sys.end_task = end_then_squat
        real_run = self.sys.run_task

        def run_and_clear(name):
            self.sys.foreign_pid = False
            real_run(name)
        self.sys.run_task = run_and_clear
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.REFUSED, j.data)
        self.assertIn("could not stop the service, nothing was changed",
                      j.data["reason"])
        self.assertEqual(self.steps(j)["backup"], "done")
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertTrue(self.sys.running)
        self.assert_payload_gone(j)
        self.assertIn("deleted the refused run's backup",
                      (j.dir / "updater_log.txt").read_text())

    def test_a_failed_config_copy_restarts_the_old_version(self):
        updater = Updater(self.request(), self.sys, installer=self.installer)

        def boom():
            raise OSError("config locked")
        updater._backup_config = boom
        j = updater.run()
        self.assertEqual(j.state, journal_mod.REFUSED)
        self.assertIn("config backup failed", j.data["reason"])
        self.assertTrue(self.sys.running)
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assert_payload_gone(j)


class RollbackTests(UpdaterTestCase):
    def assert_rolled_back(self, j, words):
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertIn(words, j.data["reason"])
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertTrue(self.sys.running)
        self.assertEqual(db_rows(self.install), 3)
        cfg = json.loads((self.install / "sentinel_config.json").read_text())
        self.assertEqual(cfg, {"devices": [{"name": "Room A"}],
                               "web": {"api_token": "t"}})

    def test_a_config_that_fails_check_config_is_rolled_back(self):
        staging, manifest = self.stage(patches=[
            {"version": "2.13.0", "ops": [{"op": "set", "path": "bad",
                                           "value": True}]}])
        j = self.run_updater(self.request(staging, manifest))
        self.assert_rolled_back(j, "check-config")

    def test_an_unhealthy_new_build_is_rolled_back(self):
        self.sys.health_fail_versions = {"2.13.0"}
        j = self.run_updater(self.request())
        self.assert_rolled_back(j, "not healthy after 60 s")

    def test_the_wrong_build_answering_is_rolled_back(self):
        self.sys.wrong_build = True
        j = self.run_updater(self.request(health_timeout_sec=30))
        self.assertEqual(j.state, journal_mod.FAILED_DOWN)   # never healthy
        self.assertIn("running 9.9.9", j.data["reason"])

    def test_the_drill_flag_rolls_back(self):
        j = self.run_updater(self.request(simulate_health_failure=True))
        self.assert_rolled_back(j, "simulated")

    def test_a_rollbacks_journal_keeps_the_failed_step(self):
        # The 2026-12-01 drill's journal showed health as done (the restored
        # build's check had written over the failed one) and prune pending.
        j = self.run_updater(self.request(simulate_health_failure=True))
        steps = {s["name"]: s for s in j.data["steps"]}
        self.assertEqual(steps["health"]["status"], "failed")
        self.assertIn("simulated", steps["health"]["detail"])
        self.assertEqual(steps["prune"]["status"], "skipped")
        self.assertIn("rolled back", steps["prune"]["detail"])
        for name in ("restore", "start (restored)", "health (restored)"):
            self.assertEqual(steps[name]["status"], "done", name)
        self.assertIn("2.12.0", steps["health (restored)"]["detail"])
        self.assertNotIn("pending", {s["status"] for s in j.data["steps"]})

    def test_steps_that_never_ran_are_skipped_not_pending(self):
        staging, manifest = self.stage(patches=[
            {"version": "2.13.0", "ops": [{"op": "set", "path": "bad",
                                           "value": True}]}])
        j = self.run_updater(self.request(staging, manifest))
        steps = {s["name"]: s["status"] for s in j.data["steps"]}
        self.assertEqual(steps["config"], "failed")
        self.assertEqual((steps["start"], steps["health"], steps["prune"]),
                         ("skipped", "skipped", "skipped"))

    def test_the_stop_step_says_how_the_service_stopped(self):
        # Started by the task (as after any agent upgrade), the service dies
        # when the task is ended: that used to read "was not running".
        j = self.run_updater(self.request())
        stop = next(s for s in j.data["steps"] if s["name"] == "stop")
        self.assertEqual(stop["detail"],
                         'stopped (pid 4242, by ending task "DL Sentinel")')
        self.assertNotIn(("kill", 4242), self.sys.calls)

    def test_a_service_the_task_does_not_own_is_killed_and_named(self):
        self.sys.end_task = lambda name: None       # started by hand
        j = self.run_updater(self.request())
        stop = next(s for s in j.data["steps"] if s["name"] == "stop")
        self.assertEqual(stop["detail"], "stopped (pid 4242)")
        self.assertIn(("kill", 4242), self.sys.calls)

    def test_a_listener_whose_process_has_just_exited_is_waited_out(self):
        """2026-12-03: after the task was ended, netstat still listed the
        dying service's pid but Windows could no longer name its image, and
        the stop step refused with "port 8090 held by None"."""
        listing = iter([4242, 4242, 4242])   # preflight, before, after
        self.sys.listener_pid = lambda port: next(listing, None)
        self.sys.process_image = lambda pid: (
            str(self.sys.install / "python_embed" / "python.exe")
            if self.sys.running else None)
        j = self.run_updater(self.request())
        stop = next(s for s in j.data["steps"] if s["name"] == "stop")
        self.assertEqual(stop["status"], "done")
        self.assertEqual(stop["detail"],
                         'stopped (pid 4242, by ending task "DL Sentinel")')
        self.assertNotIn(("kill", 4242), self.sys.calls)

    def test_a_named_foreign_listener_still_refuses_the_stop(self):
        real_end = self.sys.end_task

        def end_then_squat(name):
            real_end(name)
            self.sys.foreign_pid = True
        self.sys.end_task = end_then_squat
        j = self.run_updater(self.request())
        stop = next(s for s in j.data["steps"] if s["name"] == "stop")
        self.assertEqual(stop["status"], "failed")
        self.assertIn("other.exe", stop["detail"])

    def test_a_service_that_was_down_is_said_to_be_down(self):
        self.sys.running = False
        j = self.run_updater(self.request())
        stop = next(s for s in j.data["steps"] if s["name"] == "stop")
        self.assertEqual(stop["detail"], "was not running")

    def new_build_writes(self, alter=False, rows=2):
        """An updater whose new build (first start only) writes rows, and
        with `alter` adds a column, as a migration would."""
        staging, manifest = self.stage()
        updater = Updater(self.request(staging, manifest), self.sys,
                          installer=self.installer)
        real_start = updater._start
        starts = []

        def start_then_write():
            if not starts:
                db = sqlite3.connect(str(self.install / "sentinel_history.db"))
                if alter:
                    db.execute("ALTER TABLE t ADD COLUMN extra TEXT")
                db.executemany("INSERT INTO t (n) VALUES (?)",
                               [(100 + i,) for i in range(rows)])
                db.commit()
                db.close()
            starts.append(1)
            return real_start()
        updater._start = start_then_write
        self.sys.health_fail_versions = {"2.13.0"}
        return updater

    def test_a_db_whose_layout_changed_is_replaced_with_its_sidecars(self):
        updater = self.new_build_writes(alter=True)
        real_stop = updater._stop

        def stop_leaving_sidecars():
            # The new build leaves WAL/SHM behind; the restore must not
            # keep them.
            out = real_stop()
            if self.sys.calls.count(("end_task", "DL Sentinel")) == 2:
                (self.install / "sentinel_history.db-wal").write_bytes(b"w")
                (self.install / "sentinel_history.db-shm").write_bytes(b"s")
            return out
        updater._stop = stop_leaving_sidecars
        j = updater.run()
        self.assertEqual(j.state, journal_mod.ROLLED_BACK)
        self.assertFalse((self.install / "sentinel_history.db-wal").exists())
        self.assertFalse((self.install / "sentinel_history.db-shm").exists())
        self.assertEqual(db_rows(self.install), 3)
        restore = next(s for s in j.data["steps"] if s["name"] == "restore")
        self.assertNotIn("database kept", restore["detail"])

    def test_a_db_whose_layout_is_unchanged_is_kept(self):
        # #583 A2: rows written since the backup survive the rollback.
        j = self.new_build_writes(alter=False, rows=2).run()
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertEqual(db_rows(self.install), 5)
        restore = next(s for s in j.data["steps"] if s["name"] == "restore")
        self.assertIn("database kept: layout unchanged", restore["detail"])
        self.assertIn("database kept", (j.dir / "updater_log.txt").read_text())

    def test_an_unreadable_live_db_is_restored(self):
        updater = self.new_build_writes(rows=1)
        real_stop = updater._stop

        def stop_then_break():
            out = real_stop()
            if self.sys.calls.count(("end_task", "DL Sentinel")) == 2:
                (self.install / "sentinel_history.db").write_bytes(b"junk" * 64)
            return out
        updater._stop = stop_then_break
        j = updater.run()
        self.assertEqual(j.state, journal_mod.ROLLED_BACK, j.data)
        self.assertEqual(db_rows(self.install), 3)
        self.assertIn("unreadable", (j.dir / "updater_log.txt").read_text())

    def test_files_the_new_version_added_are_removed_on_restore(self):
        staging, manifest = self.stage(extra={"newthing/x.txt": "new"})
        self.sys.health_fail_versions = {"2.13.0"}
        j = self.run_updater(self.request(staging, manifest))
        self.assertEqual(j.state, journal_mod.ROLLED_BACK)
        self.assertFalse((self.install / "newthing").exists())

    def test_when_the_old_version_will_not_come_back_it_is_failed_down(self):
        self.sys.health_fail = True
        j = self.run_updater(self.request())
        self.assertEqual(j.state, journal_mod.FAILED_DOWN)
        self.assertIn("restore failed too", j.data["reason"])

    def test_a_failed_upgrade_prunes_nothing(self):
        old = self.install / "backups" / "upgrade_20261101_160000_2.9.0-to-x"
        old.mkdir()
        self.sys.health_fail_versions = {"2.13.0"}
        self.run_updater(self.request())
        self.assertTrue(old.exists())


class RestoreModeTests(UpdaterTestCase):
    def test_recovery_uses_the_interrupted_runs_health_baseline(self):
        real = self.sys.healthz

        def health(port):
            _status, body = real(port)
            body.update(stale_backup_health())
            return 503, body
        self.sys.healthz = health
        stuck = self.die_in("_apply_config")
        self.assertEqual(stuck.data["request"]["health_baseline"],
                         baseline(503, stale_backup_health()))
        staging, manifest = self.stage("2.14.0", "ccc3333")
        new = self.run_updater(self.request(
            staging, manifest, upgrade_id="u2", health_baseline=baseline(200, {})))
        self.assertEqual(new.state, journal_mod.REFUSED)
        stuck = journal_mod.Journal.load(stuck.dir)
        self.assertEqual(stuck.state, journal_mod.ROLLED_BACK, stuck.data)
        self.assertEqual(installed_version(self.install), "2.12.0")

    def test_restore_puts_the_named_backup_back(self):
        j = self.run_updater(self.request())
        self.assertEqual(installed_version(self.install), "2.13.0")
        backup_id = j.dir.name
        self.sys.sleep(60)
        r = Updater({"upgrade_id": "r1", "mode": "restore",
                     "install_dir": str(self.install),
                     "backup_id": backup_id,
                     "from": {"version": "2.13.0"},
                     "requested_at": self.sys.now().isoformat()},
                    self.sys).run()
        self.assertEqual(r.state, journal_mod.SUCCEEDED, r.data)
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertTrue(r.dir.name.startswith("restore_"))

    def test_restore_always_puts_the_database_back(self):
        # upgrade_rollback keeps today's behaviour (the operator, #583).
        j = self.run_updater(self.request())
        add_row(self.install)
        self.sys.sleep(60)
        r = Updater({"upgrade_id": "r1", "mode": "restore",
                     "install_dir": str(self.install),
                     "backup_id": j.dir.name,
                     "from": {"version": "2.13.0"},
                     "requested_at": self.sys.now().isoformat()},
                    self.sys).run()
        self.assertEqual(r.state, journal_mod.SUCCEEDED, r.data)
        self.assertEqual(db_rows(self.install), 3)

    def test_restore_skips_incomplete_backups(self):
        good = self.run_updater(self.request())
        self.sys.sleep(60)
        bad = self.install / "backups" / "upgrade_20261203_170000_x-to-y"
        bad.mkdir()
        (bad / "journal.json").write_text("{}")
        (bad / "manifest.json").write_text(json.dumps(
            {"from": {"version": "2.13.0"}, "complete": False}))
        updater = Updater({"upgrade_id": "r1", "mode": "restore",
                           "install_dir": str(self.install),
                           "backup_id": "latest"}, self.sys)
        self.assertEqual(updater._restore_target().name, good.dir.name)

    def test_restore_with_no_backup_is_refused(self):
        r = Updater({"upgrade_id": "r1", "mode": "restore",
                     "install_dir": str(self.install), "backup_id": "latest",
                     "requested_at": self.sys.now().isoformat()},
                    self.sys).run()
        self.assertEqual(r.state, journal_mod.REFUSED)

    def test_a_journal_stuck_running_is_restored_before_anything_else(self):
        # An updater that died after its swap: backup complete, new code in.
        j = self.run_updater(self.request())
        j.data["state"] = journal_mod.RUNNING
        j.data["upgrade_id"] = "dead"
        j.save()
        self.sys.sleep(60)
        staging, manifest = self.stage("2.14.0", "ccc3333")
        new = self.run_updater(self.request(staging, manifest,
                                            upgrade_id="u2"))
        self.assertEqual(new.state, journal_mod.REFUSED)
        self.assertIn("restored first", new.data["reason"])
        stuck = journal_mod.Journal.load(j.dir)
        self.assertEqual(stuck.state, journal_mod.ROLLED_BACK)
        self.assertEqual(installed_version(self.install), "2.12.0")

    def test_explicit_recovery_scrubs_killed_request_values_under_lock(self):
        from sentinel.upgrade.activity import UpdaterBusy, updater_lock
        stuck = self.die_in("_swap", after=True)
        path = self.install / "staging" / "current_request.json"
        path.write_text(json.dumps({"mode": "upgrade", "config_values": {
            "web.secret_key": "synthetic-stale-secret"}}), "utf-8")
        request = {"mode": "restore", "install_dir": str(self.install),
                   "backup_id": stuck.dir.name, "upgrade_id": "recovery"}
        with updater_lock(self.install), self.assertRaises(UpdaterBusy):
            Updater(request, self.sys).run()
        self.assertIn("synthetic-stale-secret", path.read_text("utf-8"))
        restored = Updater(request, self.sys).run()
        self.assertEqual(restored.state, journal_mod.SUCCEEDED)
        self.assertNotIn("config_values", json.loads(path.read_text("utf-8")))
        self.assertNotIn("synthetic-stale-secret", path.read_text("utf-8"))
        self.assertEqual(journal_mod.Journal.load(stuck.dir).state, journal_mod.ROLLED_BACK)

    def die_in(self, method, req=None, after=False):
        """Run an updater that dies inside `method` (at its end with
        `after`), leaving its journal `running`."""
        updater = Updater(req or self.request(upgrade_id="dead"), self.sys,
                          installer=self.installer)
        real = getattr(updater, method)

        def die(*args, **kwargs):
            if after:
                real(*args, **kwargs)
            raise KeyboardInterrupt("updater killed")
        setattr(updater, method, die)
        with self.assertRaises(KeyboardInterrupt):
            updater.run()
        self.assertEqual(updater.journal.state, journal_mod.RUNNING)
        self.sys.sleep(60)
        return updater.journal

    def next_upgrade(self):
        staging, manifest = self.stage("2.14.0", "ccc3333")
        return self.run_updater(self.request(staging, manifest,
                                             upgrade_id="u2"))

    def test_a_run_stuck_before_its_swap_is_closed_not_restored(self):
        # #583: the backup was complete but nothing had been changed, and
        # restoring would put back an older database for nothing.
        stuck = self.die_in("_backup_config", after=True)
        self.assertTrue(json.loads(
            (stuck.dir / "manifest.json").read_text())["complete"])
        self.assertFalse(self.sys.running)
        add_row(self.install)
        new = self.next_upgrade()
        self.assertEqual(new.state, journal_mod.REFUSED)
        self.assertIn("nothing had been changed", new.data["reason"])
        stuck = journal_mod.Journal.load(stuck.dir)
        self.assertEqual(stuck.state, journal_mod.REFUSED)
        self.assertIn("nothing was changed", stuck.data["reason"])
        self.assertEqual(self.steps(stuck)["backup config"], "failed")
        self.assertEqual(self.steps(stuck)["swap"], "skipped")
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertEqual(db_rows(self.install), 4)
        self.assertTrue(self.sys.running)
        self.assertEqual(sorted(p.name for p in stuck.dir.iterdir()),
                         ["journal.json", "updater_log.txt"])

    def test_a_run_stuck_in_its_hot_backup_leaves_the_service_alone(self):
        stuck = self.die_in("_backup_db")
        self.assertTrue(self.sys.running)
        self.sys.calls.clear()
        self.next_upgrade()
        stuck = journal_mod.Journal.load(stuck.dir)
        self.assertEqual(stuck.state, journal_mod.REFUSED)
        self.assertNotIn(("run_task", "DL Sentinel"), self.sys.calls)
        self.assertTrue(self.sys.running)

    def test_a_run_stuck_after_its_swap_keeps_an_unchanged_database(self):
        stuck = self.die_in("_apply_config")
        self.assertEqual(installed_version(self.install), "2.13.0")
        add_row(self.install)
        new = self.next_upgrade()
        self.assertIn("restored first", new.data["reason"])
        stuck = journal_mod.Journal.load(stuck.dir)
        self.assertEqual(stuck.state, journal_mod.ROLLED_BACK, stuck.data)
        self.assertEqual(installed_version(self.install), "2.12.0")
        self.assertEqual(db_rows(self.install), 4)
        steps = self.steps(stuck)
        self.assertEqual(steps["config"], "failed")
        self.assertEqual(steps["health (restored)"], "done")
        self.assertNotIn("pending", steps.values())

    def test_a_restore_stuck_part_way_is_finished(self):
        j = self.run_updater(self.request())
        self.sys.sleep(60)
        req = {"upgrade_id": "r1", "mode": "restore",
               "install_dir": str(self.install), "backup_id": j.dir.name,
               "from": {"version": "2.13.0"}}
        stuck = self.die_in("_restore_files", req)
        r = Updater({**req, "upgrade_id": "r2"}, self.sys).run()
        stuck = journal_mod.Journal.load(stuck.dir)
        self.assertEqual(stuck.state, journal_mod.SUCCEEDED, stuck.data)
        self.assertIn("later updater run", stuck.data["reason"])
        self.assertEqual(r.state, journal_mod.SUCCEEDED, r.data)
        self.assertEqual(installed_version(self.install), "2.12.0")


def add_row(install):
    db = sqlite3.connect(str(install / "sentinel_history.db"))
    db.execute("INSERT INTO t VALUES (99)")
    db.commit()
    db.close()


if __name__ == "__main__":
    unittest.main()
