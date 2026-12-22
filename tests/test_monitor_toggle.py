"""Pause/resume monitoring toggle (#104): live apply, config persistence,
event trail, and the daily auto-resume ping sweep."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sentinel.config import ConfigError, load_config, persist_device_monitor
from sentinel.constants import STATUS_PAUSED
from sentinel.db import DB
from sentinel.poller import Poller
from sentinel.service import SentinelService
from sentinel.status import PollResult

from fixtures import make_config, make_service


class SetDeviceMonitorTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(make_config(sip=True))
        self.dev = self.service.config.devices[0]

    def tearDown(self):
        self.service.db.close()

    def test_pause_applies_live_and_updates_snapshot(self):
        # Room is DOWN and visible as such...
        self.service.process_result(PollResult(device=self.dev, reachable=False))
        result = self.service.set_device_monitor(self.dev.name, False)
        self.assertEqual(result, {"name": self.dev.name, "monitor": False,
                                  "persisted": True})
        # ...the config object the poller reads is flipped, so the next
        # cycle's poll_one returns early without contacting the room...
        self.assertFalse(self.service.config.devices[0].monitor)
        # ...and the snapshot shows PAUSED immediately, not on the next poll.
        row = next(d for d in self.service.snapshot()["devices"]
                   if d["name"] == self.dev.name)
        self.assertEqual(row["status"], STATUS_PAUSED)
        self.assertFalse(row["monitor"])
        self.assertIsNone(row["warn_reason"])

    def test_resume_flips_the_flag_but_waits_for_a_real_poll(self):
        self.service.set_device_monitor(self.dev.name, False)
        result = self.service.set_device_monitor(self.dev.name, True)
        self.assertTrue(result["monitor"])
        self.assertTrue(self.service.config.devices[0].monitor)
        row = next(d for d in self.service.snapshot()["devices"]
                   if d["name"] == self.dev.name)
        # Still PAUSED as a placeholder — the truth arrives with the next
        # poll, exactly like the pre-first-cycle pending state.
        self.assertEqual(row["status"], STATUS_PAUSED)
        self.assertTrue(row["monitor"])

    def test_unknown_device_returns_none(self):
        self.assertIsNone(self.service.set_device_monitor("No Such Room", False))

    def test_toggle_records_events_with_source(self):
        self.service.set_device_monitor(self.dev.name, False, source="web")
        self.service.set_device_monitor(self.dev.name, True, source="daily auto-resume")
        events = [(kind, detail) for ts, kind, f, t, detail
                  in self.service.db.fleet.device_events(self.dev.name)]
        self.assertIn(("monitor_paused", "source=web"), events)
        self.assertIn(("monitor_resumed", "source=daily auto-resume"), events)

    def test_noop_toggle_records_no_event(self):
        self.service.set_device_monitor(self.dev.name, True)   # already True
        kinds = [kind for ts, kind, f, t, d
                 in self.service.db.fleet.device_events(self.dev.name)]
        self.assertNotIn("monitor_resumed", kinds)


class PersistenceTests(unittest.TestCase):
    """The config-file side: only the one flag changes, everything else in
    the file — including keys the dataclasses don't model — survives."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sentinel_config.json"
        self.raw = {
            "poll_interval_sec": 60,
            "devices": [
                {"name": "Northview DL Room", "school": "Northview",
                 "ip": "198.51.100.104", "password": "hunter2",
                 "model": "Room Kit Plus", "asset_id": "DEMO-COD-02"},
                {"name": "WDV Room 1", "school": "Woodview",
                 "ip": "198.51.100.105", "monitor": True},
            ],
        }
        self.path.write_text(json.dumps(self.raw, indent=2), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_persist_changes_only_the_monitor_flag(self):
        persist_device_monitor(self.path, "Northview DL Room", False)
        after = json.loads(self.path.read_text(encoding="utf-8"))
        northview = after["devices"][0]
        self.assertFalse(northview["monitor"])
        # Untouched: the real password, the unrecognised keys, the sibling
        # device, and the top-level settings.
        self.assertEqual(northview["password"], "hunter2")
        self.assertEqual(northview["asset_id"], "DEMO-COD-02")
        self.assertEqual(after["devices"][1], self.raw["devices"][1])

    def test_persist_unknown_device_raises(self):
        with self.assertRaises(ConfigError):
            persist_device_monitor(self.path, "No Such Room", False)
        # And the file was not rewritten.
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         self.raw)

    def test_persist_invalid_json_raises(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ConfigError):
            persist_device_monitor(self.path, "Northview DL Room", False)

    def test_service_round_trip_through_a_real_config_file(self):
        # load_config -> toggle -> load_config again agrees, which is the
        # issue's requirement that console, web and a restart see one state.
        service = SentinelService(config=load_config(self.path),
                                  db=DB(Path(":memory:")))
        try:
            result = service.set_device_monitor("Northview DL Room", False)
            self.assertTrue(result["persisted"])
            reloaded = load_config(self.path)
            flags = {d.name: d.monitor for d in reloaded.devices}
            self.assertFalse(flags["Northview DL Room"])
            self.assertTrue(flags["WDV Room 1"])
        finally:
            service.db.close()

    def test_failed_write_still_applies_live_and_reports_it(self):
        service = SentinelService(config=load_config(self.path),
                                  db=DB(Path(":memory:")))
        try:
            self.path.unlink()      # make the persist step fail
            result = service.set_device_monitor("Northview DL Room", False)
            self.assertEqual(result["monitor"], False)
            self.assertFalse(result["persisted"])
            self.assertFalse(service.config.devices[0].monitor)
        finally:
            service.db.close()


class PausedRecheckSweepTests(unittest.TestCase):
    """check_paused_devices: the daily ping that replaces pause durations."""

    def setUp(self):
        self.service = make_service(make_config(sip=True))
        self.northview, self.wdv = self.service.config.devices

    def tearDown(self):
        self.service.db.close()

    def test_answering_room_is_resumed_and_silent_room_stays_paused(self):
        self.service.set_device_monitor(self.northview.name, False)
        self.service.set_device_monitor(self.wdv.name, False)
        resumed = self.service.check_paused_devices(
            ping_fn=lambda ip, port: ip == self.northview.ip)
        self.assertEqual(resumed, [self.northview.name])
        self.assertTrue(self.service.config.devices[0].monitor)
        self.assertFalse(self.service.config.devices[1].monitor)
        kinds = [kind for ts, kind, f, t, d
                 in self.service.db.fleet.device_events(self.northview.name)]
        self.assertIn("monitor_resumed", kinds)

    def test_monitored_rooms_are_never_pinged(self):
        pinged = []
        self.service.check_paused_devices(
            ping_fn=lambda ip, port: pinged.append(ip) or False)
        self.assertEqual(pinged, [])

    # The two tests above both inject ping_fn, so the *default* one — the
    # only path production takes — was never exercised. #282 changed
    # Poller._tcp_check to return (reachable, error); a bare tuple is
    # truthy, so an unreachable room read as "answered" and the sweep
    # resumed every paused device in the fleet. These two pin the default.

    def test_default_ping_leaves_unreachable_rooms_paused(self):
        self.service.set_device_monitor(self.northview.name, False)
        self.service.set_device_monitor(self.wdv.name, False)
        with mock.patch.object(
                Poller, "_tcp_check",
                return_value=(False, "TimeoutError: timed out")):
            resumed = self.service.check_paused_devices()
        self.assertEqual(resumed, [])
        self.assertFalse(self.service.config.devices[0].monitor)
        self.assertFalse(self.service.config.devices[1].monitor)

    def test_default_ping_resumes_a_room_that_answers(self):
        self.service.set_device_monitor(self.northview.name, False)
        with mock.patch.object(Poller, "_tcp_check",
                               return_value=(True, None)):
            resumed = self.service.check_paused_devices()
        self.assertEqual(resumed, [self.northview.name])
        self.assertTrue(self.service.config.devices[0].monitor)


if __name__ == "__main__":
    unittest.main()
