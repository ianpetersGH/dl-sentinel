"""The upgrade routes (#551), driven by the laptop's real DeployClient
through the Flask test client: signing, staging and its dry run, apply,
status, backups, rollback, and the start-up announcement."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from fixtures import WebTestCase
from upgrade_fixtures import FakeSystem, make_install, package_zip

from sentinel.upgrade import journal as journal_mod
from sentinel.upgrade import signing
from sentinel.upgrade.client import DeployClient, DeployError
from sentinel.upgrade.updater import Updater
from sentinel.web import upgrade as routes

DEPLOY = "d" * 40
PATCH = {"version": "2.13.0", "ops": [
    {"op": "add_if_absent", "path": "web.deploy_token",
     "value": "${laptop:web.deploy_token}"},
    {"op": "set", "path": "upgrade", "value": {"keep_versions": 2}}]}


class UpgradeRouteTests(WebTestCase):
    logged_in = False

    def setUp(self):
        super().setUp()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.tmp = Path(tmp)
        self.install = make_install(self.tmp / "install", config={
            "devices": [{"name": "Room A"}],
            "web": {"api_token": "t" * 32, "users": [{"username": "ian",
                                                 "password_hash": "h"}]}})
        self.service.config.web.deploy_token = DEPLOY
        # The running build is pinned: these packages are "2.13.0", and the
        # real __version__ reaches and passes that number as releases go by.
        running = mock.patch(
            "sentinel.web.upgrade.build_info",
            return_value={"version": "2.12.0", "commit": "aaa1111",
                          "built_at": "2026-11-30T18:02:01Z", "dirty": False,
                          "source": "package",
                          "label": "v2.12.0 · aaa1111"})
        running.start()
        self.addCleanup(running.stop)
        self.app.config["INSTALL_DIR"] = str(self.install)
        self.sys = FakeSystem(self.install)
        self.app.extensions["upgrade_system"] = self.sys
        self.deploy = DeployClient("http://sentinel", DEPLOY,
                                   transport=self.transport)
        # The laptop's config, for ${laptop:...} values.
        self.laptop = self.tmp / "laptop_config.json"
        self.laptop.write_text(json.dumps({"web": {"deploy_token": DEPLOY}}))
        p = mock.patch("sentinel.upgrade.client.REPO_CONFIG", self.laptop)
        p.start()
        self.addCleanup(p.stop)

    def transport(self, method, url, headers=None, data=None, timeout=None):
        path = url.replace("http://sentinel", "")
        response = self.client.open(path, method=method, headers=headers,
                                    data=data)
        body = response.get_data()
        if response.status_code >= 400:
            raise HTTPError(url, response.status_code, "", {}, BytesIO(body))
        return response.status_code, dict(response.headers), body

    def write_package(self, **kwargs):
        path = self.tmp / "DLSentinel-Windows.zip"
        path.write_bytes(package_zip(**kwargs))
        return path

    def prepare(self, **kwargs):
        patches = kwargs.pop("patches", [PATCH])
        return self.deploy.prepare(
            package_path=self.write_package(patches=patches, **kwargs))


class SigningGateTests(UpgradeRouteTests):
    def test_unsigned_bearer_and_session_requests_are_refused(self):
        r = self.client.get("/api/admin/upgrade/status")
        self.assertEqual(r.status_code, 401)
        r = self.client.get("/api/admin/upgrade/status",
                            headers={"Authorization": "Bearer t"})
        self.assertEqual(r.status_code, 401)

    def test_a_replayed_request_is_refused(self):
        header = signing.make_header(DEPLOY, "GET",
                                     "/api/admin/upgrade/status", b"")
        first = self.client.get("/api/admin/upgrade/status",
                                headers={signing.HEADER: header})
        again = self.client.get("/api/admin/upgrade/status",
                                headers={signing.HEADER: header})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(again.status_code, 401)
        self.assertIn("replayed", again.get_json()["description"])

    def test_deploy_from_pins_the_address(self):
        self.service.config.web.deploy_from = ["10.1.2.3"]
        with self.assertRaises(DeployError) as caught:
            self.deploy.status()
        self.assertIn("403", str(caught.exception))

    def test_without_a_deploy_token_the_routes_do_not_exist(self):
        self.service.config.web.deploy_token = ""
        with self.assertRaises(DeployError) as caught:
            self.deploy.backups()
        self.assertIn("404", str(caught.exception))


class StageTests(UpgradeRouteTests):
    def test_a_good_package_is_staged_and_dry_run(self):
        result = self.prepare()
        self.assertEqual(result["to"], {"version": "2.13.0",
                                        "commit": "bbb2222"})
        self.assertIn("sentinel", result["plan"]["replace"])
        self.assertIn("sentinel_config.json", result["plan"]["preserve"])
        self.assertEqual(result["flags"], [])
        self.assertTrue(result["window"]["open"])
        self.assertTrue(result["token"])
        diff = {c["path"]: c for c in result["config_diff"]}
        self.assertEqual(diff["web.deploy_token"]["after"], "****dd")
        self.assertEqual(diff["upgrade"]["after"], {"keep_versions": 2})
        self.assertEqual(result["release_checks"], "1. check it\n")
        # Neither build carries a layout fingerprint: unknown, not a flag.
        self.assertEqual(result["db_layout"], {"running": None,
                                               "package": None,
                                               "changed": None})
        staged = Path(result["staging_dir"])
        self.assertTrue((staged / "package" / "dl_sentinel.py").exists())
        # The previews held secrets; they are gone.
        self.assertFalse((staged / "config_preview.json").exists())
        # Nothing outside staging/ was written.
        cfg = json.loads((self.install / "sentinel_config.json").read_text())
        self.assertNotIn("deploy_token", cfg["web"])

    def test_a_config_error_and_a_missing_laptop_value_are_flags(self):
        self.laptop.write_text("{}")
        bad = {"version": "2.13.0", "ops": [
            {"op": "set", "path": "bad", "value": True},
            {"op": "add_if_absent", "path": "web.deploy_token",
             "value": "${laptop:web.deploy_token}"}]}
        codes = [f["code"] for f in self.prepare(patches=[bad])["flags"]]
        self.assertIn("config_error", codes)
        self.assertIn("unresolved_placeholder", codes)

    def test_only_new_check_config_warnings_are_flags(self):
        cfg = json.loads((self.install / "sentinel_config.json").read_text())
        cfg["warn"] = "already there"
        (self.install / "sentinel_config.json").write_text(json.dumps(cfg))
        self.assertEqual(self.prepare()["flags"], [])
        new = {"version": "2.13.0", "ops": [
            {"op": "set", "path": "warn", "value": "brand new"}]}
        flags = self.prepare(patches=[new])["flags"]
        self.assertEqual([f["code"] for f in flags], ["config_new_warning"])
        self.assertIn("brand new", flags[0]["text"])

    def test_gate_conditions_are_flags_at_stage(self):
        self.sys.tasks.discard("DL Sentinel Updater")
        self.sys.disk = 1
        with mock.patch.object(routes, "window_status", return_value={
                "open": False, "reason": "classes run until 14:50 today",
                "next_open": "2026-12-03T14:50"}):
            codes = {f["code"] for f in self.prepare()["flags"]}
        self.assertEqual(codes, {"task_missing", "disk_short", "outside_window"})

    def test_refusals(self):
        cases = [
            ("hash_mismatch", lambda m: m.update(sha256="0" * 64)),
            ("bad_manifest", lambda m: m.update(version="2.13")),
            ("bad_manifest", lambda m: m.update(commit="a&b")),
        ]
        data = package_zip()
        for code, change in cases:
            manifest = {"version": "2.13.0", "commit": "bbb2222",
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "size": len(data)}
            change(manifest)
            with self.subTest(code=code), self.assertRaises(DeployError) as e:
                self._stage_raw(data, manifest)
            self.assertIn(code, str(e.exception))

    def _stage_raw(self, data, manifest):
        from sentinel.upgrade.client import multipart
        body, ctype = multipart({"manifest": json.dumps(manifest),
                                 "config_values": "{}"},
                                {"package": ("p.zip", data)})
        return self.deploy.request("POST", "/api/admin/upgrade/stage",
                                   raw=body, content_type=ctype)

    def test_unsafe_zips_are_refused(self):
        def slip(zf):
            zf.writestr("DLSentinel-Windows/../evil.txt", "x")

        def outside(zf):
            zf.writestr("other/evil.txt", "x")

        for mangle in (slip, outside):
            data = package_zip(mangle=mangle)
            manifest = {"version": "2.13.0", "commit": "bbb2222",
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "size": len(data)}
            with self.assertRaises(DeployError) as e:
                self._stage_raw(data, manifest)
            self.assertIn("unsafe_zip", str(e.exception))
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_a_downgrade_is_refused_and_a_dirty_build_refused_on_the_laptop(self):
        with self.assertRaises(DeployError) as e:
            self.prepare(version="1.0.0")
        self.assertIn("downgrade", str(e.exception))
        with self.assertRaises(DeployError) as e:
            self.prepare(dirty=True)
        self.assertIn("uncommitted", str(e.exception))

    def test_a_package_for_another_version_than_asked_is_refused(self):
        path = self.write_package()
        with self.assertRaises(DeployError) as e:
            self.deploy.prepare(version="2.14.0", package_path=path)
        self.assertIn("not 2.14.0", str(e.exception))


class ApplyTests(UpgradeRouteTests):
    def test_fatal_prepare_flags_cannot_apply_even_with_overrides(self):
        cases = [
            ("config_error", {"op": "set", "path": "bad", "value": True}),
            ("unresolved_placeholder", {"op": "set", "path": "missing",
                                        "value": "${laptop:missing}"}),
        ]
        for code, operation in cases:
            with self.subTest(code=code):
                staged = self.prepare(patches=[{"version": "2.13.0",
                                                 "ops": [operation]}])
                self.assertIn(code, [f["code"] for f in staged["flags"]])
                with self.assertRaises(DeployError) as caught:
                    self.deploy.apply(staged["token"], allow_outside_window=True,
                                      allow_test_failure=True)
                self.assertIn("409", str(caught.exception))
                self.assertIn(code, str(caught.exception))
                self.assertFalse((self.install / "staging" / "current_request.json").exists())
                self.assertFalse((self.install / "staging" / "current_request.cmd").exists())
                self.assertNotIn(("run_task", "DL Sentinel Updater"), self.sys.calls)
                self.assertEqual(list((self.install / "backups").iterdir()), [])

    def test_apply_writes_the_request_and_starts_the_updater(self):
        staged = self.prepare()
        accepted = self.deploy.apply(staged["token"])
        self.assertTrue(accepted["accepted"])
        req = json.loads((self.install / "staging" /
                          "current_request.json").read_text())
        self.assertEqual(req["mode"], "upgrade")
        self.assertEqual(req["to"]["version"], "2.13.0")
        self.assertEqual(req["config_values"],
                         {"web": {"deploy_token": DEPLOY}})
        self.assertFalse(req["simulate_health_failure"])
        cmd = (self.install / "staging" / "current_request.cmd").read_text()
        self.assertIn('set "UPDATER_MODE=upgrade"', cmd)
        self.assertIn("upgrade_bootstrap.py", cmd)
        self.assertIn("updater", cmd)
        self.assertEqual(req["tree_sha256"], staged["tree_sha256"])
        self.assertEqual(req["validation"]["bootstrap"], "installed-copy")
        raw = (self.install / "staging" / "current_request.cmd").read_bytes()
        self.assertIn(b'set "UPDATER_MODE=upgrade"\r\n', raw)
        self.assertNotIn(b"\r\r\n", raw)
        self.assertEqual(self.sys.calls[-1], ("run_task", "DL Sentinel Updater"))

    def test_apply_refuses_extracted_tree_tampering_before_launch(self):
        staged = self.prepare()
        (Path(staged["staging_dir"]) / "package" / "tools" / "remote_upgrade.py").write_text("changed")
        with self.assertRaisesRegex(DeployError, "integrity"):
            self.deploy.apply(staged["token"])
        self.assertNotIn(("run_task", "DL Sentinel Updater"), self.sys.calls)
        self.assertFalse((self.install / "staging" / "current_request.json").exists())

    def test_task_launch_failure_scrubs_request_secrets(self):
        staged = self.prepare()
        with mock.patch.object(self.sys, "run_task", side_effect=OSError("task unavailable")), \
                self.assertRaises(DeployError):
            self.deploy.apply(staged["token"])
        req = json.loads((self.install / "staging" / "current_request.json").read_text())
        self.assertNotIn("config_values", req)
        self.assertNotIn(DEPLOY, json.dumps(req))

    def test_the_request_names_the_port_the_service_serves(self):
        """run_server records it; the updater stops and health-checks the
        service there, not on a fixed 8090 (#583 C3)."""
        self.app.config["SERVICE_PORT"] = 18090
        staged = self.prepare()
        self.deploy.apply(staged["token"])
        req = json.loads((self.install / "staging" /
                          "current_request.json").read_text())
        self.assertEqual(req["port"], 18090)

    def test_a_token_is_good_once(self):
        staged = self.prepare()
        self.deploy.apply(staged["token"])
        with self.assertRaises(DeployError) as e:
            self.deploy.apply(staged["token"])
        self.assertIn("409", str(e.exception))

    def test_outside_the_window_needs_the_override(self):
        staged = self.prepare()
        closed = {"open": False, "reason": "ASL is on air", "next_open": None}
        with mock.patch.object(routes, "window_status", return_value=closed):
            with self.assertRaises(DeployError) as e:
                self.deploy.apply(staged["token"])
            self.assertIn("outside_window", str(e.exception))
            staged = self.prepare()
            self.assertTrue(self.deploy.apply(
                staged["token"], allow_outside_window=True)["accepted"])

    def test_the_drill_flag_needs_its_companion(self):
        staged = self.prepare()
        self.deploy.apply(staged["token"], simulate_health_failure=True)
        req = json.loads((self.install / "staging" /
                          "current_request.json").read_text())
        self.assertFalse(req["simulate_health_failure"])
        staged = self.prepare()
        self.deploy.apply(staged["token"], simulate_health_failure=True,
                          allow_test_failure=True)
        req = json.loads((self.install / "staging" /
                          "current_request.json").read_text())
        self.assertTrue(req["simulate_health_failure"])

    def test_an_upgrade_in_progress_or_a_fleet_job_refuses(self):
        staged = self.prepare()
        journal_mod.Journal.create(self.install / "backups" / "upgrade_x",
                                   "u0", "upgrade", {}, {}, ["preflight"])
        with self.assertRaises(DeployError) as e:
            self.deploy.apply(staged["token"])
        self.assertIn("upgrade_in_progress", str(e.exception))


class HealthBaselineRouteTests(UpgradeRouteTests):
    def setUp(self):
        super().setUp()
        self.service.config.scheduling_enabled = False
        self.service.poller.thread = mock.Mock(is_alive=lambda: True)
        self.service.maintenance_thread._thread = mock.Mock(is_alive=lambda: True)
        self.service.maintenance_thread.backup_dir = self.tmp / "nightly"
        self.service.maintenance_thread.backup_dir.mkdir()
        for name in ("poller", "maintenance"):
            self.service.db.record_heartbeat(name)

    def old_backup(self):
        backup = self.service.maintenance_thread.backup_dir / "sentinel_history-2026-11-30.db"
        self.service.db.backup_to(backup)
        old = (datetime.now() - timedelta(days=3)).timestamp()
        os.utime(backup, (old, old))

    def applied_request(self):
        return json.loads((self.install / "staging" / "current_request.json").read_text())

    def check_health(self, req):
        response = self.client.get("/healthz")
        body = response.get_json()
        with mock.patch.object(self.sys, "healthz", return_value=(response.status_code, body)):
            return Updater(req, self.sys)._healthy(body["build"], self.service.started_at)

    def test_prepare_reports_stale_backup_and_apply_keeps_server_baseline(self):
        self.old_backup()
        staged = self.prepare()
        before = staged["health_baseline"]
        self.assertEqual(before["status"], 503)
        self.assertIn("newest database backup", before["problems"][0])
        self.assertTrue(before["backup"]["stale"])
        self.assertEqual(staged["flags"], [])
        self.deploy.request("POST", "/api/admin/upgrade/apply", {
            "token": staged["token"], "health_baseline": {"status": 200}})
        req = self.applied_request()
        self.assertEqual(req["health_baseline"], before)
        ok, why = self.check_health(req)
        self.assertTrue(ok, why)
        self.assertIn("pre-existing backup problem", why)
        # A successful upgrade gate does not change the watchdog contract.
        self.assertEqual(self.client.get("/healthz").status_code, 503)

    def test_new_stale_backup_cannot_be_added_to_the_baseline_by_apply(self):
        staged = self.prepare()
        self.assertEqual(staged["health_baseline"]["status"], 200)
        self.old_backup()
        forged = self.prepare()["health_baseline"]
        self.deploy.request("POST", "/api/admin/upgrade/apply", {
            "token": staged["token"], "health_baseline": forged})
        req = self.applied_request()
        self.assertEqual(req["health_baseline"], staged["health_baseline"])
        ok, why = self.check_health(req)
        self.assertFalse(ok, why)
        self.assertIn("newest database backup", why)

    def test_a_new_stopped_worker_fails_alongside_the_old_backup(self):
        self.old_backup()
        staged = self.prepare()
        self.deploy.apply(staged["token"])
        self.service.poller.thread = None
        ok, why = self.check_health(self.applied_request())
        self.assertFalse(ok, why)
        self.assertIn("poller not alive", why)

    def test_monitoring_only_health_is_accepted_after_prepare(self):
        staged = self.prepare()
        self.deploy.apply(staged["token"])
        ok, why = self.check_health(self.applied_request())
        self.assertTrue(ok, why)


class StatusAndRollbackTests(UpgradeRouteTests):
    def test_status_reads_the_latest_journal_and_its_log(self):
        j = journal_mod.Journal.create(self.install / "backups" / "upgrade_y",
                                       "u9", "upgrade", {"version": "2.12.0"},
                                       {"version": "2.13.0"}, ["preflight"])
        j.begin("preflight")
        status = self.deploy.status()
        self.assertTrue(status["reachable"])
        self.assertEqual(status["journal"]["upgrade_id"], "u9")
        self.assertTrue(any("[preflight] started" in line
                            for line in status["log_tail"]))

    def test_status_says_unreachable_rather_than_failing(self):
        def down(*_a, **_k):
            raise OSError("connection refused")
        client = DeployClient("http://sentinel", DEPLOY, transport=down)
        status = client.status()
        self.assertFalse(status["reachable"])
        self.assertIn("work network", status["detail"])

    def test_backups_list_and_rollback_writes_a_restore_request(self):
        d = self.install / "backups" / "upgrade_20261201_160000_2.11.0-to-2.12.0"
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps(
            {"from": {"version": "2.11.0"}, "complete": True}))
        listed = self.deploy.backups()
        self.assertEqual(listed["backups"][0]["id"], d.name)
        self.assertTrue(listed["backups"][0]["kept"])
        self.deploy.rollback(d.name)
        req = json.loads((self.install / "staging" /
                          "current_request.json").read_text())
        self.assertEqual((req["mode"], req["backup_id"]), ("restore", d.name))
        cmd = (self.install / "staging" / "current_request.cmd").read_text()
        self.assertIn("updater", cmd)
        self.assertIn("runtime", cmd)
        with self.assertRaises(DeployError) as e:
            self.deploy.rollback("upgrade_nope")
        self.assertIn("404", str(e.exception))

    def test_an_incomplete_backup_is_listed_but_not_kept_or_restorable(self):
        # 2026-12-03: a refused run's 2.6 KB journal read "kept: true".
        d = self.install / "backups" / "upgrade_20261203_160000_2.12.0-to-2.13.0"
        d.mkdir()
        (d / "journal.json").write_text("{}")
        (d / "updater_log.txt").write_text("refused\n")
        row = self.deploy.backups()["backups"][0]
        self.assertEqual(row["id"], d.name)
        self.assertEqual((row["complete"], row["incomplete"], row["kept"]),
                         (False, True, False))
        with self.assertRaises(DeployError) as e:
            self.deploy.rollback(d.name)
        self.assertIn("404", str(e.exception))


class ClearJournalTests(UpgradeRouteTests):
    def stuck(self):
        j = journal_mod.Journal.create(
            self.install / "backups" / "upgrade_stuck", "u-stuck", "upgrade",
            {"version": "2.12.0"}, {"version": "2.13.0"}, ["swap", "health"])
        j.begin("swap")
        (j.dir / "code").mkdir()
        (j.dir / "code" / "old.py").write_text("old build")
        (j.dir / "sentinel_history.db").write_bytes(b"backup db")
        (j.dir / "sentinel_config.json").write_text('{"old": true}')
        (j.dir / "manifest.json").write_text('{"complete": true}')
        return j

    def test_clear_preserves_evidence_and_backup_without_claiming_recovery(self):
        j = self.stuck()
        before = json.loads((j.dir / "journal.json").read_text())
        payloads = {p: p.read_bytes() for p in j.dir.rglob("*") if p.is_file()
                    and p.name not in ("journal.json", "updater_log.txt")}
        log = (j.dir / "updater_log.txt").read_text()
        result = self.deploy.clear("u-stuck", "Operator inspected the stopped run")
        self.assertEqual(result["journal"]["state"], "cleared")
        self.assertEqual(result["journal"]["steps"], before["steps"])
        self.assertEqual(json.loads((j.dir / "journal.before-clear.json").read_text()), before)
        for path, contents in payloads.items():
            self.assertEqual(path.read_bytes(), contents)
        self.assertTrue((j.dir / "updater_log.txt").read_text().startswith(log))
        self.assertIn("No files restored", result["description"])
        self.assertEqual(self.sys.calls, [])
        with mock.patch.object(self.service.alerter, "notify") as notify:
            self.assertTrue(routes.announce_last_result(self.service, self.install / "backups"))
        notify.assert_not_called()
        # The administrative block is gone; the next action is a separate request.
        with self.app.app_context():
            flags, _, _ = routes.gate_flags(self.service)
        self.assertNotIn("upgrade_in_progress", [f["code"] for f in flags])
        self.assertEqual(self.deploy.status()["journal"]["state"], "cleared")

    def test_clear_refuses_running_queued_missing_and_unknown_tasks(self):
        j = self.stuck()
        before = (j.dir / "journal.json").read_bytes()
        for state in (0, 2, 4, None, 99):
            with self.subTest(state=state), mock.patch.object(self.sys, "task_state", return_value=state):
                with self.assertRaises(DeployError) as caught:
                    self.deploy.clear("u-stuck", "inspected")
                self.assertIn("409", str(caught.exception))
            self.assertEqual((j.dir / "journal.json").read_bytes(), before)
        with mock.patch.object(self.sys, "task_state", side_effect=OSError("unavailable")):
            with self.assertRaises(DeployError):
                self.deploy.clear("u-stuck", "inspected")
        self.assertEqual((j.dir / "journal.json").read_bytes(), before)
        self.assertFalse((j.dir / "journal.before-clear.json").exists())

    def test_clear_refuses_a_lock_held_by_another_process_even_if_task_is_ready(self):
        j = self.stuck()
        before = (j.dir / "journal.json").read_bytes()
        code = ("import sys; from sentinel.upgrade.activity import updater_lock; "
                "lock=updater_lock(sys.argv[1]); lock.__enter__(); "
                "print('locked', flush=True); sys.stdin.read(); lock.__exit__(None, None, None)")
        process = subprocess.Popen([sys.executable, "-c", code, str(self.install)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "locked")
            with self.assertRaises(DeployError) as caught:
                self.deploy.clear("u-stuck", "inspected")
            self.assertIn("An updater is running", str(caught.exception))
            self.assertEqual((j.dir / "journal.json").read_bytes(), before)
        finally:
            process.kill()
            process.communicate(timeout=10)
        # Process death releases the lock, without deleting its file.
        self.assertEqual(self.deploy.clear("u-stuck", "process ended")["journal"]["state"], "cleared")

    def test_clear_rereads_the_journal_after_checking_the_task(self):
        j = self.stuck()
        def finish_before_check_returns(_name):
            j.finish(journal_mod.SUCCEEDED)
            return 3
        with mock.patch.object(self.sys, "task_state", side_effect=finish_before_check_returns):
            with self.assertRaises(DeployError):
                self.deploy.clear("u-stuck", "inspected")
        self.assertEqual(journal_mod.Journal.load(j.dir).state, journal_mod.SUCCEEDED)
        self.assertFalse((j.dir / "journal.before-clear.json").exists())

    def test_clear_requires_the_current_running_id_and_reason(self):
        with self.assertRaises(DeployError):
            self.deploy.clear("missing", "inspected")
        j = self.stuck()
        for ident, reason in (("wrong", "inspected"), ("", "inspected"),
                              ("u-stuck", ""), ("u-stuck", "x" * 501)):
            with self.subTest(ident=ident, reason=reason), self.assertRaises(DeployError):
                self.deploy.clear(ident, reason)
        j.finish(journal_mod.REFUSED)
        with self.assertRaises(DeployError):
            self.deploy.clear("u-stuck", "inspected")

    def test_clear_rejects_a_non_object_body(self):
        self.stuck()
        for body in ([], ["u-stuck"], "u-stuck", 1):
            with self.subTest(body=body), self.assertRaises(DeployError) as caught:
                self.deploy.request("POST", "/api/admin/upgrade/clear", json_body=body)
            self.assertIn("400", str(caught.exception))

    def test_clear_requires_the_deploy_signature(self):
        self.stuck()
        for headers in ({}, {"Authorization": "Bearer t"}):
            response = self.client.post("/api/admin/upgrade/clear", headers=headers,
                                        json={"upgrade_id": "u-stuck", "reason": "inspected"})
            self.assertEqual(response.status_code, 401)

    def test_clear_cannot_overlap_task_launch(self):
        staged = self.prepare()
        entered, release = threading.Event(), threading.Event()
        attempted, checked = threading.Event(), threading.Event()
        responses, errors = {}, []
        def launch():
            self.stuck()
            entered.set()
            self.assertTrue(release.wait(5))
        def task_state(_name):
            checked.set()
            return 3
        def post(action, body):
            try:
                with self.app.test_client() as client:
                    data = json.dumps(body).encode()
                    path = "/api/admin/upgrade/" + action
                    if action == "clear":
                        attempted.set()
                    responses[action] = client.post(path, data=data, content_type="application/json",
                        headers={signing.HEADER: signing.make_header(DEPLOY, "POST", path, data)})
            except Exception as exc:
                errors.append(exc)
        with mock.patch.object(routes, "_start_updater", side_effect=launch), \
                mock.patch.object(self.sys, "task_state", side_effect=task_state):
            apply = threading.Thread(target=post, args=("apply", {"token": staged["token"]}))
            clear = threading.Thread(target=post, args=("clear", {
                "upgrade_id": "u-stuck", "reason": "inspected"}))
            apply.start()
            try:
                self.assertTrue(entered.wait(5))
                clear.start()
                self.assertTrue(attempted.wait(5))
                self.assertFalse(checked.wait(.1), "clear checked the task during launch")
            finally:
                release.set()
                apply.join(5)
                if clear.ident is not None:
                    clear.join(5)
        self.assertFalse(errors, errors)
        self.assertEqual(responses["apply"].status_code, 202)
        self.assertEqual(responses["clear"].status_code, 200)


class AnnounceTests(UpgradeRouteTests):
    def test_a_rollback_is_announced_once_as_critical(self):
        j = journal_mod.Journal.create(self.install / "backups" / "upgrade_z",
                                       "u1", "upgrade", {"version": "2.12.0"},
                                       {"version": "2.13.0"}, [])
        j.finish(journal_mod.ROLLED_BACK, "not healthy after 180 s")
        with mock.patch.object(self.service.alerter, "notify") as notify:
            routes.announce_last_result(self.service, self.install / "backups")
            routes.announce_last_result(self.service, self.install / "backups")
        notify.assert_called_once()
        title, message = notify.call_args[0][:2]
        self.assertEqual(title, "Upgrade Rolled Back")
        self.assertIn("2.13.0", message)
        self.assertEqual(notify.call_args.kwargs["severity"], "critical")

    def running_journal(self):
        return journal_mod.Journal.create(
            self.install / "backups" / "upgrade_z", "u1", "upgrade",
            {"version": "2.13.0"}, {"version": "2.13.1"}, [])

    def test_an_unfinished_journal_is_not_settled_and_is_announced_later(self):
        # #558: the restored build starts before the updater writes
        # rolled_back, so at start-up the journal still says running.
        backups = self.install / "backups"
        j = self.running_journal()
        with mock.patch.object(self.service.alerter, "notify") as notify:
            self.assertFalse(routes.announce_last_result(self.service, backups))
            notify.assert_not_called()
            j.finish(journal_mod.ROLLED_BACK, "simulated health failure")
            self.assertTrue(routes.announce_last_result(self.service, backups))
            self.assertTrue(routes.announce_last_result(self.service, backups))
        notify.assert_called_once()
        self.assertEqual(notify.call_args[0][0], "Upgrade Rolled Back")
        self.assertTrue(journal_mod.latest(backups).data["announced"])

    def test_nothing_to_say_is_settled_and_an_unreadable_journal_is_not(self):
        backups = self.install / "backups"
        self.assertTrue(routes.announce_last_result(self.service, backups))
        j = self.running_journal()
        (j.dir / journal_mod.JOURNAL_NAME).write_text("{ half a file")
        self.assertFalse(routes.announce_last_result(self.service, backups))

    def test_a_success_is_logged_once_and_raises_nothing(self):
        backups = self.install / "backups"
        j = self.running_journal()
        j.finish(journal_mod.SUCCEEDED)
        with mock.patch.object(self.service.alerter, "notify") as notify, \
                mock.patch.object(self.service, "log") as log:
            self.assertTrue(routes.announce_last_result(self.service, backups))
            self.assertTrue(routes.announce_last_result(self.service, backups))
        notify.assert_not_called()
        said = [c for c in log.call_args_list if "succeeded" in c[0][0]]
        self.assertEqual(len(said), 1)

    def test_the_service_looks_again_until_the_journal_is_final(self):
        # The whole path without a restart: start-up finds the journal
        # running, the updater finishes it, the alert is raised once.
        j = self.running_journal()
        service = self.service
        with mock.patch.object(routes, "APP_DIR", self.install), \
                mock.patch("sentinel.service.UPGRADE_RESULT_RETRY_SEC", 0.01), \
                mock.patch.object(service.alerter, "notify") as notify:
            service._upgrade_result_stop.clear()
            self.assertFalse(service._announce_upgrade_result())
            waiter = threading.Thread(target=service._await_upgrade_result)
            waiter.start()
            time.sleep(0.05)
            notify.assert_not_called()
            j.finish(journal_mod.ROLLED_BACK, "not healthy after 180 s")
            waiter.join(5)
            self.assertFalse(waiter.is_alive())
        notify.assert_called_once()
        self.assertEqual(notify.call_args.kwargs["severity"], "critical")

    def test_stopping_the_service_ends_the_wait(self):
        self.running_journal()
        service = self.service
        with mock.patch.object(routes, "APP_DIR", self.install), \
                mock.patch("sentinel.service.UPGRADE_RESULT_RETRY_SEC", 30):
            service._upgrade_result_stop.clear()
            waiter = threading.Thread(target=service._await_upgrade_result)
            waiter.start()
            service._upgrade_result_stop.set()
            waiter.join(5)
            self.assertFalse(waiter.is_alive())

    def test_a_journal_that_never_finishes_is_given_up_on_with_a_log_line(self):
        self.running_journal()
        service = self.service
        with mock.patch.object(routes, "APP_DIR", self.install), \
                mock.patch("sentinel.service.UPGRADE_RESULT_RETRY_SEC", 0.01), \
                mock.patch("sentinel.service.UPGRADE_RESULT_WAIT_SEC", 0), \
                mock.patch.object(service, "log") as log:
            service._upgrade_result_stop.clear()
            service._await_upgrade_result()
        self.assertIn("not final", log.call_args[0][0])


class WindowFromDbTests(UpgradeRouteTests):
    def test_a_live_class_closes_the_window(self):
        from datetime import datetime, timezone
        db = self.service.db
        sid = db.schedule.insert_series("Evening", "12345@example.org",
                                        "18:00", "19:00", "3", "2026-12-03",
                                        "2026-12-03", '["Room A"]')
        db.schedule.add_occurrence(sid, "2026-12-03",
                                   starts_at_utc="2026-12-03T23:00:00+00:00",
                                   ends_at_utc="2026-12-04T00:00:00+00:00")
        occ = db.schedule.get_occurrences("2026-12-03", "2026-12-03")[0]
        at = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)  # 18:30 ET
        with mock.patch.object(routes, "now_utc", return_value=at):
            # Pending at 18:30: classes run until 19:00 today.
            self.assertFalse(routes.window_status(self.service)["open"])
            db.schedule.update_occurrence_status(occ["occurrence_id"],
                                                 "active")
            result = routes.window_status(self.service)
        self.assertFalse(result["open"])
        self.assertIn("Evening is on air", result["reason"])

