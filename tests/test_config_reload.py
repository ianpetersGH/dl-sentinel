"""Live config reload (#118): validate-then-swap and preserved runtime state."""

import json
import tempfile
import threading
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

from sentinel.config import ConfigError, SentinelConfig, load_config
from sentinel.constants import (SERVICE_EVENT_DEVICE, STATUS_DOWN, STATUS_OK,
                                STATUS_PAUSED)
from sentinel.db import DB
from sentinel.service import SentinelService
from sentinel.status import PollResult
from sentinel.web import create_app
from helpers import authenticated_client, make_test_web_config


BASE_CONFIG = {
    "web": asdict(make_test_web_config(api_token="a" * 32)),
    "poll_interval_sec": 60,
    "school_hours": "07:30-15:30",
    "devices": [
        {"name": "Northview DL Room", "school": "Northview",
         "ip": "198.51.100.104", "username": "admin", "password": "old-pw",
         "sip_uri": "18101@example.org"},
        {"name": "WDV Room 1", "school": "Woodview",
         "ip": "198.51.100.105", "username": "admin", "password": "pw",
         "sip_uri": "18102@example.org"},
    ],
}


class ReloadTestCase(unittest.TestCase):
    """A service whose config really came from a file on disk, so a reload
    has something to re-read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sentinel_config.json"
        self.write(BASE_CONFIG)
        self.service = SentinelService(config=load_config(self.path),
                                       db=DB(Path(":memory:")))

    def tearDown(self):
        self.service.db.close()
        self.tmp.cleanup()

    def write(self, raw):
        self.path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    def edit(self, mutate):
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        mutate(raw)
        self.write(raw)
        return raw

    def row(self, name):
        return next(d for d in self.service.snapshot()["devices"]
                    if d["name"] == name)


class ReloadServiceTests(ReloadTestCase):
    def test_corrected_password_reaches_the_running_poller(self):
        # The motivating failure: credentials fixed on disk, invisible to a
        # process that only ever read the file once.
        self.edit(lambda raw: raw["devices"][0].update({"password": "new-pw"}))
        summary = self.service.reload_config()

        dev = next(d for d in self.service.config.devices
                   if d.name == "Northview DL Room")
        self.assertEqual(dev.password, "new-pw")
        self.assertEqual(summary["changed"],
                         [{"name": "Northview DL Room", "fields": ["password"]}])
        # The value itself never leaves the process.
        self.assertNotIn("new-pw", json.dumps(summary))

    def test_added_and_removed_devices(self):
        def mutate(raw):
            raw["devices"] = raw["devices"][:1] + [
                {"name": "Creekside Valley DL Room 1", "school": "Creekside Valley",
                 "ip": "198.51.100.106"}]
        self.edit(mutate)
        summary = self.service.reload_config()

        self.assertEqual(summary["added"], ["Creekside Valley DL Room 1"])
        self.assertEqual(summary["removed"], ["WDV Room 1"])
        self.assertEqual(summary["devices"], 2)
        names = [d["name"] for d in self.service.snapshot()["devices"]]
        self.assertEqual(sorted(names),
                         ["Creekside Valley DL Room 1", "Northview DL Room"])
        # The departed room leaves nothing orphaned behind it.
        self.assertNotIn("WDV Room 1", self.service.engine.states)
        self.assertIn("Creekside Valley DL Room 1", self.service.engine.states)

    def _open_down_alert(self, name):
        return self.service.db.alerts.insert_alert(
            "2026-09-28T08:00:00", "critical", "Device DOWN",
            f"{name} went down", device_name=name)

    def test_removing_a_room_resolves_its_open_alerts(self):
        # A room retired while DOWN is never polled again, so nothing would
        # ever auto-resolve its alert (#423).
        self._open_down_alert("WDV Room 1")
        self.edit(lambda raw: raw.update(devices=raw["devices"][:1]))
        self.service.reload_config()

        self.assertEqual(self.service.db.alerts.active_alerts_for_device("WDV Room 1"),
                         [])
        resolved = self.service.db.alerts.recent_resolved_alerts()
        self.assertEqual([r["device_name"] for r in resolved], ["WDV Room 1"])
        self.assertEqual(resolved[0]["resolved_how"], "recovered")

    def test_a_surviving_rooms_open_alert_is_untouched(self):
        alert_id = self._open_down_alert("Northview DL Room")
        self.edit(lambda raw: raw.update(devices=raw["devices"][:1]))
        self.service.reload_config()

        self.assertEqual(
            [a["id"] for a in
             self.service.db.alerts.active_alerts_for_device("Northview DL Room")],
            [alert_id])

    def test_runtime_state_survives_for_surviving_devices(self):
        dev = self.service.config.devices[0]
        self.service.process_result(
            PollResult(device=dev, reachable=True, latency_ms=12,
                       parsed={"calls": [], "diagnostics": []}))
        state = self.service.engine.states[dev.name]
        before_status, before_change = state.status, state.last_change
        self.assertEqual(before_status, STATUS_OK)

        self.edit(lambda raw: raw["devices"][0].update({"password": "new-pw"}))
        self.service.reload_config()

        after = self.service.engine.states[dev.name]
        # Same DeviceState object, untouched: nothing transitioned merely
        # because a reload happened, so flap detection sees nothing.
        self.assertIs(after, state)
        self.assertEqual(after.status, before_status)
        self.assertEqual(after.last_change, before_change)
        self.assertEqual(self.row(dev.name)["status"], STATUS_OK)

    def test_invalid_config_changes_nothing(self):
        self.service.process_result(
            PollResult(device=self.service.config.devices[0], reachable=False))
        self.path.write_text("{ this is not json", encoding="utf-8")

        with self.assertRaises(ConfigError):
            self.service.reload_config()

        self.assertEqual(len(self.service.config.devices), 2)
        self.assertEqual(self.service.config.devices[0].password, "old-pw")
        self.assertEqual(self.row("Northview DL Room")["status"], STATUS_DOWN)

    def test_rejected_config_leaves_a_working_fleet(self):
        # Validation failure, not a parse failure: poll_interval_sec is out
        # of range. Same contract — the running config is untouched.
        self.edit(lambda raw: raw.update({"poll_interval_sec": 1}))
        with self.assertRaises(ConfigError):
            self.service.reload_config()
        self.assertEqual(self.service.config.poll_interval_sec, 60)

    def test_a_dial_direction_override_survives_a_reload(self):
        # #338: the override is the operator's most recent word, and a
        # reload of the file must not quietly undo it — but the file's own
        # value is still tracked, so clearing the override lands on the
        # newly loaded one.
        self.service.set_dial_direction("codec")
        # "pexip" only stands with a pexip block; without one it reads as codec.
        self.edit(lambda raw: raw.update({
            "dial_direction": "pexip",
            "pexip": {"address": "https://pexip.example.org"}}))
        self.service.reload_config()
        self.assertEqual(self.service.config.dial_direction, "codec")
        self.assertEqual(self.service.dial_direction_state()["config"], "pexip")

        self.service.set_dial_direction(None)
        self.assertEqual(self.service.config.dial_direction, "pexip")

        self.edit(lambda raw: raw.update({"dial_direction": "codec"}))
        summary = self.service.reload_config()
        self.assertIn("dial_direction", summary["settings_changed"])
        self.assertEqual(self.service.config.dial_direction, "codec")

    def test_pause_from_the_file_applies_immediately(self):
        dev = self.service.config.devices[0]
        self.service.process_result(
            PollResult(device=dev, reachable=True, latency_ms=5,
                       parsed={"calls": [], "diagnostics": []}))
        self.edit(lambda raw: raw["devices"][0].update({"monitor": False}))
        self.service.reload_config()

        self.assertFalse(dev.name in [d.name for d in self.service.config.devices
                                      if d.monitor])
        self.assertEqual(self.row(dev.name)["status"], STATUS_PAUSED)

    def test_unpersisted_pause_survives_a_reload(self):
        # A toggle whose config write failed is still the operator's most
        # recent word; the file's stale monitor=true must not undo it.
        self.service.config.raw_path = self.path.parent / "nope" / "x.json"
        result = self.service.set_device_monitor("WDV Room 1", False)
        self.assertFalse(result["persisted"])
        self.service.config.raw_path = self.path

        self.service.reload_config()
        dev = next(d for d in self.service.config.devices if d.name == "WDV Room 1")
        self.assertFalse(dev.monitor)

    def test_persisted_pause_is_not_treated_as_unpersisted(self):
        self.service.set_device_monitor("WDV Room 1", False)
        self.assertNotIn("WDV Room 1", self.service._monitor_unpersisted)
        # Someone resumes the room by editing the file directly.
        self.edit(lambda raw: raw["devices"][1].update({"monitor": True}))
        self.service.reload_config()
        dev = next(d for d in self.service.config.devices if d.name == "WDV Room 1")
        self.assertTrue(dev.monitor)

    def test_settings_changes_are_reported_and_applied(self):
        self.edit(lambda raw: raw.update({
            "poll_interval_sec": 90,
            "school_hours": "07:00-16:00",
        }))
        summary = self.service.reload_config()

        self.assertEqual(summary["settings_changed"],
                         ["poll_interval_sec", "school_hours"])
        self.assertEqual(self.service.config.poll_interval_sec, 90)

    def test_no_changes_is_an_empty_summary(self):
        summary = self.service.reload_config()
        self.assertEqual(summary["added"], [])
        self.assertEqual(summary["removed"], [])
        self.assertEqual(summary["changed"], [])
        self.assertEqual(summary["settings_changed"], [])

    def test_reload_is_recorded_as_an_event(self):
        self.edit(lambda raw: raw["devices"][0].update({"password": "new-pw"}))
        self.service.reload_config()
        events = self.service.db.fleet.device_events(SERVICE_EVENT_DEVICE, limit=20)
        # (ts, kind, from_status, to_status, detail)
        row = next(e for e in events if e[1] == "config_reload")
        self.assertIn("changed=1", row[4])

    def test_display_names_reload(self):
        self.edit(lambda raw: raw.update({"display_names": {"Northview": "JEFF"}}))
        summary = self.service.reload_config()
        self.assertIn("display_names", summary["settings_changed"])
        self.assertEqual(self.service.config.display_names, {"Northview": "JEFF"})

    def test_config_file_status_reports_drift(self):
        status = self.service.config_file_status()
        self.assertEqual(status["path"], str(self.path))
        self.assertFalse(status["stale"])

        # An edit after the load is drift, and /healthz says so without
        # anyone having to reload to find out.
        self.service.config_loaded_at = self.service.config_loaded_at.replace(year=2000)
        self.assertTrue(self.service.config_file_status()["stale"])

        self.service.reload_config()
        self.assertFalse(self.service.config_file_status()["stale"])
        self.assertFalse(self.service.health()[0]["config"]["stale"])


class RegistrationCacheReloadTests(ReloadTestCase):
    """The cached live-registration set must not outlive the node it came
    from (#30).

    It is used to *refute* — a room whose alias holds no live registration is
    blocked — so carrying it across a reload that repointed or removed Pexip
    blocks rooms on evidence from a Management Node this process is no longer
    talking to. `None` is the value that means "never established", and it is
    what readiness reads as "do not check".
    """

    PEXIP = {"address": "https://198.51.100.107", "username": "svc",
             "password": "pw", "system_location": "Local"}

    def _configured(self):
        self.edit(lambda raw: raw.update({"pexip": dict(self.PEXIP)}))
        self.service.reload_config()
        # Stand in for a poller cycle that reached the node once.
        self.service._registered_aliases = {"18101@example.org"}
        self.service._registered_aliases_at = 1234.0

    def test_removing_the_pexip_block_drops_the_cached_registrations(self):
        self._configured()
        self.edit(lambda raw: raw.pop("pexip"))
        self.service.reload_config()
        # Nothing can refresh this now — the client is gone — so a surviving
        # set would block rooms on it for the life of the process.
        self.assertIsNone(self.service.registered_aliases)

    def test_repointing_pexip_drops_them_too(self):
        self._configured()
        self.edit(lambda raw: raw["pexip"].update(
            {"address": "https://198.51.100.108"}))
        self.service.reload_config()
        self.assertIsNone(self.service.registered_aliases)
        # And the rate limit does not hold the new node off for five minutes.
        self.assertIsNone(self.service._registered_aliases_at)

    def test_an_unrelated_reload_keeps_them(self):
        """Clearing on every reload would throw the answer away whenever a
        password was corrected, and readiness would stop refuting until the
        next cycle for no reason."""
        self._configured()
        self.edit(lambda raw: raw["devices"][0].update({"password": "new-pw"}))
        self.service.reload_config()
        self.assertEqual(self.service.registered_aliases,
                         {"18101@example.org"})


class InFlightPollReloadTests(ReloadTestCase):
    """A poll the cycle started before a reload finishes after it (#394).

    The poller copies config.devices once per cycle, so a room the reload
    removes can still be queued or mid-connect on a SentinelWorker. Its
    result must not bring the room back.
    """

    def setUp(self):
        super().setUp()
        # The DOWN alert is part of the failure; do not depend on the clock.
        patcher = mock.patch.object(SentinelConfig, "in_school_hours",
                                    return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _poll_across_reload(self, name, mutate):
        """Run one worker poll of `name` that times out only after the
        reload has happened, as a dead codec's TCP connect would."""
        svc = self.service
        device = next(d for d in svc.config.devices if d.name == name)
        polling, reloaded = threading.Event(), threading.Event()

        def slow_poll(dev, prev):
            polling.set()
            reloaded.wait(5)
            return PollResult(device=dev, reachable=False,
                              error="TimeoutError: timed out")

        with mock.patch.object(svc.poller, "poll_one", side_effect=slow_poll):
            worker = threading.Thread(target=svc.poller._run_one_task,
                                      args=(device,), name="SentinelWorker_0")
            worker.start()
            self.assertTrue(polling.wait(5))
            # Waitress handler: the operator edits the file and reloads.
            self.edit(mutate)
            summary = svc.reload_config()
            reloaded.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        return summary

    def test_a_removed_rooms_late_result_does_not_resurrect_it(self):
        summary = self._poll_across_reload(
            "WDV Room 1", lambda raw: raw.update(devices=raw["devices"][:1]))
        self.assertEqual(summary["removed"], ["WDV Room 1"])

        svc = self.service
        names = [d["name"] for d in svc.snapshot()["devices"]]
        self.assertNotIn("WDV Room 1", names, "ghost dashboard row")
        self.assertNotIn("WDV Room 1", svc.engine.states)
        self.assertEqual(svc.db.alerts.active_alerts_for_device("WDV Room 1"), [],
                         "Device DOWN raised for a room that no longer exists")

    def test_a_reconfigured_rooms_late_result_is_discarded(self):
        """Old credentials must not raise a new failure after correction."""
        self._poll_across_reload(
            "WDV Room 1",
            lambda raw: raw["devices"][1].update({"password": "new-pw"}))

        svc = self.service
        self.assertEqual(self.row("WDV Room 1")["status"], STATUS_PAUSED)
        self.assertEqual(svc.engine.states["WDV Room 1"].status, STATUS_PAUSED)
        self.assertEqual(svc.db.alerts.active_alerts_for_device("WDV Room 1"), [])


class ReloadEndpointTests(ReloadTestCase):
    def setUp(self):
        super().setUp()
        self.client = authenticated_client(create_app(self.service), "s3cret")

    def test_requires_token(self):
        resp = self.client.post("/api/reload")
        self.assertEqual(resp.status_code, 403)

    def test_reload_returns_a_summary(self):
        self.edit(lambda raw: raw["devices"].append(
            {"name": "Hillcrest DL Room 1", "school": "Hillcrest", "ip": "198.51.100.109"}))
        resp = self.client.post("/api/reload",
                                headers={"X-CSRF-Token": "s3cret"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["added"], ["Hillcrest DL Room 1"])
        self.assertEqual(body["devices"], 3)
        self.assertEqual(len(self.client.get("/api/status").get_json()["devices"]), 3)

    def test_bad_config_is_a_400_and_the_service_keeps_running(self):
        self.path.write_text("{ nope", encoding="utf-8")
        resp = self.client.post("/api/reload",
                                headers={"X-CSRF-Token": "s3cret"})
        self.assertEqual(resp.status_code, 400)
        # The one error shape (#484): no "ok" beside the description.
        self.assertEqual(set(resp.get_json()), {"description"})
        self.assertIn("JSON", resp.get_json()["description"])
        self.assertEqual(len(self.client.get("/api/status").get_json()["devices"]), 2)

    def test_config_warnings_come_back_to_the_caller(self):
        self.edit(lambda raw: raw.update({"nonsense_key": 1}))
        resp = self.client.post("/api/reload",
                                headers={"X-CSRF-Token": "s3cret"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any("nonsense_key" in w
                            for w in resp.get_json()["warnings"]))

    def test_missing_web_auth_is_refused_before_any_running_state_changes(self):
        before = asdict(self.service.config)
        loaded_at = self.service.config_loaded_at
        original = json.loads(self.path.read_text())
        cases = [None, {}, "absent"]
        cases += [{**original["web"], key: value} for key, value in (
            ("secret_key", ""), ("api_token", ""), ("users", []))]
        for web in cases:
            with self.subTest(web=web):
                raw = {**original, "poll_interval_sec": 90, "web": web}
                if web == "absent":
                    del raw["web"]
                self.write(raw)
                resp = self.client.post("/api/reload",
                                        headers={"X-CSRF-Token": "s3cret"})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("Refusing to reload: missing web.",
                              resp.get_json()["description"])
                self.assertEqual(asdict(self.service.config), before)
                self.assertEqual(self.service.config_loaded_at, loaded_at)
                self.assertEqual(self.client.get("/api/status").status_code, 200)
                anonymous = create_app(self.service).test_client()
                response = anonymous.get("/api/status", headers={
                    "Authorization": "Bearer " + original["web"]["api_token"]})
                self.assertEqual(response.status_code, 200)

    def test_short_token_reload_refuses_without_changing_running_state(self):
        before_health = self.client.get("/healthz")
        before = asdict(self.service.config)
        loaded_at = self.service.config_loaded_at
        token = "short-test-token"
        self.edit(lambda raw: raw["web"].update(api_token=token))
        with mock.patch.object(self.service, "log") as log:
            resp = self.client.post("/api/reload",
                                    headers={"X-CSRF-Token": "s3cret"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("rotate the live token", resp.get_json()["description"])
        self.assertEqual(asdict(self.service.config), before)
        self.assertEqual(self.service.config_loaded_at, loaded_at)
        self.assertNotIn(token, str(log.call_args_list))
        self.assertNotIn(token, resp.get_data(as_text=True))
        after_health = self.client.get("/healthz")
        self.assertEqual(after_health.status_code, before_health.status_code)
        self.assertEqual(after_health.get_json()["problems"],
                         before_health.get_json()["problems"])
        anonymous = create_app(self.service).test_client()
        self.assertEqual(anonymous.get("/api/status", headers={
            "Authorization": f"Bearer {token}"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
