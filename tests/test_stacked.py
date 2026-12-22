"""The bell guard and the stacked-call detector (sentinel/stacked.py),
driven through the orchestrator."""

import threading
import unittest
from pathlib import Path

from fixtures import leg_named, make_config
from helpers import (CallListCodec, FakeAlerter, FakePexip,
                     NodePexip, SignallingLock, fast_clock)
from sentinel.config import DeviceConfig
from sentinel.constants import STATUS_DOWN, STATUS_IN_CALL
from sentinel.orchestrator import FAILED_LEG_RETRY_SEC
from sentinel.db import DB
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_FAILED,
    LEG_RETRYING,
    Orchestrator,
    SESSION_FAILED,
    SESSION_PARTIAL,
)
from sentinel.pexip import PexipError
from sentinel.stacked import (
    STACKED_BUSY_AT_BELL,
    STACKED_ELSEWHERE,
    STACKED_P2P_AT_BELL,
    STACKED_TWICE,
)
from test_orchestrator import alerts_to_db, open_alerts


class StackedCallTests(unittest.TestCase):
    """A room whose codec holds the class twice, or the class and another
    call at once, is detected, confirmed on a second pass and alerted once
    (#392). Observe-only: nothing is hung up or re-dialled because of it."""

    VMR_60020 = "60020@example.org"

    def _orch(self, devices, pexip, dial_direction="pexip"):
        config = make_config(dial_direction=dial_direction, devices=devices)
        codec = CallListCodec()
        db = DB(Path(":memory:"))
        alerter = FakeAlerter()
        log = []
        sleep_fn, monotonic_fn = fast_clock()
        orch = Orchestrator(config, codec, db, log.append, alerter=alerter,
                            pexip_client=pexip, sleep_fn=sleep_fn,
                            monotonic_fn=monotonic_fn)
        self.addCleanup(db.close)
        return orch, codec, alerter, log

    def _rooms_ab(self, pexip, dial_direction):
        devices = [
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=True),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org", auto_answer=True),
        ]
        return self._orch(devices, pexip, dial_direction=dial_direction)

    def _p2p_class(self, dial_direction="pexip"):
        """A point-to-point class: two studio rooms dialled out of VMR 60020
        by Pexip, or by the codecs themselves."""
        pexip = NodePexip({"60020": "Joint Studio Class"})
        devices = [
            DeviceConfig(name="NTC Studio Room", school="NTC",
                         ip="10.20.161.50", sip_uri="90020@example.org",
                         auto_answer=True),
            DeviceConfig(name="STC Studio Room", school="STC",
                         ip="10.20.161.60", sip_uri="90021@example.org",
                         auto_answer=True),
        ]
        orch, codec, alerter, log = self._orch(devices, pexip,
                                               dial_direction=dial_direction)
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        for room, other in (("NTC Studio Room", "90021@example.org"),
                            ("STC Studio Room", "90020@example.org")):
            # The P2P call placed at 07:57, held once the VMR call was
            # answered at 08:00.
            codec.calls[room] = [("3", f"sip:{other}", "OnHold"),
                                 ("4", "sip:60020@198.51.100.101", "Connected")]
        return orch, codec, pexip, alerter, log, sid

    def _pass(self, orch, sid, n=1):
        for _ in range(n):
            orch.monitor_session(sid, background=False)

    def _stacked(self, alerter):
        return [a for a in alerter.raised
                if a["title"] in (STACKED_TWICE, STACKED_ELSEWHERE)]

    # -- (a)/(b): the codec's own call list ------------------------------

    def test_rooms_in_a_p2p_call_and_in_the_class_are_flagged(self):
        orch, codec, pexip, alerter, log, sid = self._p2p_class()
        session = orch.session(sid)

        self._pass(orch, sid)
        self.assertEqual(self._stacked(alerter), [],
                         "one pass is not enough to page")
        self._pass(orch, sid)

        raised = self._stacked(alerter)
        self.assertEqual(sorted(a["device_name"] for a in raised),
                         ["NTC Studio Room", "STC Studio Room"])
        for alert in raised:
            self.assertEqual(alert["title"], STACKED_ELSEWHERE)
            self.assertEqual(alert["severity"], "critical")
            self.assertEqual(alert["occurrence_id"], 29)
        ntc = next(a for a in raised if a["device_name"] == "NTC Studio Room")
        # Both calls named, with their CallIds.
        self.assertIn("sip:90021@example.org (call 3, OnHold)",
                      ntc["message"])
        self.assertIn("sip:60020@198.51.100.101 (call 4, Connected)",
                      ntc["message"])
        leg = leg_named(session, "NTC Studio Room")
        self.assertIn("holds 2 live calls", leg.stacked_call)

        # Observe-only: nothing hung up, nothing dialled, legs untouched.
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.participant_disconnects, [])
        self.assertEqual(len(pexip.dialouts), 2)
        self.assertTrue(all(leg.state == LEG_CONNECTED for leg in session.legs))

        # Once per room per title for the life of the class.
        self._pass(orch, sid, 3)
        self.assertEqual(len(self._stacked(alerter)), 2)

    def test_the_finding_is_recorded_in_the_call_log(self):
        orch, _codec, _pexip, _alerter, _log, sid = self._p2p_class()
        self._pass(orch, sid, 2)
        events = [e for e in orch.db.fleet.device_events("NTC Studio Room")
                  if e[1] == "stacked_call"]
        self.assertEqual(len(events), 1)
        self.assertIn("sip:90021@example.org", events[0][-1])

    def test_a_room_holding_the_class_twice_is_in_the_call_twice(self):
        orch, codec, alerter, _log = self._rooms_ab(None, "codec")
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               occurrence_id=7, background=False)
        codec.calls["Room A"] = [("1", "12345@example.org", "Connected"),
                                 ("2", "sip:12345@198.51.100.101", "OnHold")]
        self._pass(orch, sid, 2)

        raised = self._stacked(alerter)
        self.assertEqual([(a["title"], a["device_name"]) for a in raised],
                         [(STACKED_TWICE, "Room A")])
        # _leg_has_dropped's read is reused: one codec fetch per pass.
        before = codec.fetches["Room A"]
        self._pass(orch, sid)
        self.assertEqual(codec.fetches["Room A"], before + 1)

    def test_a_pexip_dialled_room_costs_one_codec_fetch_per_pass(self):
        orch, codec, _pexip, _alerter, _log, sid = self._p2p_class()
        before = dict(codec.fetches)
        self._pass(orch, sid)
        self.assertEqual(codec.fetches["NTC Studio Room"],
                         before.get("NTC Studio Room", 0) + 1)

    # -- a held class call is not a drop (#436) --------------------------

    def _p2p_class_codec_read(self):
        """The joint-class rooms with the codec as the only witness: dialled by the
        codecs, so no Pexip participant id settles _leg_has_dropped first."""
        orch, codec, pexip, alerter, log, sid = self._p2p_class(
            dial_direction="codec")
        self.assertEqual(len(codec.dialed), 2)
        return orch, codec, pexip, alerter, log, sid

    def test_a_class_call_on_hold_behind_a_p2p_call_is_not_a_drop(self):
        """TC7 without MultiSite: the P2P call answered after the class
        puts the VMR call OnHold. Still in the class; the stacked alert is
        the only signal."""
        orch, codec, _pexip, alerter, _log, sid = self._p2p_class_codec_read()
        session = orch.session(sid)
        for room, other in (("NTC Studio Room", "90021@example.org"),
                            ("STC Studio Room", "90020@example.org")):
            codec.calls[room] = [("4", "sip:60020@198.51.100.101", "OnHold"),
                                 ("5", f"sip:{other}", "Connected")]

        self._pass(orch, sid, 2)

        self.assertEqual(len(codec.dialed), 2, "no re-dial")
        self.assertTrue(all(leg.state == LEG_CONNECTED for leg in session.legs))
        for room in ("NTC Studio Room", "STC Studio Room"):
            self.assertEqual([e for e in orch.db.fleet.device_events(room)
                              if e[1] == "mid_call_drop"], [])
        raised = self._stacked(alerter)
        self.assertEqual(sorted((a["title"], a["device_name"])
                                for a in raised),
                         [(STACKED_ELSEWHERE, "NTC Studio Room"),
                          (STACKED_ELSEWHERE, "STC Studio Room")])
        self.assertIn("sip:60020@198.51.100.101 (call 4, OnHold)",
                      raised[0]["message"])

    def test_a_class_call_disconnecting_is_still_a_drop(self):
        orch, codec, _pexip, _alerter, _log, sid = self._p2p_class_codec_read()
        codec.calls["NTC Studio Room"] = [
            ("4", "sip:60020@198.51.100.101", "Disconnecting")]

        self._pass(orch, sid)

        self.assertEqual(len([e for e in orch.db.fleet.device_events("NTC Studio Room")
                              if e[1] == "mid_call_drop"]), 1)
        self.assertEqual(codec.dialed[2:],
                         [("NTC Studio Room", self.VMR_60020)])

    def test_the_class_held_and_connected_at_once_is_not_a_drop(self):
        """Two calls match the class, the first listed OnHold: the
        Connected one after it is not hidden by first-match."""
        orch, codec, _pexip, _alerter, _log, sid = self._p2p_class_codec_read()
        codec.calls["NTC Studio Room"] = [
            ("4", "sip:60020@198.51.100.101", "OnHold"),
            ("6", "sip:60020@198.51.100.101", "Connected")]

        self._pass(orch, sid, 2)

        self.assertEqual(len(codec.dialed), 2, "no re-dial")
        self.assertEqual(leg_named(orch.session(sid), "NTC Studio Room").state,
                         LEG_CONNECTED)
        self.assertEqual([e for e in orch.db.fleet.device_events("NTC Studio Room")
                          if e[1] == "mid_call_drop"], [])

    # -- false-positive guards --------------------------------------------

    def _plain_class(self):
        """Two rooms dialled out of one VMR: every participant shares the
        VMR's alias as source_alias and the node's address."""
        pexip = NodePexip({"12345": "Ecology"})
        orch, codec, alerter, _log = self._rooms_ab(pexip, "pexip")
        sid = orch.connect_now(["Room A", "Room B"], "12345@example.org",
                               occurrence_id=4, background=False)
        for room in ("Room A", "Room B"):
            codec.calls[room] = [("1", "sip:12345@198.51.100.101", "Connected")]
        return orch, codec, pexip, alerter, sid

    def test_a_normal_class_presenting_content_is_not_flagged(self):
        # Content rides the room's one Call node and its one participant.
        orch, _codec, pexip, alerter, sid = self._plain_class()
        self.assertEqual({r["source_alias"] for r in pexip.rows}, {"12345"})
        self.assertEqual({r["remote_address"] for r in pexip.rows},
                         {"198.51.100.101"})

        self._pass(orch, sid, 4)
        self.assertEqual(self._stacked(alerter), [])
        self.assertTrue(all(leg.stacked_call is None
                            for leg in orch.session(sid).legs))

    def test_a_second_call_still_ringing_or_leaving_is_not_live(self):
        orch, codec, _pexip, alerter, sid = self._plain_class()
        codec.calls["Room A"] += [("2", "sip:90021@example.org", "Ringing")]
        codec.calls["Room B"] = [("1", "sip:12345@198.51.100.101",
                                  "Disconnecting"),
                                 ("2", "sip:12345@198.51.100.101", "Connected")]
        self._pass(orch, sid, 3)
        self.assertEqual(self._stacked(alerter), [])

    def test_one_live_call_that_does_not_match_is_not_a_foreign_call(self):
        # A remote string shaped unlike the destination is the drop path's
        # question, not a second call.
        orch, codec, _pexip, alerter, sid = self._plain_class()
        codec.calls["Room A"] = [("1", "Ecology VMR", "Connected")]
        self._pass(orch, sid, 3)
        self.assertEqual(self._stacked(alerter), [])

    def test_a_redial_overlap_on_one_pass_does_not_alert(self):
        orch, codec, pexip, alerter, sid = self._plain_class()
        # The old participant lingers for a pass while the new one is live,
        # and the codec still lists the old call alongside the new one.
        pexip.add("pex-old", "Ecology", "out", "18101@example.org",
                  source="12345")
        codec.calls["Room A"] = [("1", "sip:12345@198.51.100.101", "Connected"),
                                 ("2", "sip:12345@198.51.100.101", "Connected")]
        self._pass(orch, sid)
        pexip.remove("pex-old")
        codec.calls["Room A"] = [("2", "sip:12345@198.51.100.101", "Connected")]
        self._pass(orch, sid, 2)

        self.assertEqual(self._stacked(alerter), [])
        self.assertIsNone(leg_named(orch.session(sid), "Room A").stacked_call)

    def test_a_leg_that_drops_between_passes_starts_the_count_again(self):
        orch, codec, pexip, alerter, sid = self._plain_class()
        leg = leg_named(orch.session(sid), "Room A")
        codec.calls["Room A"] += [("2", "sip:54321@198.51.100.101", "OnHold")]
        self._pass(orch, sid)                   # first sighting
        # Its participant goes: the pass reads a drop and dials the room
        # back in, so it reads no stack for it this time.
        pexip.remove(leg.pexip_participant_id)
        self._pass(orch, sid)
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(self._stacked(alerter), [])
        self._pass(orch, sid)                   # a first sighting again
        self.assertEqual(self._stacked(alerter), [])
        self._pass(orch, sid)
        self.assertEqual(len(self._stacked(alerter)), 1)

    # -- the alert follows the finding, not the room's health (#439) --------

    CLASS_VMR_CALL = ("4", "sip:60020@198.51.100.101", "Connected")

    def test_a_stacked_alert_survives_the_rooms_down_to_in_call_transition(self):
        orch, _codec, _pexip, _fake, _log, sid = self._p2p_class()
        alerter = alerts_to_db(orch)
        self._pass(orch, sid, 2)
        both = ["NTC Studio Room", "STC Studio Room"]
        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE), both)

        # The poller loses NTC for a poll and gets it back, both calls up.
        ntc = orch.config.devices[0]
        alerter.maybe_alert_transition(ntc, STATUS_IN_CALL, STATUS_DOWN, None)
        alerter.maybe_alert_transition(ntc, STATUS_DOWN, STATUS_IN_CALL, None)

        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE), both)
        # Its other alerts still auto-resolve as they always did.
        self.assertEqual([(a["title"], a["device_name"], a["resolved_how"])
                          for a in orch.db.alerts.recent_resolved_alerts()],
                         [("Device DOWN", "NTC Studio Room", "recovered")])

    def test_a_stacked_alert_resolves_when_the_finding_clears(self):
        orch, codec, _pexip, _fake, _log, sid = self._p2p_class()
        alerts_to_db(orch)
        self._pass(orch, sid, 2)

        # NTC's P2P call is hung up; STC's side has not caught up yet.
        codec.calls["NTC Studio Room"] = [self.CLASS_VMR_CALL]
        self._pass(orch, sid)

        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE),
                         ["STC Studio Room"])
        [row] = orch.db.alerts.recent_resolved_alerts()
        self.assertEqual((row["title"], row["device_name"],
                          row["occurrence_id"], row["resolved_how"]),
                         (STACKED_ELSEWHERE, "NTC Studio Room", 29, "recovered"))

        # Still one alert per room per class: a flag that comes back later
        # in the class is badged, not paged again.
        codec.calls["NTC Studio Room"] = [("5", "sip:90021@example.org",
                                         "OnHold"), self.CLASS_VMR_CALL]
        self._pass(orch, sid, 2)
        self.assertIsNotNone(
            leg_named(orch.session(sid), "NTC Studio Room").stacked_call)
        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE),
                         ["STC Studio Room"])

    def test_an_unknown_reading_resolves_nothing(self):
        # #390's lesson: a codec that cannot be read is not "gone".
        orch, codec, _pexip, fake, _log, sid = self._p2p_class()
        self._pass(orch, sid, 2)
        flagged = leg_named(orch.session(sid), "NTC Studio Room").stacked_call
        codec.unreachable = {"NTC Studio Room", "STC Studio Room"}
        self._pass(orch, sid, 2)
        self.assertEqual(
            leg_named(orch.session(sid), "NTC Studio Room").stacked_call, flagged)
        self.assertEqual(fake.resolved, [])
        self.assertEqual(
            [e for e in orch.db.fleet.device_events("NTC Studio Room")
             if e[1] == "stacked_call_clear"], [])

    def test_the_class_ending_resolves_its_stacked_alerts(self):
        orch, _codec, _pexip, _fake, _log, sid = self._p2p_class()
        alerts_to_db(orch)
        self._pass(orch, sid, 2)
        orch.teardown(sid)
        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE), [])
        self.assertEqual(
            sorted(a["device_name"] for a in orch.db.alerts.recent_resolved_alerts()
                   if a["title"] == STACKED_ELSEWHERE),
            ["NTC Studio Room", "STC Studio Room"])

    def test_rooms_with_a_live_leg_are_listed_for_the_poller(self):
        orch, _codec, _pexip, _alerter, sid = self._plain_class()
        self.assertEqual(orch.live_session_rooms(), {"Room A", "Room B"})
        orch.teardown(sid)
        self.assertEqual(orch.live_session_rooms(), set())


class BellGuardTests(unittest.TestCase):
    """Before the start sequence dials a room the poller last saw in a call,
    one codec read decides (#392): a call with the class is adopted, a call
    with another room of the class holds the room out of the VMR, anything
    else is dialled as today with a warning. "Cannot tell" always dials."""

    VMR_60020 = "60020@example.org"
    VMR_60009 = "60009@example.org"
    ZOOM = "91234567802@zoomcrc.com"
    NTC = DeviceConfig(name="NTC Studio Room", school="NTC",
                        ip="10.20.161.50", sip_uri="90020@example.org",
                        auto_answer=True)
    STC = DeviceConfig(name="STC Studio Room", school="STC",
                        ip="10.20.32.56", sip_uri="90021@example.org",
                        auto_answer=True)
    RIVERBEND = DeviceConfig(name="Riverbend CSD Room 1", school="Riverbend",
                           ip="198.51.100.119", sip_uri="18103@example.org",
                           auto_answer=True)
    MAPLECREST = DeviceConfig(name="Maplecrest-Fieldcrest DL Room", school="Maplecrest",
                          ip="198.51.100.120", sip_uri="18107@example.org",
                          auto_answer=True)

    def setUp(self):
        self.fleet = {}

    def _orch(self, devices, pexip, dial_direction="pexip"):
        config = make_config(dial_direction=dial_direction,
                             devices=devices)
        codec = CallListCodec()
        db = DB(Path(":memory:"))
        alerter = FakeAlerter()
        self.log = []
        sleep_fn, monotonic_fn = fast_clock()
        orch = Orchestrator(config, codec, db, self.log.append,
                            alerter=alerter, pexip_client=pexip,
                            sleep_fn=sleep_fn, monotonic_fn=monotonic_fn,
                            fleet_fn=lambda: dict(self.fleet))
        self.addCleanup(db.close)
        return orch, codec, alerter

    def _in_call(self, name, far_end):
        self.fleet[name] = {"status": "IN_CALL",
                            "call_info": {"far_end": far_end}}

    def _idle(self, name):
        self.fleet[name] = {"status": "OK", "call_info": None}

    def _p2p_class(self):
        """Two studio rooms in a point-to-point call with each other, as the
        poller saw it, when their class dials VMR 60020. A third room of the
        class is idle."""
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, alerter = self._orch(
            [self.NTC, self.STC, self.RIVERBEND], pexip)
        self._in_call("NTC Studio Room", "STC Studio Room")
        self._in_call("STC Studio Room", "NTC Studio Room")
        self._idle("Riverbend CSD Room 1")
        codec.calls["NTC Studio Room"] = [("3", "sip:90021@example.org",
                                         "Connected")]
        codec.calls["STC Studio Room"] = [("3", "sip:90020@example.org",
                                         "Connected")]
        return orch, codec, pexip, alerter

    def _connect_p2p_class(self, orch):
        return orch.connect_now(
            ["NTC Studio Room", "STC Studio Room", "Riverbend CSD Room 1"],
            self.VMR_60020, occurrence_id=29, background=False)

    @staticmethod
    def _titled(alerter, title):
        return [a for a in alerter.raised if a["title"] == title]

    # -- idle rooms cost nothing ------------------------------------------

    def test_a_room_the_poller_sees_idle_is_dialled_without_a_codec_read(self):
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, alerter = self._orch([self.NTC, self.STC], pexip)
        self._idle("NTC Studio Room")     # and STC not polled yet: no row
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        self.assertEqual(codec.fetches, {})
        self.assertEqual(sorted(d for _a, d in pexip.dialouts),
                         ["90020@example.org", "90021@example.org"])
        self.assertTrue(all(leg.state == LEG_CONNECTED
                            for leg in orch.session(sid).legs))
        self.assertEqual(alerter.raised, [])

    # -- (1) already in the class: adopted -------------------------------

    def test_a_room_already_in_the_class_at_the_bell_is_adopted(self):
        # 2026-09-28, French 3: Maplecrest had dialled into VMR 60009 itself
        # before the bell; the Zoom CRC site is dialled as usual.
        pexip = NodePexip({"60009": "French 3"})
        orch, codec, alerter = self._orch([self.MAPLECREST], pexip)
        self._in_call("Maplecrest-Fieldcrest DL Room", "60009@198.51.100.101")
        codec.calls["Maplecrest-Fieldcrest DL Room"] = [
            ("2", "sip:60009@198.51.100.101", "Connected")]
        pexip.add("pex-maplecrest", "French 3", "in", "18107@example.org",
                  source="60009")

        sid = orch.connect_now(
            ["Maplecrest-Fieldcrest DL Room"], self.VMR_60009, occurrence_id=928,
            background=False,
            external_sites=[{"site": "Zoom - French 3",
                             "destination": self.ZOOM}])

        self.assertEqual(pexip.dialouts, [("60009", self.ZOOM)])
        leg = leg_named(orch.session(sid), "Maplecrest-Fieldcrest DL Room")
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-maplecrest")
        self.assertTrue(leg.pexip_verified)
        self.assertIsNone(leg.codec_call_id)
        self.assertEqual(leg.attempts, 0)
        self.assertEqual(alerter.raised, [])
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.participant_disconnects, [])
        events = [e for e in orch.db.fleet.device_events("Maplecrest-Fieldcrest DL Room")
                  if e[1] == "dialout_ok"]
        self.assertEqual(len(events), 1)
        self.assertIn("adopted", events[0][-1])

        # Adopted by participant id: the monitor sees it live, rings nothing.
        orch.monitor_session(sid, background=False)
        self.assertEqual(pexip.dialouts, [("60009", self.ZOOM)])
        self.assertEqual(leg.state, LEG_CONNECTED)

    def test_a_codec_dialled_room_already_in_the_class_is_adopted(self):
        orch, codec, alerter = self._orch([self.MAPLECREST], None,
                                          dial_direction="codec")
        self._in_call("Maplecrest-Fieldcrest DL Room", "60009@example.org")
        codec.calls["Maplecrest-Fieldcrest DL Room"] = [
            ("7", "60009@example.org", "Connected")]
        sid = orch.connect_now(["Maplecrest-Fieldcrest DL Room"], self.VMR_60009,
                               occurrence_id=928, background=False)
        leg = leg_named(orch.session(sid), "Maplecrest-Fieldcrest DL Room")
        self.assertEqual(codec.dialed, [])
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.codec_call_id, "7")
        self.assertEqual(alerter.raised, [])
        self.assertTrue(any(e[1] == "dial_ok" and "adopted" in e[-1]
                            for e in orch.db.fleet.device_events(
                                "Maplecrest-Fieldcrest DL Room")))

    def test_a_pexip_lookup_that_raises_holds_the_room_rather_than_dial(self):
        # #424's rule: "cannot tell" is not "absent". The codec says the
        # room is in the class, so it is not rung again either.
        pexip = NodePexip({"60009": "French 3"})
        orch, codec, alerter = self._orch([self.MAPLECREST], pexip)
        self._in_call("Maplecrest-Fieldcrest DL Room", "60009@198.51.100.101")
        codec.calls["Maplecrest-Fieldcrest DL Room"] = [
            ("2", "sip:60009@198.51.100.101", "Connected")]
        pexip.fail.add("class")
        sid = orch.connect_now(["Maplecrest-Fieldcrest DL Room"], self.VMR_60009,
                               occurrence_id=928, background=False)
        leg = leg_named(orch.session(sid), "Maplecrest-Fieldcrest DL Room")
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg.state, LEG_RETRYING)
        self.assertIn("re-dial held", leg.error)
        self.assertNotIn("Call Failed", alerter.titles())

    # -- (2) point-to-point with another room of the class: held ---------

    def test_rooms_in_a_p2p_call_are_held_and_the_rest_of_the_class_dials(self):
        orch, codec, pexip, alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        session = orch.session(sid)

        # Riverbend dialled normally; neither P2P room rung.
        self.assertEqual(pexip.dialouts, [("60020", "18103@example.org")])
        self.assertEqual(leg_named(session, "Riverbend CSD Room 1").state,
                         LEG_CONNECTED)
        self.assertEqual(session.state, SESSION_PARTIAL)
        for room, other in (("NTC Studio Room", "STC Studio Room"),
                            ("STC Studio Room", "NTC Studio Room")):
            leg = leg_named(session, room)
            self.assertEqual(leg.state, LEG_RETRYING)
            self.assertEqual(
                leg.error, f"held: in a point-to-point call with {other}")
            self.assertEqual((leg.attempts, leg.redials), (0, 0))

        self.assertNotIn("Call Failed", alerter.titles())
        held = self._titled(alerter, STACKED_P2P_AT_BELL)
        self.assertEqual(sorted(a["device_name"] for a in held),
                         ["NTC Studio Room", "STC Studio Room"])
        ntc = next(a for a in held if a["device_name"] == "NTC Studio Room")
        self.assertEqual(ntc["severity"], "warning")
        self.assertEqual(ntc["occurrence_id"], 29)
        self.assertIn("STC Studio Room", ntc["message"])
        self.assertIn("sip:90021@example.org (call 3, Connected)",
                      ntc["message"])
        self.assertIn("did not dial", ntc["message"])
        self.assertIn("not hung anything up", ntc["message"])
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.participant_disconnects, [])

        # While the P2P call lasts, every monitor retry holds: no dial, no
        # re-dial spent, no second alert.
        for _ in range(3):
            orch.sleep(FAILED_LEG_RETRY_SEC)
            orch.monitor_session(sid, background=False)
        self.assertEqual(len(pexip.dialouts), 1)
        self.assertEqual([leg_named(session, r).redials for r in
                          ("NTC Studio Room", "STC Studio Room")], [0, 0])
        self.assertEqual(len(self._titled(alerter, STACKED_P2P_AT_BELL)), 2)

        # The P2P call ends. The poller has not caught up (still IN_CALL),
        # but the codec read shows no call, so the next retry dials them in.
        codec.calls["NTC Studio Room"] = []
        codec.calls["STC Studio Room"] = []
        orch.sleep(FAILED_LEG_RETRY_SEC)
        result = orch.monitor_session(sid, background=False)
        self.assertEqual(sorted(result["recovered"]),
                         ["NTC Studio Room", "STC Studio Room"])
        self.assertEqual(sorted(d for _a, d in pexip.dialouts[1:]),
                         ["90020@example.org", "90021@example.org"])
        self.assertTrue(all(leg.state == LEG_CONNECTED for leg in session.legs))
        self.assertNotIn("Call Failed", alerter.titles())

    def test_a_hold_is_recorded_in_the_call_log(self):
        orch, _codec, _pexip, _alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        # Retries that find it still held add nothing to the log.
        for _ in range(2):
            orch.sleep(FAILED_LEG_RETRY_SEC)
            orch.monitor_session(sid, background=False)
        events = [e for e in orch.db.fleet.device_events("NTC Studio Room")
                  if e[1] == "dial_held"]
        self.assertEqual(len(events), 1)
        self.assertIn("sip:90021@example.org", events[0][-1])

    def test_the_board_redial_overrides_a_hold(self):
        orch, _codec, pexip, _alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        orch.redial_leg(sid, "NTC Studio Room", background=False)
        self.assertIn(("60020", "90020@example.org"), pexip.dialouts)
        self.assertEqual(leg_named(orch.session(sid), "NTC Studio Room").state,
                         LEG_CONNECTED)

    # -- the held room on the board ----------------------------------------

    def _held_payload(self, orch, sid, room):
        [session] = [s for s in orch.sessions_snapshot() if s["id"] == sid]
        return next(leg for leg in session["legs"]
                    if leg["device_name"] == room)["stacked_calls"]

    def test_a_held_room_shows_its_p2p_call_on_the_board(self):
        orch, _codec, _pexip, _alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        [finding] = self._held_payload(orch, sid, "NTC Studio Room")
        self.assertEqual(finding["title"], STACKED_P2P_AT_BELL)
        self.assertEqual(finding["severity"], "warning")
        self.assertIn("STC Studio Room", finding["detail"])
        self.assertIn("sip:90021@example.org (call 3, Connected)",
                      finding["detail"])
        self.assertEqual(self._held_payload(orch, sid, "Riverbend CSD Room 1"),
                         [])

    def test_a_held_rooms_p2p_call_is_not_shown_once_it_is_redialled(self):
        orch, codec, _pexip, _alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        orch.redial_leg(sid, "NTC Studio Room", background=False)
        self.assertEqual(self._held_payload(orch, sid, "NTC Studio Room"), [])
        self.assertEqual(codec.disconnected, [])

    def test_a_p2p_call_held_on_the_codec_still_counts(self):
        # A codec-dialled class, the other room reached by its bare alias.
        orch, codec, alerter = self._orch([self.NTC, self.STC], None,
                                          dial_direction="codec")
        self._in_call("NTC Studio Room", "90021")
        codec.calls["NTC Studio Room"] = [("3", "90021", "OnHold")]
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        self.assertEqual(codec.dialed, [("STC Studio Room", self.VMR_60020)])
        self.assertEqual(leg_named(orch.session(sid), "NTC Studio Room").state,
                         LEG_RETRYING)
        self.assertEqual(len(self._titled(alerter, STACKED_P2P_AT_BELL)), 1)

    def test_a_p2p_call_to_the_other_rooms_ip_host_counts(self):
        # What resolve_far_end reads as "STC Studio Room" on 09-25 may have
        # been user@IP: the host part is STC's address, as a whole.
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, alerter = self._orch([self.NTC, self.STC], pexip)
        self._in_call("NTC Studio Room", "STC Studio Room")
        codec.calls["NTC Studio Room"] = [("3", "sip:90021@10.20.32.56:5060",
                                         "Connected")]
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        self.assertEqual(pexip.dialouts, [("60020", "90021@example.org")])
        self.assertEqual(leg_named(orch.session(sid), "NTC Studio Room").error,
                         "held: in a point-to-point call with STC Studio Room")
        self.assertEqual(len(self._titled(alerter, STACKED_P2P_AT_BELL)), 1)

    def test_a_remote_that_only_looks_like_a_class_room_is_not_p2p(self):
        for remote in ("sip:90021@othercampus.org",   # another domain
                       "sip:14505@example.org",      # another user part
                       "sip:10.20.32.57",             # another address
                       "sip:90021@10.20.32.5",        # a prefix of its IP
                       "sip:90021@10.20.32.560"):     # its IP as a prefix
            with self.subTest(remote=remote):
                pexip = NodePexip({"60020": "Joint Studio Class"})
                orch, codec, alerter = self._orch([self.NTC, self.STC],
                                                  pexip)
                self._in_call("NTC Studio Room", remote)
                codec.calls["NTC Studio Room"] = [("3", remote, "Connected")]
                sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                                       self.VMR_60020, occurrence_id=29,
                                       background=False)
                self.assertIn(("60020", "90020@example.org"), pexip.dialouts)
                self.assertEqual(
                    leg_named(orch.session(sid), "NTC Studio Room").state,
                    LEG_CONNECTED)
                self.assertEqual(self._titled(alerter, STACKED_P2P_AT_BELL),
                                 [])
                [busy] = self._titled(alerter, STACKED_BUSY_AT_BELL)
                self.assertEqual(busy["device_name"], "NTC Studio Room")

    # -- (3) an unrelated call: dialled as today, one warning -------------

    def test_a_room_busy_in_an_unrelated_call_is_dialled_with_a_warning(self):
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, alerter = self._orch([self.NTC, self.STC], pexip)
        self._in_call("NTC Studio Room", "55501@example.org")
        codec.calls["NTC Studio Room"] = [("5", "sip:55501@example.org",
                                         "Connected")]
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        self.assertEqual(len(pexip.dialouts), 2)
        [busy] = alerter.raised
        self.assertEqual(busy["title"], STACKED_BUSY_AT_BELL)
        self.assertEqual(busy["severity"], "warning")
        self.assertIn("sip:55501@example.org (call 5, Connected)",
                      busy["message"])
        self.assertIn("dialling it into the class as usual", busy["message"])
        self.assertIn("not hung anything up", busy["message"])
        self.assertEqual(codec.disconnected, [])
        # Once per room per class, whatever the monitor does next.
        orch.monitor_session(sid, background=False)
        self.assertEqual(len(self._titled(alerter, STACKED_BUSY_AT_BELL)), 1)

    # -- the bell's alerts close on the codec's word, or the class end (#439)

    VMR_CALL = ("4", "sip:60020@198.51.100.101", "Connected")

    def test_a_held_rooms_alert_resolves_once_it_is_in_the_class_only(self):
        orch, codec, _pexip, _fake = self._p2p_class()
        alerter = alerts_to_db(orch)
        sid = self._connect_p2p_class(orch)
        both = ["NTC Studio Room", "STC Studio Room"]
        self.assertEqual(open_alerts(orch, STACKED_P2P_AT_BELL), both)

        # The poller's view coming back says nothing about the P2P call,
        # and nor does a retry that holds the rooms again.
        alerter.maybe_alert_transition(orch.config.devices[0], STATUS_DOWN,
                                       STATUS_IN_CALL, None)
        orch.sleep(FAILED_LEG_RETRY_SEC)
        orch.monitor_session(sid, background=False)
        self.assertEqual(open_alerts(orch, STACKED_P2P_AT_BELL), both)

        # The P2P call ends and the retry dials both in. Connecting is not
        # the sign (a Re-dial connects a room on top of it): the codec's
        # call list on the next pass is.
        codec.calls["NTC Studio Room"] = []
        codec.calls["STC Studio Room"] = []
        orch.sleep(FAILED_LEG_RETRY_SEC)
        orch.monitor_session(sid, background=False)
        self.assertTrue(all(leg.state == LEG_CONNECTED
                            for leg in orch.session(sid).legs))
        self.assertEqual(open_alerts(orch, STACKED_P2P_AT_BELL), both)
        codec.calls["NTC Studio Room"] = [self.VMR_CALL]
        codec.calls["STC Studio Room"] = [self.VMR_CALL]
        orch.monitor_session(sid, background=False)

        self.assertEqual(open_alerts(orch, STACKED_P2P_AT_BELL), [])
        resolved = [a for a in orch.db.alerts.recent_resolved_alerts()
                    if a["title"] == STACKED_P2P_AT_BELL]
        self.assertEqual(sorted((a["device_name"], a["occurrence_id"])
                                for a in resolved),
                         [("NTC Studio Room", 29), ("STC Studio Room", 29)])

    def test_a_room_redialled_onto_its_p2p_call_keeps_its_alert(self):
        orch, codec, _pexip, _fake = self._p2p_class()
        alerts_to_db(orch)
        sid = self._connect_p2p_class(orch)
        orch.redial_leg(sid, "NTC Studio Room", background=False)
        codec.calls["NTC Studio Room"] = [("3", "sip:90021@example.org",
                                         "OnHold"), self.VMR_CALL]
        orch.monitor_session(sid, background=False)
        self.assertIn("NTC Studio Room", open_alerts(orch, STACKED_P2P_AT_BELL))

    def test_a_busy_rooms_alert_resolves_once_its_other_call_ends(self):
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, fake = self._orch([self.NTC, self.STC], pexip)
        busy = ("5", "sip:55501@example.org", "Connected")
        self._in_call("NTC Studio Room", "55501@example.org")
        codec.calls["NTC Studio Room"] = [busy]
        alerts_to_db(orch)
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        self.assertEqual(open_alerts(orch, STACKED_BUSY_AT_BELL),
                         ["NTC Studio Room"])

        # Dialled in on top of it: the monitor's detector takes it up.
        codec.calls["NTC Studio Room"] = [busy[:2] + ("OnHold",),
                                        self.VMR_CALL]
        for _ in range(2):
            orch.monitor_session(sid, background=False)
        self.assertEqual(open_alerts(orch, STACKED_BUSY_AT_BELL),
                         ["NTC Studio Room"])
        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE),
                         ["NTC Studio Room"])

        # A codec that cannot be read is not "in the class only".
        codec.unreachable = {"NTC Studio Room"}
        codec.calls["NTC Studio Room"] = [self.VMR_CALL]
        orch.monitor_session(sid, background=False)
        self.assertEqual(open_alerts(orch, STACKED_BUSY_AT_BELL),
                         ["NTC Studio Room"])

        codec.unreachable = set()
        orch.monitor_session(sid, background=False)
        self.assertEqual(open_alerts(orch, STACKED_BUSY_AT_BELL), [])
        self.assertEqual(open_alerts(orch, STACKED_ELSEWHERE), [])

    def test_the_class_ending_resolves_a_held_rooms_alert(self):
        orch, _codec, _pexip, _fake = self._p2p_class()
        alerts_to_db(orch)
        sid = self._connect_p2p_class(orch)
        orch.teardown(sid)
        self.assertEqual(open_alerts(orch, STACKED_P2P_AT_BELL), [])
        self.assertEqual(len([a for a in orch.db.alerts.recent_resolved_alerts()
                              if a["title"] == STACKED_P2P_AT_BELL]), 2)

    # -- cannot tell: dial --------------------------------------------------

    def test_a_codec_that_cannot_be_read_is_dialled_as_today(self):
        orch, codec, pexip, alerter = self._p2p_class()
        codec.unreachable = {"NTC Studio Room", "STC Studio Room"}
        sid = self._connect_p2p_class(orch)
        self.assertEqual(len(pexip.dialouts), 3)
        self.assertTrue(all(leg.state == LEG_CONNECTED
                            for leg in orch.session(sid).legs))
        self.assertEqual(alerter.raised, [])

    def test_a_poller_view_that_cannot_be_read_is_dialled_as_today(self):
        orch, _codec, pexip, alerter = self._p2p_class()

        def broken():
            raise RuntimeError("fleet view unavailable")
        orch.fleet_fn = broken
        self._connect_p2p_class(orch)
        self.assertEqual(len(pexip.dialouts), 3)
        self.assertEqual(alerter.raised, [])

    # -- a direct-Zoom class -------------------------------------------------

    def test_a_direct_zoom_class_adopts_on_the_zoom_string_and_holds_p2p(self):
        room_a = DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                              sip_uri="18101@example.org")
        room_b = DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                              sip_uri="18102@example.org")
        room_c = DeviceConfig(name="Room C", school="Eastridge",
                              ip="10.0.0.3", sip_uri="11203@example.org")
        orch, codec, alerter = self._orch([room_a, room_b, room_c],
                                          FakePexip(), dial_direction="codec")
        self._in_call("Room A", self.ZOOM)
        self._in_call("Room B", "Room C")
        self._in_call("Room C", "Room B")
        codec.calls["Room A"] = [("4", f"sip:{self.ZOOM}", "Connected")]
        codec.calls["Room B"] = [("6", "sip:11203@example.org", "Connected")]
        codec.calls["Room C"] = [("6", "sip:10.0.0.2", "Connected")]
        sid = orch.connect_now(["Room A", "Room B", "Room C"], self.ZOOM,
                               occurrence_id=31, background=False)
        session = orch.session(sid)
        self.assertTrue(session.is_external)
        self.assertEqual(codec.dialed, [])
        self.assertEqual(leg_named(session, "Room A").state, LEG_CONNECTED)
        self.assertEqual(leg_named(session, "Room A").codec_call_id, "4")
        self.assertEqual(leg_named(session, "Room B").error,
                         "held: in a point-to-point call with Room C")
        self.assertEqual(leg_named(session, "Room C").error,
                         "held: in a point-to-point call with Room B")
        self.assertEqual(sorted(a["device_name"] for a in alerter.raised
                                if a["title"] == STACKED_P2P_AT_BELL),
                         ["Room B", "Room C"])

    # -- teardown never hangs up a held room --------------------------------

    def _p2p_starts_and_the_retry_holds(self, orch, codec, sid):
        """NTC never joined; now it is in a P2P call with STC, and the
        monitor's retry holds it."""
        self._in_call("NTC Studio Room", "STC Studio Room")
        codec.calls["NTC Studio Room"] = [("9", "sip:90021@example.org",
                                         "Connected")]
        orch.monitor_session(sid, background=False)
        leg = leg_named(orch.session(sid), "NTC Studio Room")
        self.assertEqual(leg.error,
                         "held: in a point-to-point call with STC Studio Room")
        self.assertIsNone(leg.codec_call_id)
        self.assertIsNone(leg.pexip_participant_id)

    def test_teardown_does_not_hang_up_a_held_leg_with_a_stale_call_id(self):
        orch, codec, _alerter = self._orch([self.NTC, self.STC], None,
                                           dial_direction="codec")
        dial = codec.dial

        def never_connects(device, number, protocol="Sip"):
            if device.name != "NTC Studio Room":
                return dial(device, number, protocol)
            codec.dialed.append((device.name, number))
            return {"call_id": "1", "conference_id": "7"}
        codec.dial = never_connects
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        leg = leg_named(orch.session(sid), "NTC Studio Room")
        self.assertEqual((leg.state, leg.codec_call_id), (LEG_FAILED, None))
        # Older persisted attempts can still carry their retired CallId;
        # adoption must clear it even though new cleanup retires it now.
        orch._set_leg(leg, leg.state, codec_call_id="1")

        self._p2p_starts_and_the_retry_holds(orch, codec, sid)
        codec.disconnected.clear()
        orch.disconnect(sid, background=False)
        self.assertEqual([d for d in codec.disconnected
                          if d[0] == "NTC Studio Room"], [])
        self.assertEqual(leg.state, LEG_FAILED)

    def test_teardown_does_not_hang_up_a_held_leg_with_a_stale_participant(self):
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, _alerter = self._orch([self.NTC, self.STC], pexip)
        dial_out = pexip.dial_out

        def rings_unanswered(conference, destination, **kw):
            if destination != "90020@example.org":
                return dial_out(conference, destination, **kw)
            FakePexip.dial_out(pexip, conference, destination, **kw)
            pid = f"ringing-{len(pexip.dialouts)}"
            pexip.add(pid, pexip.names[conference], "out", destination,
                      source=conference, connect_time=None)
            return pid
        pexip.dial_out = rings_unanswered
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        leg = leg_named(orch.session(sid), "NTC Studio Room")
        self.assertEqual(leg.state, LEG_FAILED)
        self.assertTrue(leg.pexip_participant_id.startswith("ringing-"))

        self._p2p_starts_and_the_retry_holds(orch, codec, sid)
        codec.disconnected.clear()
        pexip.participant_disconnects.clear()
        orch.disconnect(sid, background=False)
        self.assertEqual([d for d in codec.disconnected
                          if d[0] == "NTC Studio Room"], [])
        self.assertFalse(any(p.startswith("ringing-")
                             for p in pexip.participant_disconnects))

    def test_an_adhoc_class_with_every_room_held_hangs_nothing_up(self):
        # 09-25 as a Connect Now session: both rooms held, so the session
        # fails and is torn down, and the P2P call is left alone.
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, _alerter = self._orch([self.NTC, self.STC], pexip)
        self._in_call("NTC Studio Room", "STC Studio Room")
        self._in_call("STC Studio Room", "NTC Studio Room")
        codec.calls["NTC Studio Room"] = [("3", "sip:90021@example.org",
                                         "Connected")]
        codec.calls["STC Studio Room"] = [("3", "sip:90020@example.org",
                                         "Connected")]
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, background=False)
        self.assertIsNone(orch.session(sid))       # torn down
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.participant_disconnects, [])

    # -- every room held: what the scheduler pages (#437) ---------------------

    def _p2p_pair(self, call_id="3"):
        """Series 29 as it was: NTC and STC the only rooms, in a P2P call
        with each other at the bell. Both held; the session reads failed."""
        pexip = NodePexip({"60020": "Joint Studio Class"})
        orch, codec, _alerter = self._orch([self.NTC, self.STC], pexip)
        self._in_call("NTC Studio Room", "STC Studio Room")
        self._in_call("STC Studio Room", "NTC Studio Room")
        codec.calls["NTC Studio Room"] = [(call_id, "sip:90021@example.org",
                                         "Connected")]
        codec.calls["STC Studio Room"] = [(call_id, "sip:90020@example.org",
                                         "Connected")]
        sid = orch.connect_now(["NTC Studio Room", "STC Studio Room"],
                               self.VMR_60020, occurrence_id=29,
                               background=False)
        self.assertEqual(orch.session_state(sid), SESSION_FAILED)
        return orch, pexip, sid

    def test_a_class_with_every_room_held_for_p2p_says_so(self):
        # With or without a CallId: the hold's drop target needs one,
        # the hold itself does not.
        for call_id in ("3", ""):
            with self.subTest(call_id=call_id):
                orch, pexip, sid = self._p2p_pair(call_id)
                self.assertEqual(pexip.dialouts, [])
                self.assertTrue(orch.all_rooms_held_for_p2p(sid))
        self.assertFalse(orch.all_rooms_held_for_p2p(999))

    def test_a_class_with_a_room_not_held_is_not_all_held(self):
        # Riverbend dialled and connected: partial, and not all held.
        orch, _codec, _pexip, _alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        self.assertEqual(orch.session_state(sid), SESSION_PARTIAL)
        self.assertFalse(orch.all_rooms_held_for_p2p(sid))

    def test_a_board_redial_that_fails_ends_the_hold(self):
        # Re-dial skips the guard, so the hold must end with its own write:
        # a room that then fails to join has failed, not been held.
        orch, pexip, sid = self._p2p_pair()

        def refused(conference, destination, **kw):
            raise PexipError(f"dial-out to {destination} refused")
        pexip.dial_out = refused
        orch.redial_leg(sid, "NTC Studio Room", background=False)
        leg = leg_named(orch.session(sid), "NTC Studio Room")
        self.assertNotEqual(leg.state, LEG_CONNECTED)
        self.assertNotIn("held", leg.error)
        self.assertEqual(orch.session_state(sid), SESSION_FAILED)
        self.assertFalse(orch.all_rooms_held_for_p2p(sid))

    def test_a_direct_external_class_with_every_room_held_is_not_all_held(self):
        # The far end is a site of the class that nobody dialled.
        room_b = DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                              sip_uri="18102@example.org")
        room_c = DeviceConfig(name="Room C", school="Eastridge",
                              ip="10.0.0.3", sip_uri="11203@example.org")
        orch, codec, _alerter = self._orch([room_b, room_c], FakePexip(),
                                           dial_direction="codec")
        self._in_call("Room B", "Room C")
        self._in_call("Room C", "Room B")
        codec.calls["Room B"] = [("6", "sip:11203@example.org", "Connected")]
        codec.calls["Room C"] = [("6", "sip:18102@example.org", "Connected")]
        sid = orch.connect_now(["Room B", "Room C"], self.ZOOM,
                               occurrence_id=31, background=False)
        self.assertEqual(codec.dialed, [])
        self.assertEqual(orch.session_state(sid), SESSION_FAILED)
        self.assertFalse(orch.all_rooms_held_for_p2p(sid))

    # -- threads -------------------------------------------------------------

    def test_two_held_rooms_dial_threads_each_alert_once(self):
        # Both P2P rooms' dial threads are in the guard at the same moment,
        # gated with events: one alert each, neither rung.
        orch, codec, pexip, alerter = self._p2p_class()
        entered = {"NTC Studio Room": threading.Event(),
                   "STC Studio Room": threading.Event()}
        go = threading.Event()
        read = codec.fetch_status_xml

        def gated(device):
            if device.name in entered:
                entered[device.name].set()
                go.wait(5)
            return read(device)
        codec.fetch_status_xml = gated

        orch.connect_now(
            ["NTC Studio Room", "STC Studio Room", "Riverbend CSD Room 1"],
            self.VMR_60020, occurrence_id=29)
        try:
            for event in entered.values():
                self.assertTrue(event.wait(5))
        finally:
            go.set()
            finished = orch.join_workers(5)
        self.assertTrue(finished)
        self.assertEqual(sorted(a["device_name"] for a in
                                self._titled(alerter, STACKED_P2P_AT_BELL)),
                         ["NTC Studio Room", "STC Studio Room"])
        self.assertEqual(pexip.dialouts, [("60020", "18103@example.org")])

    def test_the_alert_dedup_is_checked_and_added_under_one_lock(self):
        # A dial thread and a monitor pass raising the same (room, title):
        # the second waits on the orchestrator lock until the first has
        # added its key, so exactly one alert goes out.
        orch, _codec, _pexip, alerter = self._p2p_class()
        sid = self._connect_p2p_class(orch)
        session = orch.session(sid)
        leg = leg_named(session, "Riverbend CSD Room 1")
        entered, release, queued = (threading.Event(), threading.Event(),
                                    threading.Event())

        class GatedSet(set):
            def __contains__(self, key):
                if not entered.is_set():
                    entered.set()
                    release.wait(5)
                return set.__contains__(self, key)
        orch._stacked._alerted_by_session[session.id] = GatedSet()
        real = orch._lock
        orch._lock = SignallingLock(real, queued)

        def raise_it():
            orch._stacked._alert_stacked_once(session, leg,
                                              STACKED_BUSY_AT_BELL, "m")
        first = threading.Thread(target=raise_it)
        second = threading.Thread(target=raise_it)
        try:
            first.start()
            self.assertTrue(entered.wait(5))
            second.start()
            self.assertTrue(queued.wait(5))
        finally:
            release.set()
            first.join(5)
            second.join(5)
            orch._lock = real
        self.assertEqual(
            [a["device_name"] for a in
             self._titled(alerter, STACKED_BUSY_AT_BELL)],
            ["Riverbend CSD Room 1"])




if __name__ == "__main__":
    unittest.main()
