"""The Zoom far-end check (#373): is a Zoom-bound room actually in the meeting?

The monitor is driven with an injected clock against a fake Zoom client and
a fake orchestrator holding real Session/Leg objects, so what is under test
is which legs it asks about, what it concludes, and what it alerts.
"""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fixtures import make_config, make_service
from helpers import FakeAlerter

from sentinel.alerter import Alerter
from sentinel.config import (ConfigError, DeviceConfig, FarEndConfig,
                             ZoomConfig, load_config)
from sentinel.constants import (LEG_CONNECTED, LEG_RETRYING, SESSION_ACTIVE,
                                SESSION_DISCONNECTED, STATUS_IN_CALL,
                                STATUS_WARN)
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL, KIND_VMR
from sentinel.farend import (ABSENT, ACCOUNT_EXTERNAL, FAR_END_TITLES, IN_CLASS, NOT_CONFIGURED,
                             NOT_ON_ACCOUNT, NOT_STARTED, TITLES, UNIDENTIFIED,
                             UNKNOWN, WAITING_ROOM, FarEndMonitor, match_legs,
                             FarEndZoomClient, sip_participants)
from sentinel.orchestrator import Leg, Session
from sentinel.zoom import ZoomError, ZoomNotFound, ZoomRateLimited

MEETING = "12345678901"
ZOOM_URI = f"{MEETING}.6789..123456@zoomcrc.com"
PARTNER = "98765432109@zoomcrc.com"
T0 = datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc)


def local_iso(when):
    """The orchestrator's modern connected_at is an aware instant."""
    return when.isoformat()


def sip(status="in_meeting", sip_uri=None, from_sip_uri=None, name=None,
        device="H.323/SIP", **extra):
    record = {"device": device, "status": status, "user_name": name,
              "sip_uri": sip_uri, "from_sip_uri": from_sip_uri,
              "email": "someone@example.org", "ip_address": "203.0.113.9"}
    record.update(extra)
    return record


class FakeZoom:
    """Meetings by id: "live" with participant records, "idle" (ours, not
    live), absent from the dict means not on our account."""

    def __init__(self):
        self.meetings = {}
        self.calls = []
        self.raise_next = None

    def _note(self, name, meeting_id):
        self.calls.append((name, meeting_id))
        if self.raise_next is not None:
            error, self.raise_next = self.raise_next, None
            raise error

    def on_account(self, meeting_id):
        self._note("on_account", meeting_id)
        if meeting_id not in self.meetings:
            raise ZoomNotFound("not ours", status=404, code=3001)
        return True

    def meeting_live(self, meeting_id):
        self._note("meeting_live", meeting_id)
        return self.meetings.get(meeting_id, {}).get("live", False)

    def live_sip_participants(self, meeting_id):
        self._note("live_sip_participants", meeting_id)
        return sip_participants(
            self.meetings.get(meeting_id, {}).get("records", []))

    # -- test controls --------------------------------------------------

    def idle(self, meeting_id=MEETING):
        self.meetings[meeting_id] = {"live": False, "records": []}

    def live(self, *records, meeting_id=MEETING):
        self.meetings[meeting_id] = {"live": True, "records": list(records)}


class FakeOrchestrator:
    def __init__(self):
        self._sessions = []
        self.recorded = []

    def sessions(self):
        return list(self._sessions)

    def _record(self, device_name, kind, detail):
        self.recorded.append((device_name, kind, detail))


ROOM_A = DeviceConfig(name="Oakview DL Room 1", school="Oakview",
                      ip="10.0.0.1", sip_uri="18115@dl.example.net")
ROOM_B = DeviceConfig(name="Hillside DL Room 1", school="Hillside",
                      ip="10.0.0.2", sip_uri="18104@dl.example.net")


class FarEndTestCase(unittest.TestCase):
    zoom = True
    far_end = FarEndConfig()

    def setUp(self):
        self.config = make_config(
            devices=[ROOM_A, ROOM_B],
            zoom=(ZoomConfig("acct", "client", "secret") if self.zoom
                  else ZoomConfig()),
            far_end=self.far_end)
        self.fake = FakeZoom()
        self.orch = FakeOrchestrator()
        self.alerter = FakeAlerter()
        self.logs = []
        self.built = []
        self.mono = 0

        def factory(zoom_config):
            self.built.append(zoom_config)
            return self.fake

        self.monitor = FarEndMonitor(self.orch, self.config, self.alerter,
                                     self.logs.append, client_factory=factory,
                                     monotonic_fn=lambda: self.mono)

    def direct_session(self, *rooms, sid=1, destination=ZOOM_URI,
                       connected=T0, occurrence_id=7):
        legs = [Leg(device_name=r.name, state=LEG_CONNECTED,
                    connected_at=local_iso(connected), session_id=sid)
                for r in rooms]
        session = Session(id=sid, destination=destination, created_at="",
                          state=SESSION_ACTIVE, legs=legs,
                          occurrence_id=occurrence_id,
                          destination_kind=KIND_EXTERNAL)
        self.orch._sessions.append(session)
        return session

    def tick(self, minutes):
        self.mono = minutes * 60
        self.monitor.tick(T0 + timedelta(minutes=minutes))

    def state(self, room=ROOM_A, sid=1):
        entry = self.monitor._legs.get((sid, room.name))
        return entry.state if entry else None


# -- minimisation and matching -----------------------------------------

class SipParticipantsTests(unittest.TestCase):
    def test_only_sip_callers_are_kept_and_only_three_fields(self):
        kept = sip_participants([
            sip(sip_uri="sip:18115@dl.example.net;transport=tls",
                name="Oakview  DL Room 1"),
            {"device": "Windows", "status": "in_meeting",
             "user_name": "A Student", "email": "kid@example.org"},
            sip(from_sip_uri="<sip:18104@dl.example.net>",
                status="in_waiting_room"),
        ])
        self.assertEqual(kept, [
            {"status": "in_meeting", "uris": {"18115@dl.example.net"},
             "name": "oakview dl room 1"},
            {"status": "in_waiting_room", "uris": {"18104@dl.example.net"},
             "name": ""},
        ])

    def test_a_caller_with_a_sip_uri_counts_whatever_its_device_says(self):
        kept = sip_participants([sip(device="Unknown",
                                     sip_uri="18115@dl.example.net")])
        self.assertEqual(len(kept), 1)

    def test_a_caller_who_has_left_is_dropped(self):
        self.assertEqual(sip_participants([sip(
            sip_uri="18115@dl.example.net",
            leave_time="2026-11-10T14:05:00Z")]), [])


def target(key, *uris, names=()):
    return (key, set(uris), set(names))


class MatchLegsTests(unittest.TestCase):
    def test_a_room_is_matched_by_uri_user_part(self):
        out = match_legs([target("A", "18115@dl.example.net")],
                         sip_participants([sip(sip_uri="18115@10.0.0.1")]))
        self.assertEqual(out["A"][:1], (IN_CLASS,))
        self.assertEqual(out["A"][2], "identity")

    def test_numeric_aliases_are_matched_exactly_not_by_substring(self):
        out = match_legs(
            [target("A", "1370@dl.example.net")],
            sip_participants([sip(sip_uri="18115@dl.example.net"),
                              sip(sip_uri="99999@dl.example.net",
                                  status="in_waiting_room")]))
        self.assertEqual(out["A"], (UNKNOWN, UNIDENTIFIED, None))

    def test_a_room_is_matched_by_name(self):
        out = match_legs(
            [target("A", names=("oakview dl room 1",))],
            sip_participants([sip(name="Oakview DL Room 1",
                                  status="in_waiting_room")]))
        self.assertEqual(out["A"][0], WAITING_ROOM)

    def test_no_sip_caller_at_all_is_absent(self):
        out = match_legs([target("A", "18115@dl.example.net")], [])
        self.assertEqual(out["A"][0], ABSENT)

    def test_a_lone_unidentified_caller_does_not_establish_identity(self):
        out = match_legs([target("A", "18115@dl.example.net")],
                         sip_participants([sip(name="Zoom CRC",
                                               status="in_waiting_room")]))
        self.assertEqual(out["A"][0], UNKNOWN)
        self.assertIsNone(out["A"][2])

    def test_mixed_unidentified_callers_are_unknown(self):
        out = match_legs(
            [target("A", "a@x"), target("B", "b@x")],
            sip_participants([sip(name="one"),
                              sip(name="two", status="in_waiting_room")]))
        self.assertEqual(out["A"][0], UNKNOWN)
        self.assertEqual(out["B"][0], UNKNOWN)

    def test_identified_room_does_not_identify_the_remaining_caller(self):
        out = match_legs(
            [target("A", "18115@dl.example.net"), target("B", "18104@x")],
            sip_participants([sip(sip_uri="18115@dl.example.net"),
                              sip(name="Room", status="in_waiting_room")]))
        self.assertEqual(out["A"][0], IN_CLASS)
        self.assertEqual(out["B"][0], UNKNOWN)


# -- the monitor ---------------------------------------------------------

class NotConfiguredTests(FarEndTestCase):
    zoom = False

    def test_no_client_is_built_and_unknown_evidence_has_an_info_badge(self):
        self.direct_session(ROOM_A)
        self.tick(5)
        self.assertEqual(self.built, [])
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.state(), UNKNOWN)
        self.assertEqual(self.monitor._legs[(1, ROOM_A.name)].detail,
                         NOT_CONFIGURED)
        self.assertEqual(self.monitor.findings(1, ROOM_A.name)[0]["state"], UNKNOWN)
        self.assertEqual(self.alerter.raised, [])


class WhichLegsTests(FarEndTestCase):
    def test_room_pair_transport_does_not_query_its_original_zoom_destination(self):
        session = self.direct_session(ROOM_A, ROOM_B)
        session.transport = "room_pair"
        self.tick(5)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.alerter.raised, [])

    def test_a_vmr_class_room_leg_is_not_asked_about(self):
        session = self.direct_session(ROOM_A)
        session.destination_kind = KIND_VMR
        session.destination = "60020@dl.example.net"
        self.tick(5)
        self.assertEqual(self.fake.calls, [])

    def test_a_non_zoom_external_bridge_is_not_asked_about(self):
        self.direct_session(ROOM_A, destination="soc150@bridge.oakmere.edu")
        self.tick(5)
        self.assertEqual(self.fake.calls, [])

    def test_a_leg_not_connected_is_not_asked_about(self):
        session = self.direct_session(ROOM_A)
        session.legs[0].state = LEG_RETRYING
        self.tick(5)
        self.assertEqual(self.fake.calls, [])

    def test_the_first_check_waits_for_the_dashboard_to_catch_up(self):
        self.fake.idle()
        self.direct_session(ROOM_A)
        self.tick(1)                     # first_check_sec is 120
        self.assertEqual(self.fake.calls, [])
        self.tick(2)
        self.assertEqual(self.state(), NOT_STARTED)

    def test_a_pexip_dialled_zoom_site_is_matched_as_the_conference(self):
        legs = [Leg(device_name="OAKMERE Psychology", state=LEG_CONNECTED,
                    connected_at=local_iso(T0), session_id=3,
                    external_destination=ZOOM_URI)]
        self.orch._sessions.append(Session(
            id=3, destination="60020@dl.example.net", created_at="",
            state=SESSION_ACTIVE, legs=legs, occurrence_id=9,
            destination_kind=KIND_VMR))
        self.fake.live(sip(sip_uri="60020@dl.example.net",
                           status="in_waiting_room"))
        self.monitor.tick(T0 + timedelta(minutes=10))
        entry = self.monitor._legs[(3, "OAKMERE Psychology")]
        self.assertEqual(entry.state, WAITING_ROOM)
        # An external site's alert has no room scope.
        self.assertEqual(entry.device_name, None)


class StatesTests(FarEndTestCase):
    def test_partner_hosted_meeting_reads_account_external_quietly(self):
        self.direct_session(ROOM_A, destination=PARTNER)
        self.tick(3)
        self.tick(30)
        self.assertEqual(self.state(), ACCOUNT_EXTERNAL)
        self.assertEqual(self.monitor._legs[(1, ROOM_A.name)].detail,
                         NOT_ON_ACCOUNT)
        self.assertEqual(self.monitor.findings(1, ROOM_A.name)[0]["state"],
                         ACCOUNT_EXTERNAL)
        self.assertEqual(self.alerter.raised, [])

    def test_not_ours_is_remembered_between_ticks(self):
        self.direct_session(ROOM_A, destination=PARTNER)
        self.tick(3)
        self.tick(6)
        self.assertEqual([c for c in self.fake.calls
                          if c[0] == "on_account"], [("on_account",
                                                      "98765432109")])

    def test_in_class_shows_an_info_badge_and_never_alerts(self):
        self.fake.live(sip(sip_uri="18115@dl.example.net"))
        self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(30)
        self.assertEqual(self.state(), IN_CLASS)
        [badge] = self.monitor.findings(1, ROOM_A.name)
        self.assertEqual(badge["severity"], "info")
        self.assertEqual(self.alerter.raised, [])
        self.assertEqual(self.monitor.room_findings(), {})

    def test_waiting_room_badges_at_once_and_alerts_after_the_grace(self):
        self.fake.live(sip(sip_uri="18115@dl.example.net",
                           status="in_waiting_room"))
        self.direct_session(ROOM_A)
        self.tick(3)
        [badge] = self.monitor.findings(1, ROOM_A.name)
        self.assertEqual(badge["title"], TITLES[WAITING_ROOM])
        self.assertEqual(badge["severity"], "warning")
        self.assertIn(ROOM_A.name, self.monitor.room_findings())
        self.assertEqual(self.alerter.raised, [])
        self.tick(6)
        self.assertEqual(self.alerter.raised, [])     # 3 min in, grace is 5
        self.tick(9)
        [alert] = self.alerter.raised
        self.assertEqual(alert["title"], TITLES[WAITING_ROOM])
        self.assertEqual(alert["device_name"], ROOM_A.name)
        self.assertEqual(alert["occurrence_id"], 7)
        self.assertIn("admit", alert["message"])
        self.tick(12)
        self.assertEqual(len(self.alerter.raised), 1)  # once per class

    def test_admitted_resolves_the_alert(self):
        self.fake.live(sip(sip_uri="18115@dl.example.net",
                           status="in_waiting_room"))
        self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(9)
        self.fake.live(sip(sip_uri="18115@dl.example.net"))
        self.tick(12)
        self.assertEqual(self.state(), IN_CLASS)
        [resolved] = self.alerter.resolved
        self.assertEqual(resolved["titles"], (TITLES[WAITING_ROOM],))
        self.assertEqual(resolved["occurrence_id"], 7)

    def test_meeting_not_started_then_host_arrives(self):
        self.fake.idle()
        self.direct_session(ROOM_A)
        self.tick(3)
        self.assertEqual(self.state(), NOT_STARTED)
        self.tick(9)
        self.assertEqual([a["title"] for a in self.alerter.raised],
                         [TITLES[NOT_STARTED]])
        self.fake.live(sip(sip_uri="18115@dl.example.net"))
        self.tick(12)
        self.assertEqual(self.state(), IN_CLASS)
        self.assertEqual(len(self.alerter.resolved), 1)

    def test_live_meeting_without_the_room_is_absent(self):
        self.fake.live()
        self.direct_session(ROOM_A)
        self.tick(3)
        self.assertEqual(self.state(), ABSENT)

    def test_two_rooms_in_one_meeting_cost_one_set_of_reads(self):
        self.fake.live(sip(sip_uri="18115@dl.example.net"),
                       sip(sip_uri="18104@dl.example.net",
                           status="in_waiting_room"))
        self.direct_session(ROOM_A, ROOM_B)
        self.tick(3)
        self.assertEqual(self.state(ROOM_A), IN_CLASS)
        self.assertEqual(self.state(ROOM_B), WAITING_ROOM)
        self.assertEqual([c[0] for c in self.fake.calls],
                         ["on_account", "meeting_live",
                          "live_sip_participants"])

    def test_class_end_resolves_and_forgets(self):
        self.fake.idle()
        session = self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(9)
        session.state = SESSION_DISCONNECTED
        self.tick(12)
        self.assertEqual(self.monitor._legs, {})
        [resolved] = self.alerter.resolved
        self.assertIn("class ended", resolved["why"])

    def test_an_unmatched_room_logs_how_zoom_presents_its_callers(self):
        self.fake.live(sip(name="Zoom Room Connector",
                           sip_uri="crc-1@zoomcrc.com"),
                       sip(name="Another", status="in_waiting_room"))
        self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(6)
        lines = [line for line in self.logs if "no room matched" in line]
        self.assertEqual(len(lines), 1)            # once per class
        self.assertIn("crc-1@zoomcrc.com", lines[0])
        self.assertNotIn("example.org", lines[0])  # nothing else leaks


class ZoomTroubleTests(FarEndTestCase):
    def test_scoped_backoff_does_not_skip_later_meeting_ownership(self):
        from unittest.mock import patch
        self.fake.idle()
        self.fake.idle("98765432109")
        self.direct_session(ROOM_A)
        self.direct_session(ROOM_B, sid=2, destination=PARTNER)
        with patch.object(self.fake, "meeting_live", side_effect=[
                ZoomRateLimited("heavy quota", 60, quota="heavy"), False]):
            self.tick(3)
        self.assertIn(("on_account", "98765432109"), self.fake.calls)

    def test_an_api_error_replaces_old_evidence_with_unknown(self):
        self.fake.idle()
        self.direct_session(ROOM_A)
        self.tick(3)
        self.fake.raise_next = ZoomError("HTTP 500")
        self.tick(6)
        self.assertEqual(self.state(), UNKNOWN)
        self.assertEqual(self.monitor.status()["last_error"], "HTTP 500")

    def test_a_rate_limit_halts_calls_until_the_backoff_ends(self):
        self.fake.idle()
        self.direct_session(ROOM_A)
        self.fake.raise_next = ZoomRateLimited("429", 600)
        self.tick(3)
        calls = len(self.fake.calls)
        self.tick(6)
        self.assertEqual(len(self.fake.calls), calls)
        self.tick(14)
        self.assertEqual(self.state(), NOT_STARTED)


class OwnershipProbeTests(unittest.TestCase):
    """FarEndZoomClient.on_account against canned Zoom answers: a partner
    meeting (OAKMERE, 2026-11-30) must read not ours, never "not started"."""

    def client(self, answers):
        client = FarEndZoomClient("acct", "client", "secret")
        self.asked = []

        def request(method, path, params=None, body=None):
            self.asked.append(path)
            answer = answers[path]
            if isinstance(answer, Exception):
                raise answer
            return answer

        client.request = request
        return client

    MEETING_PATH = f"/meetings/{MEETING}"
    PAST_PATH = f"/past_meetings/{MEETING}/instances"
    NO_SCOPE = ZoomError("GET -> HTTP 400 (code 4711: no scope)",
                         status=400, code=4711)

    def test_a_meeting_zoom_returns_is_ours(self):
        client = self.client({self.MEETING_PATH: {"id": int(MEETING)}})
        self.assertTrue(client.on_account(MEETING))
        self.assertEqual(self.asked, [self.MEETING_PATH])

    def test_a_partner_meeting_is_not_ours_even_if_instances_answer(self):
        client = self.client({
            self.MEETING_PATH: ZoomNotFound("HTTP 404 (code 3001)",
                                            status=404, code=3001),
            self.PAST_PATH: {"meetings": []}})
        with self.assertRaises(ZoomNotFound):
            client.on_account(MEETING)
        self.assertEqual(self.asked, [self.MEETING_PATH])

    def test_without_the_scope_past_instances_cannot_establish_ownership(self):
        client = self.client({
            self.MEETING_PATH: self.NO_SCOPE,
            self.PAST_PATH: {"meetings": [{"uuid": "abc=="}]}})
        with self.assertRaises(ZoomError) as caught:
            client.on_account(MEETING)
        self.assertEqual(caught.exception.code, 4711)
        self.assertEqual(self.asked, [self.MEETING_PATH])

    def test_without_the_scope_no_instances_does_not_mean_account_external(self):
        client = self.client({self.MEETING_PATH: self.NO_SCOPE,
                              self.PAST_PATH: {"meetings": []}})
        with self.assertRaises(ZoomError) as caught:
            client.on_account(MEETING)
        self.assertNotIsInstance(caught.exception, ZoomNotFound)
        self.assertEqual(self.asked, [self.MEETING_PATH])

    def test_a_server_error_is_no_verdict(self):
        client = self.client({self.MEETING_PATH: ZoomError(
            "HTTP 500", status=500)})
        with self.assertRaises(ZoomError) as caught:
            client.on_account(MEETING)
        self.assertNotIsInstance(caught.exception, ZoomNotFound)
        self.assertEqual(self.asked, [self.MEETING_PATH])

    def test_a_rate_limit_passes_through(self):
        client = self.client({self.MEETING_PATH: ZoomRateLimited("429", 60)})
        with self.assertRaises(ZoomRateLimited):
            client.on_account(MEETING)


class AlertOffTests(FarEndTestCase):
    far_end = FarEndConfig(alert_after_min=0)

    def test_zero_minutes_is_the_board_only(self):
        self.fake.idle()
        self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(60)
        self.assertEqual(self.state(), NOT_STARTED)
        self.assertEqual(self.alerter.raised, [])


# -- the rest of the system -----------------------------------------------

class ConfigTests(unittest.TestCase):
    def load(self, tmp, block):
        import json
        import tempfile
        raw = {"devices": [{"name": "R", "school": "S", "ip": "10.0.0.1"}]}
        if block is not None:
            raw["far_end"] = block
        path = Path(tempfile.mkdtemp()) / "c.json"
        path.write_text(json.dumps(raw))
        return load_config(path)

    def test_absent_is_the_defaults(self):
        self.assertEqual(self.load(None, None).far_end, FarEndConfig())

    def test_values_load(self):
        cfg = self.load(None, {"enabled": False, "poll_interval_sec": 60,
                               "first_check_sec": 0, "alert_after_min": 0})
        self.assertEqual(cfg.far_end, FarEndConfig(False, 60, 0, 0))

    def test_a_poll_faster_than_the_floor_is_refused(self):
        with self.assertRaises(ConfigError):
            self.load(None, {"poll_interval_sec": 5})

    def test_a_string_number_is_refused(self):
        with self.assertRaises(ConfigError):
            self.load(None, {"alert_after_min": "5"})

    def test_an_unknown_key_warns(self):
        cfg = self.load(None, {"alert_after_mins": 5})
        self.assertTrue(any("far_end" in w for w in cfg.warnings))


class AlerterTests(unittest.TestCase):
    def test_a_codec_recovery_does_not_resolve_a_far_end_alert(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        config = make_config(devices=[ROOM_A])
        alerter = Alerter(config, lambda _m: None, db=db)
        for title in sorted(FAR_END_TITLES) + ["Device Warning"]:
            alerter.notify(title, "x", device_name=ROOM_A.name)
        alerter.maybe_alert_transition(ROOM_A, STATUS_WARN, STATUS_IN_CALL,
                                       None)
        left = {a["title"] for a in
                db.alerts.active_alerts_for_device(ROOM_A.name)}
        self.assertEqual(left, set(FAR_END_TITLES))


class ServiceWiringTests(unittest.TestCase):
    def test_the_service_builds_the_monitor_and_snapshots_carry_findings(self):
        service = make_service(make_config(devices=[ROOM_A]))
        self.addCleanup(service.db.close)
        self.assertIs(service.orchestrator.far_end, service.far_end_monitor)
        snap = service.snapshot()
        self.assertEqual(snap["devices"][0]["zoom_far_end"], [])
        self.assertEqual(service.orchestrator.sessions_snapshot(), [])


if __name__ == "__main__":
    unittest.main()


class ElapsedClockTests(FarEndTestCase):
    far_end = FarEndConfig(first_check_sec=60)

    def test_first_check_survives_wall_clock_jumps_and_legacy_time_is_unknown(self):
        session = self.direct_session(ROOM_A)
        session.legs[0].connected_at = '2026-11-01T01:30:00'
        self.fake.idle()
        for elapsed, wall in [(0, T0), (59, T0 + timedelta(days=20))]:
            self.mono = elapsed
            self.monitor.tick(wall)
            self.assertEqual(self.fake.calls, [])
        self.mono = self.config.far_end.first_check_sec
        self.monitor.tick(T0 - timedelta(days=20))
        self.assertEqual(self.state(), NOT_STARTED)

    def test_first_check_reads_both_dst_offsets_as_instants(self):
        for start, now in [('2026-03-08T01:59:30-05:00', '2026-03-08T03:00:30-04:00'),
                           ('2026-11-01T01:59:30-04:00', '2026-11-01T01:00:30-05:00')]:
            with self.subTest(start=start):
                self.monitor._connected_since.clear()
                self.monitor._legs.clear()
                self.orch._sessions.clear()
                self.direct_session(ROOM_A, connected=datetime.fromisoformat(start))
                self.fake.idle()
                self.monitor.tick(datetime.fromisoformat(now))
                self.assertEqual(self.state(), NOT_STARTED)

    def test_cadence_and_alert_grace_ignore_wall_clock_jumps(self):
        self.direct_session(ROOM_A)
        self.fake.idle()
        self.tick(1)
        calls = len(self.fake.calls)
        self.mono += 1
        self.monitor.tick(T0 + timedelta(days=100))
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(self.alerter.alerts, [])
        self.mono = 60 + self.config.far_end.alert_after_min * 60
        self.monitor.tick(T0 - timedelta(days=100))
        self.assertGreater(len(self.fake.calls), calls)
        self.assertEqual(len(self.alerter.alerts), 1)

    def test_reconnection_starts_a_new_check_and_alert_grace(self):
        session = self.direct_session(ROOM_A)
        self.fake.idle()
        self.tick(1)
        self.tick(10)
        self.assertEqual(len(self.alerter.alerts), 1)
        calls = len(self.fake.calls)
        session.legs[0].connected_at = (T0 + timedelta(minutes=10)).isoformat()
        self.monitor.tick(T0 + timedelta(minutes=10))
        self.assertEqual(len(self.fake.calls), calls)
        self.assertIsNone(self.state())
        self.tick(11)
        self.assertEqual(len(self.alerter.alerts), 1)
