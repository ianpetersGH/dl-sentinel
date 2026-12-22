"""The Zoom status watcher (#570): Zoom's public status feed, the room
connector component, info alerts. Offline: a fake transport serves a real
summary saved from Zoom's status page (tests/fixtures/zoom_status/)."""

import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError

from sentinel import http, zoom_status
from sentinel.alerter import Alerter
from sentinel.config import ZoomStatusConfig, load_config
from sentinel.constants import SEV_INFO
from sentinel.db import DB
from sentinel.zoom_status import (ALERT_TITLE, EPISODE_KEY, NOT_OPERATIONAL,
                                  OPERATIONAL, UNKNOWN, ZoomStatusWatcher,
                                  parse_summary)

from fixtures import make_config, make_service

FIXTURE = Path(__file__).parent / "fixtures" / "zoom_status" / "summary.json"
CONNECTOR_ID = "3ml2fn8g0psv"
CONNECTOR = "Zoom Conference Room Connector"


def summary_with(status=None, *, incident=None, component_id=CONNECTOR_ID):
    """The saved summary, with the connector's status (and id) changed."""
    data = json.loads(FIXTURE.read_bytes())
    for c in data["components"]:
        if c["id"] == CONNECTOR_ID:
            if status is not None:
                c["status"] = status
            c["id"] = component_id
    if incident is not None:
        data["incidents"].append({
            "name": incident, "status": "investigating",
            "components": [{"id": component_id, "name": CONNECTOR}]})
    return json.dumps(data).encode()


class FakeTransport:
    def __init__(self, body=None, error=None):
        self.body = FIXTURE.read_bytes() if body is None else body
        self.error = error
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error is not None:
            raise self.error
        return 200, {"Content-Type": "application/json"}, self.body


class ParseTests(unittest.TestCase):
    def test_the_saved_summary_has_the_connector_operational(self):
        state, status, name, incidents = parse_summary(
            FIXTURE.read_bytes(), CONNECTOR_ID, CONNECTOR)
        self.assertEqual((state, status, name), (OPERATIONAL, "operational", CONNECTOR))
        self.assertEqual(incidents, [])

    def test_every_non_operational_status_is_not_operational(self):
        for status in ("degraded_performance", "partial_outage",
                       "major_outage", "under_maintenance"):
            with self.subTest(status=status):
                state = parse_summary(summary_with(status), CONNECTOR_ID, CONNECTOR)[0]
                self.assertEqual(state, NOT_OPERATIONAL)

    def test_a_changed_id_falls_back_to_the_exact_name(self):
        body = summary_with("major_outage", component_id="new-id")
        self.assertEqual(parse_summary(body, CONNECTOR_ID, CONNECTOR)[1], "major_outage")

    def test_a_name_several_components_share_is_refused(self):
        # Zoom's page has three components called "Zoom Rooms".
        with self.assertRaisesRegex(zoom_status.ParseError, "named"):
            parse_summary(FIXTURE.read_bytes(), "", "Zoom Rooms")

    def test_open_incidents_naming_the_component_are_returned(self):
        body = summary_with("partial_outage", incident="Room connector joins failing")
        self.assertEqual(parse_summary(body, CONNECTOR_ID, CONNECTOR)[3],
                         ["Room connector joins failing"])

    def test_unusable_bodies_raise(self):
        cases = {
            "not json": b"<html>maintenance</html>",
            "not an object": b"[]",
            "no components": b'{"page": {}}',
            "component missing": b'{"components": [{"id": "x", "name": "y", "status": "operational"}]}',
            "unknown status": summary_with("sort_of_fine"),
        }
        data = json.loads(FIXTURE.read_bytes())
        for c in data["components"]:
            if c["id"] == CONNECTOR_ID:
                del c["status"]
        cases["missing status"] = json.dumps(data).encode()
        for label, body in cases.items():
            with self.subTest(label), self.assertRaises(zoom_status.ParseError):
                parse_summary(body, CONNECTOR_ID, CONNECTOR)


class WatcherTestCase(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.config.zoom_status = ZoomStatusConfig(enabled=True)
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.lines = []
        self.alerter = Alerter(self.config, self.lines.append, self.db)

    def watcher(self, transport):
        return ZoomStatusWatcher(self.config, self.alerter, self.lines.append,
                                 self.db, transport=transport)

    def open_alerts(self):
        return self.db.alerts.active_service_alerts(ALERT_TITLE)

    def all_alerts(self):
        return [a for a in self.db.alerts.active_alerts()
                + self.db.alerts.recent_resolved_alerts()
                if a["title"] == ALERT_TITLE]


class WatcherTests(WatcherTestCase):
    def test_operational_raises_nothing(self):
        transport = FakeTransport()
        self.watcher(transport).tick()
        self.assertEqual(self.all_alerts(), [])
        self.assertIsNone(self.db.get_setting(EPISODE_KEY))

    def test_the_fetch_uses_the_bounded_helper_contract(self):
        transport = FakeTransport()
        self.watcher(transport).tick()
        (method, url, kwargs), = transport.calls
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://www.zoomstatus.com/api/v2/summary.json")
        self.assertTrue(kwargs["verify"])
        self.assertEqual(kwargs["max_bytes"], zoom_status.MAX_RESPONSE_BYTES)
        self.assertEqual(kwargs["timeout"], 15)
        self.assertNotIn("follow_redirects", kwargs)   # same-origin only
        self.assertLess(FIXTURE.stat().st_size, zoom_status.MAX_RESPONSE_BYTES)

    def test_degraded_raises_one_info_alert(self):
        transport = FakeTransport(summary_with(
            "degraded_performance", incident="Elevated join failures"))
        w = self.watcher(transport)
        w.tick()
        w.tick()
        alerts = self.open_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], SEV_INFO)
        self.assertIn("degraded performance", alerts[0]["message"])
        self.assertIn("Elevated join failures", alerts[0]["message"])
        self.assertIsNone(alerts[0]["device_name"])

    def test_a_restart_does_not_repeat_the_alert(self):
        transport = FakeTransport(summary_with("major_outage"))
        self.watcher(transport).tick()
        self.watcher(transport).tick()      # a new process, same database
        self.assertEqual(len(self.all_alerts()), 1)

    def test_an_acknowledged_alert_is_not_raised_again_in_the_same_episode(self):
        transport = FakeTransport(summary_with("partial_outage"))
        w = self.watcher(transport)
        w.tick()
        self.db.alerts.resolve_alerts([a["id"] for a in self.open_alerts()])
        w.tick()
        self.watcher(transport).tick()
        self.assertEqual(len(self.all_alerts()), 1)
        self.assertEqual(self.open_alerts(), [])

    def test_a_status_change_within_the_episode_is_logged_not_alerted(self):
        transport = FakeTransport(summary_with("degraded_performance"))
        w = self.watcher(transport)
        w.tick()
        transport.body = summary_with("major_outage")
        w.tick()
        self.assertEqual(len(self.all_alerts()), 1)
        self.assertTrue(any("now major outage" in line for line in self.lines))

    def test_recovery_resolves_the_alert_and_ends_the_episode(self):
        transport = FakeTransport(summary_with("major_outage"))
        w = self.watcher(transport)
        w.tick()
        transport.body = FIXTURE.read_bytes()
        w.tick()
        self.assertEqual(self.open_alerts(), [])
        (resolved,) = self.all_alerts()
        self.assertEqual(resolved["resolved_how"], "recovered")
        self.assertIsNone(self.db.get_setting(EPISODE_KEY))
        # The next outage is a new episode with its own alert.
        transport.body = summary_with("degraded_performance")
        w.tick()
        self.assertEqual(len(self.open_alerts()), 1)

    def test_recovery_after_a_restart_resolves_the_earlier_alert(self):
        self.watcher(FakeTransport(summary_with("major_outage"))).tick()
        self.watcher(FakeTransport()).tick()
        self.assertEqual(self.open_alerts(), [])


class UnknownTests(WatcherTestCase):
    FAILURES = {
        "dns": URLError(OSError("name resolution failed")),
        "http 503": HTTPError("https://example.org", 503, "unavailable", {}, None),
        "too large": URLError(http.ResponseTooLarge("body exceeds limit")),
        "timeout": TimeoutError("timed out"),
    }
    BODIES = {
        "html": b"<html>down for maintenance</html>",
        "empty": b"",
        "no component": b'{"components": []}',
        "new status word": summary_with("mostly_fine"),
    }

    def cases(self):
        for label, error in self.FAILURES.items():
            yield label, FakeTransport(error=error)
        for label, body in self.BODIES.items():
            yield label, FakeTransport(body)

    def test_unknown_never_raises_an_alert(self):
        for label, transport in self.cases():
            with self.subTest(label):
                w = self.watcher(transport)
                w.tick()
                self.assertEqual(w.last["state"], UNKNOWN)
                self.assertTrue(w.last["error"])
                self.assertEqual(self.all_alerts(), [])

    def test_unknown_never_resolves_an_open_alert(self):
        self.watcher(FakeTransport(summary_with("major_outage"))).tick()
        for label, transport in self.cases():
            with self.subTest(label):
                self.watcher(transport).tick()
                self.assertEqual(len(self.open_alerts()), 1)
                self.assertIsNotNone(self.db.get_setting(EPISODE_KEY))

    def test_unknown_is_logged_once_until_it_changes(self):
        w = self.watcher(FakeTransport(error=TimeoutError("timed out")))
        w.tick()
        w.tick()
        self.assertEqual(sum("unknown" in line for line in self.lines), 1)

    def test_tests_cannot_reach_zoom(self):
        # Built without a transport, the watcher would use the shared HTTP
        # helper; the test helpers make that refuse, and refusal is unknown.
        w = ZoomStatusWatcher(self.config, self.alerter, self.lines.append, self.db)
        w.tick()
        self.assertEqual(w.last["state"], UNKNOWN)
        self.assertIn("reached the network", w.last["error"])


class ConfigTests(unittest.TestCase):
    def load(self, tmp, block):
        base = {"devices": [{"name": "Room A", "ip": "192.0.2.10", "school": "S"}]}
        if block is not ...:
            base["zoom_status"] = block
        path = Path(tmp) / "c.json"
        path.write_text(json.dumps(base))
        return load_config(path)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_absent_block_is_off(self):
        cfg = self.load(self.tmp.name, ...)
        self.assertEqual(cfg.zoom_status, ZoomStatusConfig())
        self.assertFalse(cfg.zoom_status.enabled)

    def test_an_empty_block_turns_it_on_with_the_defaults(self):
        cfg = self.load(self.tmp.name, {})
        self.assertTrue(cfg.zoom_status.enabled)
        self.assertEqual(cfg.zoom_status.component_id, CONNECTOR_ID)
        self.assertEqual(cfg.zoom_status.component_name, CONNECTOR)
        self.assertEqual(cfg.zoom_status.poll_interval_sec, 300)
        self.assertFalse([w for w in cfg.warnings if "zoom_status" in w])

    def test_enabled_false_is_off(self):
        self.assertFalse(self.load(self.tmp.name, {"enabled": False}).zoom_status.enabled)

    def test_bad_values_warn_and_never_stop_the_load(self):
        cfg = self.load(self.tmp.name, {
            "enabled": "yes", "url": "http://insecure.example.org/",
            "poll_interval_sec": 5, "request_timeout_sec": "15",
            "component_name": 7, "colour": "blue"})
        zs = cfg.zoom_status
        self.assertFalse(zs.enabled)
        self.assertEqual(zs.url, ZoomStatusConfig().url)
        self.assertEqual(zs.poll_interval_sec, 300)
        self.assertEqual(zs.request_timeout_sec, 15)
        self.assertEqual(zs.component_name, CONNECTOR)
        warned = " ".join(w for w in cfg.warnings if "zoom_status" in w)
        for word in ("enabled", "url", "poll_interval_sec",
                     "request_timeout_sec", "component_name", "colour"):
            self.assertIn(word, warned)

    def test_a_block_that_is_not_an_object_is_off(self):
        cfg = self.load(self.tmp.name, "on")
        self.assertFalse(cfg.zoom_status.enabled)
        self.assertTrue([w for w in cfg.warnings if "zoom_status" in w])

    def test_check_config_shows_the_block(self):
        cfg = self.load(self.tmp.name, {"poll_interval_sec": 600})
        self.assertEqual(cfg.effective_dict()["zoom_status"]["poll_interval_sec"], 600)


class ServiceTests(unittest.TestCase):
    def test_off_by_default_and_never_started(self):
        service = make_service()
        self.addCleanup(service.db.close)
        self.assertFalse(service.config.zoom_status.enabled)
        self.assertFalse(service.zoom_status_watcher.is_alive())

    def test_enabled_it_starts_and_stops_with_the_service(self):
        config = make_config()
        config.zoom_status = ZoomStatusConfig(enabled=True)
        config.scheduling_enabled = False
        service = make_service(config)
        self.addCleanup(service.db.close)
        service.poller.start = lambda: None
        service.poller.stop = lambda: None
        service.zoom_status_watcher.transport = FakeTransport()
        service.start()
        try:
            self.assertTrue(service.zoom_status_watcher.is_alive())
        finally:
            service.stop()
        self.assertFalse(service.zoom_status_watcher.is_alive())

    def test_not_part_of_healthz(self):
        # /healthz backs the upgrade health check; Zoom's trouble must never
        # make it 503. The watcher has no heartbeat and no health component.
        service = make_service()
        self.addCleanup(service.db.close)
        payload = service.health()[0]
        self.assertNotIn("zoom", json.dumps(payload.get("components", {})).lower())
        source = (Path(zoom_status.__file__)).read_text(encoding="utf-8")
        self.assertNotIn("record_heartbeat", source)


if __name__ == "__main__":
    unittest.main()
