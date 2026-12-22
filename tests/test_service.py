"""SentinelService pipeline and snapshot state (no network, no poller)."""

import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sentinel.config import DeviceConfig
from sentinel.constants import (
    SERVICE_EVENT_DEVICE,
    SEV_INFO,
    SEV_WARNING,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_PAUSED,
)
from sentinel.db import DB
from sentinel.stacked import (STACKED_ELSEWHERE, STACKED_NOT_IN_CLASS,
                              STACKED_P2P_AT_BELL)
from sentinel.status import PollResult

from fixtures import make_config, make_service, room
from helpers import CallListCodec, SignallingLock, fast_clock


def named_rooms():
    """The two rooms (and districts) the assertions below name."""
    return [room("Northview DL Room", "198.51.100.104", "Northview",
                 sip_uri="18101@example.org"),
            room("WDV Room 1", "198.51.100.105", "Woodview",
                 sip_uri="18102@example.org")]


def parsed_idle(**overrides):
    parsed = {
        "model": "SX80", "sw_version": "ce9.15", "uptime_sec": 100,
        "calls": [], "sip_registered": True, "h323_registered": None,
        "diagnostics_warning": False,
    }
    parsed.update(overrides)
    return parsed


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(make_config(named_rooms()))
        self.dev = self.service.config.devices[0]

    def tearDown(self):
        self.service.db.close()

    def test_initial_snapshot_shows_whole_fleet_pending(self):
        snap = self.service.snapshot()
        self.assertEqual(len(snap["devices"]), 2)
        self.assertTrue(all(d["status"] == STATUS_PAUSED for d in snap["devices"]))
        self.assertEqual(snap["summary"]["total"], 2)
        self.assertEqual(snap["summary"]["paused"], 2)
        self.assertIsNone(snap["last_outcome_at"])

    def test_process_result_updates_snapshot_and_summary(self):
        self.service.process_result(PollResult(device=self.dev, reachable=False))
        snap = self.service.snapshot()
        row = next(d for d in snap["devices"] if d["name"] == self.dev.name)
        self.assertEqual(row["status"], STATUS_DOWN)
        self.assertIsNotNone(row["last_poll"])
        self.assertEqual(snap["summary"]["down"], 1)
        self.assertIsNotNone(snap["last_outcome_at"])

    def test_in_call_row_carries_far_end(self):
        calls = [{"remote": "18102@example.org", "duration": "60",
                  "direction": "Outgoing", "status": "Connected", "protocol": "Sip"}]
        result = PollResult(device=self.dev, reachable=True, latency_ms=50,
                            parsed=parsed_idle(calls=calls))
        self.service.process_result(result)
        snap = self.service.snapshot()
        row = next(d for d in snap["devices"] if d["name"] == self.dev.name)
        self.assertEqual(row["status"], STATUS_IN_CALL)
        self.assertEqual(row["call_info"]["far_end"], "WDV Room 1")

    def test_error_diagnostic_level_reaches_alerter(self):
        self.service.config.in_school_hours = lambda *a, **kw: True
        result = PollResult(
            device=self.dev, reachable=True, latency_ms=50,
            parsed=parsed_idle(
                diagnostics_warning=True,
                diagnostics_messages=[{
                    "level": "Error", "type": "ProvisioningStatus",
                    "description": "Provisioning is in an error state.",
                }]))
        self.service.process_result(result)
        alert = self.service.db.alerts.active_alerts()[0]
        self.assertEqual(alert["title"], "Codec Diagnostic Error")
        self.assertEqual(alert["severity"], "warning")
        self.assertIn("ProvisioningStatus", alert["message"])

    def test_devices_sorted_by_school_then_name(self):
        snap = self.service.snapshot()
        self.assertEqual([d["school"] for d in snap["devices"]],
                         ["Northview", "Woodview"])

    def test_device_detail_known_and_unknown(self):
        self.service.process_result(PollResult(device=self.dev, reachable=False))
        detail = self.service.device_detail(self.dev.name)
        self.assertEqual(detail["status"], STATUS_DOWN)
        self.assertIn("uptime_24h", detail)
        self.assertIn("sparkline_24h", detail)
        self.assertIn("scorecard_30d", detail)
        self.assertTrue(any(e["kind"] == "transition" for e in detail["events"]))

        self.assertIsNone(self.service.device_detail("No Such Room"))

    def test_sweep_groups_problems_by_school(self):
        self.service.process_result(PollResult(device=self.dev, reachable=False))
        ok_dev = self.service.config.devices[1]
        self.service.process_result(PollResult(device=ok_dev, reachable=True,
                                               latency_ms=50, parsed=parsed_idle()))
        sweep = self.service.sweep()
        self.assertFalse(sweep["all_green"])
        self.assertIn("Northview", sweep["problems_by_school"])
        self.assertNotIn("Woodview", sweep["problems_by_school"])


class DowntimeReportTests(unittest.TestCase):
    """A gap since the last heartbeat used to only ever be a startup alert
    (reporting spec §5.8) — this is the durable record of it."""

    def test_a_long_gap_since_the_last_heartbeat_is_recorded(self):
        db = DB(Path(":memory:"))
        stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        db.record_heartbeat("scheduler", ts=stale)
        config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
        ])
        service = make_service(config, db)
        try:
            kinds = [e[1] for e in db.fleet.device_events(SERVICE_EVENT_DEVICE)]
            self.assertIn("service_downtime", kinds)
        finally:
            service.db.close()

    def test_a_short_gap_is_not_recorded(self):
        db = DB(Path(":memory:"))
        recent = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        db.record_heartbeat("scheduler", ts=recent)
        config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
        ])
        service = make_service(config, db)
        try:
            kinds = [e[1] for e in db.fleet.device_events(SERVICE_EVENT_DEVICE)]
            self.assertNotIn("service_downtime", kinds)
        finally:
            service.db.close()


class ReraisePipelineTests(unittest.TestCase):
    """maybe_reraise is driven from process_result every poll cycle, not
    only on transitions (#281) — a device that stays DOWN never produces
    the transition that maybe_alert_transition needs."""

    def setUp(self):
        self.service = make_service(make_config(named_rooms()))
        self.service.config.in_school_hours = lambda *a, **kw: True

    def tearDown(self):
        self.service.db.close()

    def _down(self):
        self.service.process_result(PollResult(device=self.service.config.devices[0],
                                               reachable=False))

    def test_stays_down_re_raises_after_the_acks_cooldown(self):
        # The ack is backdated 90 minutes, so the 60-minute cooldown
        # counted from it has expired: the very next poll cycle re-raises,
        # even though the device produces no transition (DOWN -> DOWN).
        self._down()                                   # raises Device DOWN
        alert_id = self.service.db.alerts.active_alerts()[0]["id"]
        from datetime import datetime, timedelta
        acked = (datetime.now() - timedelta(minutes=90)).isoformat()
        self.service.db.alerts.resolve_alerts([alert_id], how="ack", ts=acked)
        self._down()                                   # next cycle, no transition
        rows = self.service.db.alerts.active_alerts()
        self.assertEqual([r["title"] for r in rows], ["Device still failing"])

    def test_no_re_raise_while_the_ack_cooldown_is_running(self):
        # Same pipeline, ack only 5 minutes old: still snoozing.
        self._down()
        alert_id = self.service.db.alerts.active_alerts()[0]["id"]
        from datetime import datetime, timedelta
        acked = (datetime.now() - timedelta(minutes=5)).isoformat()
        self.service.db.alerts.resolve_alerts([alert_id], how="ack", ts=acked)
        self._down()
        self.assertEqual(self.service.db.alerts.active_alerts(), [])

    def test_failure_outside_school_hours_alerts_when_they_start(self):
        # Fails overnight (gate drops the transition alert), stays DOWN:
        # the first school-hours cycle raises it with no new transition.
        self.service.config.in_school_hours = lambda *a, **kw: False
        self._down()
        self._down()
        self.assertEqual(self.service.db.alerts.active_alerts(), [])
        self.service.config.in_school_hours = lambda *a, **kw: True
        self._down()
        self._down()
        rows = self.service.db.alerts.active_alerts()
        self.assertEqual([r["title"] for r in rows], ["Device DOWN"])
        self.assertIn("failing since", rows[0]["message"])
        self.assertEqual(self.service.unalerted_failing(), [])

    def test_device_row_carries_the_alerted_flag(self):
        # Stage 1: the snapshot distinguishes "quiet because healthy" from
        # "quiet because someone acked". Two cycles: the flag is computed
        # before the transition cycle raises its alert, so the second
        # cycle is the first one that can see it.
        self._down()
        self._down()
        row = self.service.snapshot()["devices"][0]
        self.assertTrue(row["alerted"])


class StackedCallNoticeTests(unittest.TestCase):
    """A room in more than one live call while in no class gets one info
    alert per episode from the poller (#392). call_info names only the
    first call, which hid the 2026-09-25 P2P call under VMR 60020."""

    P2P = {"remote": "sip:18102@example.org", "call_id": "3",
           "status": "OnHold"}
    VMR = {"remote": "sip:60020@198.51.100.101", "call_id": "4",
           "status": "Connected"}

    def setUp(self):
        self.service = make_service(make_config(named_rooms()))
        self.dev = self.service.config.devices[0]

    def tearDown(self):
        self.service.db.close()

    def _poll(self, *calls, reachable=True):
        parsed = parsed_idle(calls=list(calls)) if reachable else None
        self.service.process_result(PollResult(
            device=self.dev, reachable=reachable, latency_ms=50,
            parsed=parsed))

    def _notices(self):
        # Resolved ones too: the episode ending resolves its notice (#439).
        db = self.service.db
        return [a for a in db.alerts.active_alerts() + db.alerts.recent_resolved_alerts()
                if a["title"] == STACKED_NOT_IN_CLASS]

    def _open_notices(self):
        return [a for a in self.service.db.alerts.active_alerts()
                if a["title"] == STACKED_NOT_IN_CLASS]

    def test_the_notice_survives_the_room_coming_back_from_down(self):
        # #439: DOWN -> IN_CALL resolved it while both calls stayed up.
        self.service.config.in_school_hours = lambda *a, **kw: True
        self._poll(self.P2P, self.VMR)
        self._poll(reachable=False)
        self._poll(self.P2P, self.VMR)
        self.assertEqual(len(self._open_notices()), 1)
        self.assertEqual(len(self._notices()), 1)
        # The room's other alerts still auto-resolve as before.
        self.assertEqual([a["title"]
                          for a in self.service.db.alerts.recent_resolved_alerts()],
                         ["Device DOWN"])

    def test_the_episode_ending_resolves_its_notice(self):
        self._poll(self.P2P, self.VMR)
        self._poll(self.VMR)
        self.assertEqual(self._open_notices(), [])
        [notice] = self._notices()
        self.assertEqual(notice["resolved_how"], "recovered")

    def test_an_unreadable_poll_resolves_nothing(self):
        self._poll(self.P2P, self.VMR)
        self._poll(reachable=False)
        self._poll(reachable=False)
        self.assertEqual(len(self._open_notices()), 1)

    def test_a_room_in_two_calls_outside_a_class_is_noticed_once(self):
        self._poll(self.P2P, self.VMR)
        self._poll(self.P2P, self.VMR)
        notices = self._notices()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["severity"], SEV_INFO)
        self.assertEqual(notices[0]["device_name"], self.dev.name)
        self.assertIn("sip:18102@example.org (call 3, OnHold)",
                      notices[0]["message"])
        self.assertIn("sip:60020@198.51.100.101 (call 4, Connected)",
                      notices[0]["message"])

    def test_the_episode_ends_at_one_live_call(self):
        self._poll(self.P2P, self.VMR)
        self._poll(self.VMR)
        self._poll(self.P2P, self.VMR)
        self.assertEqual(len(self._notices()), 2)

    def test_an_unreadable_poll_does_not_end_the_episode(self):
        self._poll(self.P2P, self.VMR)
        self._poll(reachable=False)
        self._poll(self.P2P, self.VMR)
        self.assertEqual(len(self._notices()), 1)

    def test_a_call_still_ringing_is_not_a_second_call(self):
        self._poll(self.VMR, dict(self.P2P, status="Ringing"))
        self.assertEqual(self._notices(), [])

    def test_a_room_with_a_leg_in_a_live_class_is_left_to_the_monitor(self):
        codec = CallListCodec()
        self.service.orchestrator.codec = codec
        self.service.orchestrator.connect_now(
            [self.dev.name], "60020@example.org", background=False,
            dial_direction="codec")
        self._poll(self.P2P, self.VMR)
        self.assertEqual(self._notices(), [])


class StackedCallFleetTests(unittest.TestCase):
    """#392: the fleet row (/api/status, get_fleet_status, the
    dashboard's room card) carries a room's findings as {title, detail,
    severity}: its class leg's, or the poller's not-in-class notice. Built
    from what was already recorded, with no new polling."""

    P2P = StackedCallNoticeTests.P2P
    VMR = StackedCallNoticeTests.VMR
    CLASS = "12345@example.org"

    def setUp(self):
        self.service = make_service(make_config(named_rooms()))
        self.dev = self.service.config.devices[0]
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.orch.codec = self.codec
        self.orch.sleep, self.orch.monotonic = fast_clock()

    def tearDown(self):
        self.service.db.close()

    def _row(self, name=None):
        return next(d for d in self.service.snapshot()["devices"]
                    if d["name"] == (name or self.dev.name))

    def _poll(self, *calls):
        self.service.process_result(PollResult(
            device=self.dev, reachable=True, latency_ms=50,
            parsed=parsed_idle(calls=list(calls))))

    def _class_with_a_p2p_call(self, passes=2):
        """The class call, and a P2P call to the
        other room of the class held under it."""
        sid = self.orch.connect_now(["Northview DL Room", "WDV Room 1"],
                                    self.CLASS, occurrence_id=29,
                                    dial_direction="codec", background=False)
        self.codec.calls[self.dev.name] = [
            ("3", "sip:18102@example.org", "OnHold"),
            ("1", self.CLASS, "Connected")]
        for _ in range(passes):
            self.orch.monitor_session(sid, background=False)
        return sid

    def test_a_room_in_no_class_shows_the_notice_as_info(self):
        self._poll(self.P2P, self.VMR)
        self.assertEqual(self._row()["stacked_calls"], [{
            "title": STACKED_NOT_IN_CLASS,
            "detail": "Northview DL Room holds 2 live calls: "
                      "sip:18102@example.org (call 3, OnHold); "
                      "sip:60020@198.51.100.101 (call 4, Connected)",
            "severity": SEV_INFO}])
        self.assertEqual(self._row("WDV Room 1")["stacked_calls"], [])

        self._poll(self.VMR)
        self.assertEqual(self._row()["stacked_calls"], [])

    def test_the_notice_follows_the_calls_the_room_holds_now(self):
        self._poll(self.P2P, self.VMR)
        third = {"remote": "sip:90020@example.org", "call_id": "5",
                 "status": "OnHold"}
        self._poll(self.P2P, self.VMR, third)
        [finding] = self._row()["stacked_calls"]
        self.assertIn("holds 3 live calls", finding["detail"])

    def test_a_room_in_a_class_shows_its_leg_finding(self):
        self._class_with_a_p2p_call()
        [finding] = self._row()["stacked_calls"]
        self.assertEqual(finding["title"], STACKED_ELSEWHERE)
        self.assertEqual(finding["severity"], "critical")
        self.assertIn("sip:18102@example.org (call 3, OnHold)",
                      finding["detail"])
        self.assertEqual(self._row("WDV Room 1")["stacked_calls"], [])

    def test_the_leg_finding_leaves_the_row_when_it_clears(self):
        sid = self._class_with_a_p2p_call()
        self.codec.calls[self.dev.name] = [("1", self.CLASS, "Connected")]
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(self._row()["stacked_calls"], [])

    def test_the_class_alert_survives_the_pollers_recovery_until_it_clears(self):
        # #439, the 09-25 shape end to end: the poller loses the room for a
        # poll mid-class and gets it back, still in both calls.
        sid = self._class_with_a_p2p_call()
        db = self.service.db

        def open_():
            return [a for a in db.alerts.active_alerts()
                    if a["title"] == STACKED_ELSEWHERE]

        self.assertEqual(len(open_()), 1)
        self.service.process_result(PollResult(device=self.dev,
                                               reachable=False))
        self._poll(self.P2P, {"remote": self.CLASS, "call_id": "1",
                              "status": "Connected"})
        self.assertEqual(self._row()["status"], STATUS_IN_CALL)
        self.assertEqual(len(open_()), 1)

        self.codec.calls[self.dev.name] = [("1", self.CLASS, "Connected")]
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(open_(), [])
        [row] = [a for a in db.alerts.recent_resolved_alerts()
                 if a["title"] == STACKED_ELSEWHERE]
        self.assertEqual((row["device_name"], row["occurrence_id"]),
                         (self.dev.name, 29))

    def test_a_normal_class_shows_nothing(self):
        sid = self.orch.connect_now(["Northview DL Room", "WDV Room 1"],
                                    self.CLASS, dial_direction="codec",
                                    background=False)
        for _ in range(3):
            self.orch.monitor_session(sid, background=False)
        self.assertEqual([d["stacked_calls"]
                          for d in self.service.snapshot()["devices"]],
                         [[], []])

    def test_the_leg_finding_wins_over_a_notice_from_before_the_bell(self):
        # 09-25: the P2P call was up at 07:57, before Sentinel dialled.
        self._poll(self.P2P, self.VMR)
        self._class_with_a_p2p_call()
        self.assertEqual([f["title"] for f in self._row()["stacked_calls"]],
                         [STACKED_ELSEWHERE])

    def test_the_shared_rows_are_not_written(self):
        self._poll(self.P2P, self.VMR)
        self.service.snapshot()
        self.assertNotIn("stacked_calls", self.service._latest[self.dev.name])

    def test_findings_are_read_under_the_orchestrator_lock(self):
        self._class_with_a_p2p_call()
        real = self.orch._lock
        queued = threading.Event()
        self.orch._lock = SignallingLock(real, queued)
        out = []
        reader = threading.Thread(
            target=lambda: out.append(self.service.snapshot()))
        with real:
            reader.start()
            self.assertTrue(queued.wait(5))
            self.assertEqual(out, [])
        reader.join(5)
        row = next(d for d in out[0]["devices"] if d["name"] == self.dev.name)
        self.assertEqual([f["title"] for f in row["stacked_calls"]],
                         [STACKED_ELSEWHERE])


class BellGuardServiceTests(unittest.TestCase):
    """The service hands the orchestrator the poller's view, so the bell
    guard (#392) sees the rooms the poller last saw in a call:
    two rooms of one class in a P2P call at the bell."""

    CLASS = "60020@example.org"

    def setUp(self):
        self.service = make_service(make_config(named_rooms()))
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.orch.codec = self.codec
        self.orch.sleep, self.orch.monotonic = fast_clock()

    def tearDown(self):
        self.service.db.close()

    def _poll(self, dev, *calls):
        self.service.process_result(PollResult(
            device=dev, reachable=True, latency_ms=50,
            parsed=parsed_idle(calls=list(calls))))

    def test_rooms_the_poller_sees_in_a_p2p_call_are_held_at_the_bell(self):
        northview, wdv = self.service.config.devices
        self._poll(northview, {"remote": "sip:18102@example.org",
                               "call_id": "3", "status": "Connected"})
        self._poll(wdv, {"remote": "sip:18101@example.org",
                         "call_id": "3", "status": "Connected"})
        self.codec.calls[northview.name] = [
            ("3", "sip:18102@example.org", "Connected")]
        self.codec.calls[wdv.name] = [
            ("3", "sip:18101@example.org", "Connected")]

        sid = self.orch.connect_now([northview.name, wdv.name], self.CLASS,
                                    occurrence_id=29, dial_direction="codec",
                                    background=False)

        self.assertEqual(self.codec.dialed, [])
        legs = {leg["device_name"]: leg
                for leg in self.orch.sessions_snapshot()[0]["legs"]}
        self.assertEqual(legs[northview.name]["error"],
                         "held: in a point-to-point call with WDV Room 1")
        self.assertEqual(legs[wdv.name]["error"],
                         "held: in a point-to-point call with "
                         "Northview DL Room")
        alerts = [a for a in self.service.db.alerts.active_alerts()
                  if a["title"] == STACKED_P2P_AT_BELL]
        self.assertEqual(sorted(a["device_name"] for a in alerts),
                         [northview.name, wdv.name])
        self.assertEqual({a["severity"] for a in alerts}, {SEV_WARNING})
        self.assertIsNotNone(sid)

    def test_a_room_the_poller_sees_idle_is_not_read_before_dialling(self):
        northview, _wdv = self.service.config.devices
        self._poll(northview)
        self.orch.connect_now([northview.name], self.CLASS,
                              dial_direction="codec", background=False)
        self.assertEqual(self.codec.dialed, [(northview.name, self.CLASS)])
        # Only the dial's own verify read the codec.
        self.assertEqual(self.codec.fetches, {northview.name: 1})


if __name__ == "__main__":
    unittest.main()
