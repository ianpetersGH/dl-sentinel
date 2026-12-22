"""Config-only changes (#583 C2), driven by the laptop's real DeployClient
through the Flask test client: prepare's dry run, apply's backup, write,
check and reload, and every way apply refuses or puts the file back."""

import json
import shutil
import subprocess
import time
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
from unittest import mock

from fixtures import IP_A, ROOM_A, SCHOOL_A
from test_upgrade_routes import DEPLOY, UpgradeRouteTests

from sentinel import config_reload
from sentinel.config import ConfigError, SentinelConfig, WebConfig
from sentinel.mcp_adapter import MCPServer
from sentinel.upgrade import journal as journal_mod
from sentinel.upgrade.client import DeployError
from sentinel.web import config_change as routes

# A config the real loader accepts (reload uses it) and the stub
# --check-config passes. Its deploy token keeps signed requests working
# after the reload swaps the web block in.
LIVE = {"devices": [{"name": ROOM_A, "school": SCHOOL_A, "ip": IP_A}],
        "far_end": {"alert_after_min": 5},
        "web": {"secret_key": "k" * 20, "api_token": "t" * 32,
                "deploy_token": DEPLOY,
                "users": [{"username": "ian", "password_hash": "h",
                           "role": "admin"}]}}
SET_ALERT = [{"op": "set", "path": "far_end.alert_after_min", "value": 7}]


class ConfigChangeTests(UpgradeRouteTests):
    def setUp(self):
        super().setUp()
        # The install's --check-config runs with this interpreter: on
        # Windows the fake python.exe would be tried and cannot run.
        shutil.rmtree(self.install / "python_embed")
        self.live = self.install / "sentinel_config.json"
        self.live.write_text(json.dumps(LIVE, indent=2))
        self.service.config.raw_path = self.live
        # The synthetic running signer matches this install before testing
        # later restart-only key changes.
        self.service.config.web.secret_key = LIVE["web"]["secret_key"]
        self.app.secret_key = LIVE["web"]["secret_key"]
        self.service.reload_config(self.live)

    def config(self):
        return json.loads(self.live.read_text())

    def backups(self):
        return sorted(p.name for p in (self.install / "backups").glob(
            "config_*.json"))


class PrepareTests(ConfigChangeTests):
    def test_removing_web_auth_gets_no_token_and_changes_nothing(self):
        before_file = self.live.read_bytes()
        before_running = asdict(self.service.config)
        cases = [[{"op": "remove", "path": "web"}]]
        cases += [[{"op": "set", "path": "web", "value": value}]
                  for value in (None, {})]
        cases += [[{"op": "set", "path": f"web.{key}", "value": value}]
                  for key, value in (("secret_key", ""),
                                     ("api_token", ""), ("users", []))]
        for operations in cases:
            with self.subTest(operations=operations):
                result = self.deploy.prepare_config_change(operations)
                self.assertFalse(result["check_config"]["ok"])
                self.assertIsNone(result["token"])
                self.assertEqual([f["code"] for f in result["flags"]],
                                 ["config_error"])
                self.assertIn("Refusing to change config: missing web.",
                              result["check_config"]["errors"][0])
                self.assertEqual(self.live.read_bytes(), before_file)
                self.assertEqual(asdict(self.service.config), before_running)
                self.assertEqual(self.backups(), [])

    def test_prepare_returns_the_masked_diff_and_writes_nothing(self):
        before = self.live.read_bytes()
        result = self.deploy.prepare_config_change(
            SET_ALERT + [{"op": "set", "path": "zoom",
                          "value": {"client_secret": "abcdef"}}],
            "alert later")
        diff = {c["path"]: c for c in result["config_diff"]}
        self.assertEqual(diff["far_end.alert_after_min"]["before"], 5)
        self.assertEqual(diff["far_end.alert_after_min"]["after"], 7)
        self.assertEqual(diff["zoom"]["after"], {"client_secret": "****ef"})
        self.assertTrue(result["check_config"]["ok"])
        self.assertEqual(result["flags"], [])
        self.assertEqual(result["needs_restart"], [])
        self.assertEqual(result["description"], "alert later")
        self.assertTrue(result["token"])
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual(self.backups(), [])
        # The checked copies held secrets; they are gone.
        self.assertEqual(list((self.install / "staging" /
                               "config_change").iterdir()), [])

    def test_laptop_placeholders_come_from_the_laptop_config(self):
        self.laptop.write_text(json.dumps({"zoom": {"client_id": "cid42"}}))
        result = self.deploy.prepare_config_change([
            {"op": "set", "path": "zoom.client_id",
             "value": "${laptop:zoom.client_id}"}])
        self.assertEqual(result["config_diff"][0]["after"], "cid42")
        self.laptop.write_text("{}")
        result = self.deploy.prepare_config_change([
            {"op": "set", "path": "zoom.client_id",
             "value": "${laptop:zoom.client_id}"}])
        self.assertEqual([f["code"] for f in result["flags"]],
                         ["unresolved_placeholder"])
        self.assertIsNone(result["token"])

    def test_a_failing_check_or_no_change_gets_no_token(self):
        bad = self.deploy.prepare_config_change(
            [{"op": "set", "path": "bad", "value": True}])
        self.assertFalse(bad["check_config"]["ok"])
        self.assertEqual([f["code"] for f in bad["flags"]], ["config_error"])
        self.assertIsNone(bad["token"])
        same = self.deploy.prepare_config_change(
            [{"op": "set", "path": "far_end.alert_after_min", "value": 5}])
        self.assertEqual([f["code"] for f in same["flags"]], ["no_change"])
        self.assertIsNone(same["token"])

    def test_only_new_warnings_are_reported(self):
        result = self.deploy.prepare_config_change(
            [{"op": "set", "path": "warn", "value": "brand new"}])
        self.assertEqual(result["check_config"]["new_warnings"],
                         ["brand new"])

    def test_malformed_operations_are_refused(self):
        cases = [[], [{"op": "explode", "path": "x"}],
                 [{"op": "set", "value": 1}],
                 [{"op": "set", "path": "", "value": 1}],
                 [{"op": "set", "path": "web.secret_key.x", "value": 1}],
                 "set it"]
        for ops in cases:
            with self.subTest(ops=ops), self.assertRaises(DeployError) as e:
                self.deploy.prepare_config_change(ops)
            self.assertIn("400", str(e.exception))

    def test_needs_restart_names_settings_a_reload_cannot_apply(self):
        result = self.deploy.prepare_config_change(
            [{"op": "set", "path": "web.secret_key", "value": "n" * 20}]
            + SET_ALERT)
        self.assertEqual(result["needs_restart"], ["web.secret_key"])
        self.assertIn("next restart", result["restart_note"])
        self.assertTrue(result["token"])

    def test_an_upgrade_in_progress_is_a_flag_but_keeps_the_token(self):
        journal_mod.Journal.create(self.install / "backups" / "upgrade_x",
                                   "u0", "upgrade", {}, {}, ["preflight"])
        result = self.deploy.prepare_config_change(SET_ALERT)
        self.assertEqual([f["code"] for f in result["flags"]],
                         ["upgrade_in_progress"])
        self.assertTrue(result["token"])

    def test_unsigned_requests_are_refused(self):
        r = self.client.post("/api/admin/config/prepare",
                             json={"operations": SET_ALERT},
                             headers={"Authorization": "Bearer t"})
        self.assertEqual(r.status_code, 401)


class ApplyTests(ConfigChangeTests):
    def prepare(self, ops=None):
        return self.deploy.prepare_config_change(ops or SET_ALERT, "test")

    def test_apply_backs_up_writes_and_reloads(self):
        before = self.live.read_bytes()
        token = self.prepare()["token"]
        result = self.deploy.apply_config_change(token)
        self.assertEqual(self.config()["far_end"]["alert_after_min"], 7)
        self.assertEqual(self.service.config.far_end.alert_after_min, 7)
        self.assertIn("far_end", result["reload"]["settings_changed"])
        self.assertEqual(result["applied"][0]["path"],
                         "far_end.alert_after_min")
        self.assertEqual(result["needs_restart"], [])
        self.assertNotIn("restart_note", result)
        self.assertEqual(self.backups(), [result["backup"]])
        self.assertEqual((self.install / "backups" /
                          result["backup"]).read_bytes(), before)
        # One use only.
        with self.assertRaises(DeployError) as e:
            self.deploy.apply_config_change(token)
        self.assertIn("409", str(e.exception))

    def test_a_restart_only_setting_is_written_and_said(self):
        token = self.prepare([{"op": "set", "path": "web.secret_key",
                               "value": "n" * 20}])["token"]
        result = self.deploy.apply_config_change(token)
        self.assertEqual(result["needs_restart"], ["web.secret_key"])
        self.assertIn("next restart", result["restart_note"])
        self.assertEqual(self.config()["web"]["secret_key"], "n" * 20)

    def test_timezone_change_reports_restart_and_preserves_live_zone(self):
        previous = self.service.config.timezone
        token = self.prepare([{"op": "set", "path": "timezone",
                               "value": "America/Chicago"}])["token"]
        result = self.deploy.apply_config_change(token)
        self.assertEqual(result["needs_restart"], ["timezone"])
        self.assertEqual(result["reload"]["needs_restart"], ["timezone"])
        self.assertEqual(self.config()["timezone"], "America/Chicago")
        self.assertEqual(self.service.config.timezone, previous)
        self.assertEqual(str(self.service.scheduler_thread.tz), previous)

    def test_validation_and_failed_restore_keep_writer_lock_owned(self):
        token = self.prepare()["token"]
        before = self.live.read_bytes()
        original = routes.write_atomic
        checks = []

        def write(path, data):
            checks.append(self.service._config_write_lock._is_owned())
            return original(path, data)

        def check(path):
            self.assertTrue(self.service._config_write_lock._is_owned())
            return False, ["synthetic validation failure"], []

        with mock.patch.object(routes, 'write_atomic', side_effect=write), mock.patch.object(
                routes, 'check_file', side_effect=check):
            with self.assertRaises(DeployError):
                self.deploy.apply_config_change(token)
        self.assertEqual(checks, [True, True])
        self.assertEqual(self.live.read_bytes(), before)

    def test_an_expired_or_unknown_token_is_refused(self):
        token = self.prepare()["token"]
        table, _lock = self.app.extensions["config_change_tokens"]
        table[token]["expires"] = time.time() - 1
        for t in (token, "nonsense"):
            with self.subTest(t=t), self.assertRaises(DeployError) as e:
                self.deploy.apply_config_change(t)
            self.assertIn("expired", str(e.exception))
        self.assertEqual(self.config()["far_end"]["alert_after_min"], 5)

    def test_a_config_changed_since_prepare_is_refused(self):
        token = self.prepare()["token"]
        cfg = self.config()
        cfg["devices"][0]["monitor"] = False
        self.live.write_text(json.dumps(cfg))
        with self.assertRaises(DeployError) as e:
            self.deploy.apply_config_change(token)
        self.assertIn("changed since prepare", str(e.exception))
        self.assertEqual(self.config(), cfg)
        self.assertEqual(self.backups(), [])

    def test_an_upgrade_in_progress_refuses(self):
        token = self.prepare()["token"]
        journal_mod.Journal.create(self.install / "backups" / "upgrade_x",
                                   "u0", "upgrade", {}, {}, ["preflight"])
        with self.assertRaises(DeployError) as e:
            self.deploy.apply_config_change(token)
        self.assertIn("still running", str(e.exception))
        self.assertEqual(self.config()["far_end"]["alert_after_min"], 5)

    def test_a_failing_check_at_apply_restores_the_file(self):
        before = self.live.read_bytes()
        token = self.prepare()["token"]
        with mock.patch.object(routes.stage_mod, "check_config",
                               return_value=(False, ["boom"], [])), \
                mock.patch.object(self.service, "reload_config") as reload:
            with self.assertRaises(DeployError) as e:
                self.deploy.apply_config_change(token)
        self.assertIn("500", str(e.exception))
        self.assertIn("restored", str(e.exception))
        self.assertIn("never loaded", str(e.exception))
        reload.assert_not_called()
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.service.config.far_end.alert_after_min, 5)

    def test_a_check_that_cannot_run_is_a_failed_check(self):
        before = self.live.read_bytes()
        token = self.prepare()["token"]
        with mock.patch.object(routes.stage_mod, "check_config",
                               side_effect=subprocess.TimeoutExpired("py", 1)):
            with self.assertRaises(DeployError) as e:
                self.deploy.apply_config_change(token)
            prepared = self.prepare()
        self.assertIn("could not run --check-config", str(e.exception))
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual([f["code"] for f in prepared["flags"]],
                         ["config_error"])
        self.assertIsNone(prepared["token"])

    def test_a_failing_reload_restores_and_reloads_the_old_file(self):
        before = self.live.read_bytes()
        token = self.prepare()["token"]
        real = self.service.reload_config
        calls = []

        def reload(path=None):
            calls.append(json.loads(Path(path).read_text()))
            if len(calls) == 1:
                raise ConfigError("no good")
            return real(path)
        with mock.patch.object(self.service, "reload_config",
                               side_effect=reload):
            with self.assertRaises(DeployError) as e:
                self.deploy.apply_config_change(token)
        self.assertIn("reload failed (no good)", str(e.exception))
        self.assertIn("restored file was reloaded", str(e.exception))
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual([c["far_end"]["alert_after_min"] for c in calls],
                         [7, 5])

    def test_a_second_failing_reload_says_to_restart(self):
        token = self.prepare()["token"]
        with mock.patch.object(self.service, "reload_config",
                               side_effect=ConfigError("no good")):
            with self.assertRaises(DeployError) as e:
                self.deploy.apply_config_change(token)
        self.assertIn("Restart the service", str(e.exception))

    def test_backups_keep_the_last_twenty_and_nothing_else(self):
        folder = self.install / "backups"
        other = folder / "sentinel_history-2026-12-01.db"
        other.write_text("db")
        with self.app.test_request_context():
            for i in range(23):
                routes.save_backup(b"{}", now=datetime(2026, 12, 1, 8, 0, i))
            # Same second twice: a suffix, not an overwrite.
            again = routes.save_backup(b"{}",
                                       now=datetime(2026, 12, 1, 8, 0, 22))
        names = self.backups()
        self.assertEqual(len(names), 20)
        self.assertNotIn("config_20261201_080000.json", names)
        self.assertIn(again.name, names)
        self.assertEqual(again.name, "config_20261201_080022_2.json")
        self.assertTrue(other.exists())


class RestartOnlyTests(ConfigChangeTests):
    def test_restart_only_changes(self):
        self.assertEqual(config_reload.restart_only_changes(
            LIVE, {**LIVE, "far_end": {}}), [])
        self.assertEqual(config_reload.restart_only_changes(
            LIVE, {**LIVE, "web": {}}), ["web.secret_key"])
        self.assertEqual(config_reload.restart_only_changes(
            {"web": "odd"}, {"web": {"secret_key": "x"}}), ["web.secret_key"])

    def test_every_setting_is_a_decision(self):
        # A new config field must be applied by reload_config or listed in
        # RESTART_ONLY; this list is what both cover today.
        reloaded = {"poll_interval_sec", "school_hours", "timezone",
                    "scheduling_enabled", "dial_direction", "pexip",
                    "schedule_day_start", "schedule_day_end",
                    "display_names", "tutoring", "zoom", "far_end",
                    "closings", "web", "upgrade", "devices", "raw_path",
                    "warnings", "fallback", "http_feedback", "fleet_policy",
                    "connection_types", "zoom_status"}
        self.assertEqual({f.name for f in fields(SentinelConfig)}, reloaded)
        web = {"secret_key", "api_token", "users", "deploy_token",
               "deploy_from", "session_max_age_sec", "session_idle_sec",
               "api_tokens", "diagnostic_targets"}
        self.assertEqual({f.name for f in fields(WebConfig)}, web)
        self.assertEqual(config_reload.RESTART_ONLY, ("web.secret_key", "timezone"))


class AdapterTests(ConfigChangeTests):
    def test_the_mcp_tools_drive_prepare_and_apply(self):
        server = MCPServer(api=None, deploy=self.deploy)
        names = {t["name"] for t in server.tools()}
        self.assertIn("prepare_config_change", names)
        self.assertIn("apply_config_change", names)
        prepared = server.call_tool("prepare_config_change",
                                    {"operations": SET_ALERT,
                                     "description": "later alert"})
        result = server.call_tool("apply_config_change",
                                  {"token": prepared["token"]})
        self.assertEqual(result["description"], "later alert")
        self.assertEqual(self.config()["far_end"]["alert_after_min"], 7)

    def test_errors_and_missing_arguments_read_as_tool_errors(self):
        from sentinel.mcp_adapter import APIError
        server = MCPServer(api=None, deploy=self.deploy)
        with self.assertRaises(APIError):
            server.call_tool("prepare_config_change", {})
        with self.assertRaises(APIError) as e:
            server.call_tool("apply_config_change", {"token": "nope"})
        self.assertIn("apply_config_change", str(e.exception))
        with self.assertRaises(APIError) as e:
            MCPServer(api=None).call_tool("apply_config_change",
                                          {"token": "t"})
        self.assertIn("not set up", str(e.exception))
