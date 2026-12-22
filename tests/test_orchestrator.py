"""Orchestrator leg state machine with fake codec/pexip clients.

Sessions run synchronously (background=False) with sleep stubbed out, so
the retry/verify loops execute deterministically.
"""

import json
import socket
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import sentinel.http as http_module
from fixtures import leg_named, make_config
from helpers import (CONNECTED_XML, FakeAlerter, FakeCodec,
                     FakePexip, SignallingLock, fast_clock, restart_orchestrator)
from sentinel.alerter import Alerter
from sentinel.codec import CodecCommandError
from sentinel.config import DeviceConfig, PexipConfig
from sentinel.orchestrator import (
    END_OF_CLASS_NO_REDIAL_SEC,
    VERIFY_RECHECK_ATTEMPTS,
)
from sentinel.db import DB
from sentinel.materialize import Materializer
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_DIALING,
    LEG_DISCONNECTED,
    LEG_FAILED,
    LEG_RETRYING,
    Orchestrator,
    SESSION_ACTIVE,
    SESSION_CONNECTING,
    SESSION_FAILED,
    SESSION_PARTIAL,
)
from sentinel.pexip import PexipClient, PexipError
from sentinel.readiness import compute_suggested_action

def make_orchestrator(pexip=None, alerter=None, auto_answer=False,
                      dial_direction="codec"):
    config = make_config(
        dial_direction=dial_direction,
        devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=auto_answer),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org", auto_answer=auto_answer),
            DeviceConfig(name="Switch", school="Central", ip="10.0.0.3", type="generic"),
        ]
    )
    codec = FakeCodec()
    db = DB(Path(":memory:"))
    log = []
    sleep_fn, monotonic_fn = fast_clock()
    orch = Orchestrator(config, codec, db, log.append, alerter=alerter,
                        pexip_client=pexip, sleep_fn=sleep_fn,
                        monotonic_fn=monotonic_fn)
    return orch, codec, db, log


def alerts_to_db(orch):
    """Swap in a real Alerter writing the orchestrator's DB, in school
    hours, so a #439 test reads the rows the dashboard would."""
    config = make_config(devices=orch.config.devices)
    config.in_school_hours = lambda *a, **kw: True
    orch.alerter = Alerter(config, lambda m: None, db=orch.db)
    return orch.alerter


def open_alerts(orch, title):
    return sorted(a["device_name"] for a in orch.db.alerts.active_alerts()
                  if a["title"] == title)


class MatchingCallTests(unittest.TestCase):
    """A codec call matches the destination on its exact user part: VMR
    aliases are numeric, so one can be a prefix of another."""

    def test_a_shorter_alias_does_not_match_a_longer_one(self):
        parsed = {"calls": [{"remote": "12345@example.org",
                             "status": "Connected"}]}
        self.assertIsNone(Orchestrator._matching_call(parsed, "1234@example.org"))

    def test_exact_alias_still_matches(self):
        parsed = {"calls": [{"remote": "12345@example.org",
                             "status": "Connected"}]}
        call = Orchestrator._matching_call(parsed, "12345@example.org")
        self.assertIsNotNone(call)

    def test_sip_prefix_and_case_are_ignored(self):
        parsed = {"calls": [{"remote": "SIP:12345@Example.org",
                             "status": "Connected"}]}
        call = Orchestrator._matching_call(parsed, "sip:12345@example.org")
        self.assertIsNotNone(call)


class ConnectTests(unittest.TestCase):
    def test_happy_path_all_legs_connected(self):
        orch, codec, db, _ = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        codec.set("Room B")
        sid = orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                               background=False)
        snap = orch.sessions_snapshot()[0]
        self.assertEqual(snap["id"], sid)
        self.assertEqual(snap["state"], SESSION_ACTIVE)
        self.assertTrue(all(leg["state"] == LEG_CONNECTED for leg in snap["legs"]))
        self.assertTrue(all(leg["pexip_verified"] for leg in snap["legs"]))
        self.assertEqual(len(codec.dialed), 2)
        kinds = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dial_ok", kinds)
        db.close()

    def test_school_is_frozen_onto_the_leg_at_dial_time(self):
        # Reporting spec §4.2: reports group by this rather than re-joining
        # today's config, so renaming/moving a room later does not rewrite
        # already-fired history.
        orch, codec, db, _ = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        codec.set("Room B")
        orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                         background=False)
        legs = db.calls.session_legs(1)
        by_device = {leg["device_name"]: leg["school"] for leg in legs}
        self.assertEqual(by_device, {"Room A": "Brookside", "Room B": "Cedarwood"})
        db.close()

    def test_a_codec_dialled_leg_still_has_to_be_found_by_alias(self):
        # The room dialled in, so no participant id ever existed for it —
        # the alias search is unavoidable here and must stay (#145).
        pexip = FakePexip()
        searched = []
        pexip.find_participant = lambda conf, hints: (
            searched.append(hints) or {"id": "pex-found"})
        pexip.get_participant = lambda pid: (_ for _ in ()).throw(
            AssertionError("no id exists for a codec-dialled leg"))

        orch, codec, _, _ = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)

        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertTrue(leg["pexip_verified"])
        self.assertTrue(searched, "alias search should have been used")

    def test_codec_connected_without_pexip_is_unverified(self):
        orch, codec, _, _ = make_orchestrator(pexip=None)
        codec.set("Room A")
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertFalse(leg["pexip_verified"])

    def test_dial_rejected_retries_then_fails(self):
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A", dial_ok=False)
        orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1, background=False)
        snap = orch.sessions_snapshot()[0]
        self.assertEqual(snap["state"], SESSION_FAILED)
        leg = snap["legs"][0]
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertEqual(leg["attempts"], 2)          # DIAL_ATTEMPTS
        self.assertIn("rejected", leg["error"])
        kinds = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dial_fail", kinds)
        db.close()

    def test_dialed_but_never_connected_cleans_up_stray_call(self):
        orch, codec, _, _ = make_orchestrator()
        codec.set("Room A", dial_ok=True, connects=False)
        ringing = (CONNECTED_XML.format(dest="dl-test@example.org")
                   .replace('item="1"', 'item="42"')
                   .replace("<Status>Connected</Status>", "<Status>Connecting</Status>"))
        codec.fetch_status_xml = lambda _device: (ringing.encode(), "https", 10)
        orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1, background=False)
        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertIn("never connected", leg["error"])
        # Stray half-open call was disconnected on each attempt.
        self.assertEqual(len(codec.disconnected), 2)

    def test_partial_when_one_leg_fails(self):
        orch, codec, _, _ = make_orchestrator()
        codec.set("Room A")
        codec.set("Room B", dial_ok=False)
        orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                         background=False)
        snap = orch.sessions_snapshot()[0]
        self.assertEqual(snap["state"], SESSION_PARTIAL)

    def test_live_class_states_counts_classes_not_connect_now_calls(self):
        """The Class Board tab's badge: live scheduled classes only, each
        with its state, and a class leaves the count when it is hung up."""
        orch, codec, _, _ = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        codec.set("Room B", dial_ok=False)
        cls = orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        orch.connect_now(["Room A"], "dl-adhoc@example.org", background=False)
        self.assertEqual(orch.live_class_states(), [SESSION_PARTIAL])
        orch.disconnect(cls, background=False)
        self.assertEqual(orch.live_class_states(), [])

    def test_validation_rejects_bad_input(self):
        orch, codec, _, _ = make_orchestrator()
        with self.assertRaises(ValueError):
            orch.connect_now([], "dest@x")
        with self.assertRaises(ValueError):
            orch.connect_now(["Room A"], "  ")
        with self.assertRaises(ValueError):
            orch.connect_now(["Nope"], "dest@x")
        with self.assertRaises(ValueError):
            orch.connect_now(["Switch"], "dest@x")   # generic, not a codec
        self.assertEqual(codec.dialed, [])            # nothing touched


class DisconnectTests(unittest.TestCase):
    def test_disconnect_tears_down_legs_and_pexip_conference(self):
        pexip = FakePexip()
        orch, codec, db, _ = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        orch.disconnect(sid, background=False)
        # F19: a disconnected session is pruned from memory once it gets
        # here — the call log in the DB is the durable record of it now.
        self.assertIsNone(orch.session(sid))
        self.assertEqual(orch.sessions_snapshot(), [])
        self.assertEqual(db.calls.session_legs(sid)[0]["state"], LEG_DISCONNECTED)
        self.assertEqual(codec.disconnected, [("Room A", "42")])
        self.assertEqual(pexip.conference_disconnects, ["dl-test"])

    def test_bell_hangs_up_a_call_its_codec_reports_on_another_host(self):
        """The connect check matches the dialled user part; the hangup
        check also required the host, so a call verified on another host
        was marked ended but left on air (2.17.2)."""
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A")
        original = codec.fetch_status_xml

        def status(device):
            xml, proto, latency = original(device)
            return (xml.replace(b'item="1"', b'item="42"')
                    .replace(b"@vc.example.org", b"@mcu1.vc.example.org")), proto, latency

        codec.fetch_status_xml = status
        sid = orch.connect_now(["Room A"], "100000008@vc.example.org",
                               background=False, destination_kind="external")
        self.assertEqual(orch.session_state(sid), "active")
        self.assertEqual(orch.teardown(sid), [])
        self.assertEqual(codec.disconnected, [("Room A", "42")])
        db.close()

    def test_disconnect_unknown_session_raises(self):
        orch, _, _, _ = make_orchestrator()
        with self.assertRaises(ValueError):
            orch.disconnect(999)

    def test_sessions_snapshot_is_bounded(self):
        # F19, defense in depth: even before a session disconnects and
        # gets pruned, sessions_snapshot() must not grow without bound —
        # the dashboard only ever needs recent sessions, and the call log
        # in the DB is the durable record of everything else.
        from sentinel.orchestrator import SESSIONS_SNAPSHOT_LIMIT
        orch, codec, _, _ = make_orchestrator()
        codec.set("Room A")
        for _ in range(SESSIONS_SNAPSHOT_LIMIT + 5):
            orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertEqual(len(orch.sessions_snapshot()), SESSIONS_SNAPSHOT_LIMIT)

    def test_disconnect_marks_the_session_closing(self):
        # F6: teardown()/disconnect() must mark the session closing before
        # a concurrent monitor pass could dial anything, so the flag has to
        # be set synchronously as part of the call, not inside the thread.
        # Captured before disconnecting: F19 prunes the session from
        # memory once it fully disconnects, but the Session object
        # itself (and its closing flag) is unaffected by that.
        pexip = FakePexip()
        orch, codec, _, _ = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        session = orch.session(sid)
        orch.disconnect(sid, background=False)
        self.assertTrue(session.closing)

    def test_teardown_runs_synchronously_and_reports_real_failures(self):
        # F1: the scheduler's automatic end-of-class teardown used to call
        # disconnect(), which defaults to background=True and returns before
        # any codec is touched — so a try/except around it could never see
        # a real failure. teardown() runs on the caller's thread and reports
        # the actual leg(s) that did not confirm disconnected.
        pexip = FakePexip()
        orch, codec, _, _ = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        codec.set("Room B")

        def boom(device, call_id=None):
            if device.name == "Room A":
                raise OSError("timed out")
            return True
        codec.disconnect_call = boom

        sid = orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                               background=False)
        failures = orch.teardown(sid)

        self.assertEqual(failures, [("Room A", "disconnect failed: timed out")])
        self.assertTrue(orch.session(sid).closing)

    def test_teardown_reports_no_failures_when_everything_hangs_up(self):
        pexip = FakePexip()
        orch, codec, _, _ = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertEqual(orch.teardown(sid), [])

    def test_teardown_unknown_session_raises(self):
        orch, _, _, _ = make_orchestrator()
        with self.assertRaises(ValueError):
            orch.teardown(999)

    def test_teardown_does_not_mistake_a_stale_dial_error_for_a_teardown_failure(self):
        # A leg that never connected keeps its dial-time error (e.g. "dialed
        # but never connected") on the Leg object forever — teardown must
        # judge success from what its own sweep did, not from that stale
        # text, or every class with one bad room would falsely alert
        # "Auto-Disconnect Failed" even when the sweep hung up cleanly.
        orch, codec, _, _ = make_orchestrator()
        codec.set("Room A", dial_ok=True, connects=False)  # dials, never verifies
        sid = orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1, background=False)
        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertIn("never connected", leg["error"])     # the stale text

        self.assertEqual(orch.teardown(sid), [])

    def test_teardown_closes_a_leg_caught_mid_redial(self):
        # NTC Studio Room, session 11003: the room dropped at the end of the
        # meeting, the re-dial did not connect, and the class ended with the
        # leg still `retrying`. The sweep hung it up but left it `retrying`,
        # so the session never read as over and sat on the dashboard.
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        session = orch.session(sid)
        leg = session.legs[0]
        # Freeze an in-flight recovery at the teardown boundary.
        leg.state = LEG_RETRYING
        leg.disconnected_at = "2026-09-23T10:30:49"
        leg.error = "re-dial did not connect"
        session.state = SESSION_FAILED

        self.assertEqual(orch.teardown(sid), [])

        self.assertIsNone(orch.session(sid))
        self.assertEqual(orch.sessions_snapshot(), [])
        row = db.calls.session_legs(sid)[0]
        self.assertEqual(row["state"], LEG_DISCONNECTED)
        self.assertEqual(row["disconnected_at"], "2026-09-23T10:30:49")
        self.assertIn(("Room A", "42"), codec.disconnected)

    def test_teardown_waits_for_inflight_redial_before_closing_the_session(self):
        # Hold an actual recovery network call open while teardown starts.
        # Both callers and all three dial paths must finish before the sweep
        # can close/prune the session; otherwise their late writes reopen it.
        for caller in ("board", "monitor"):
            for direction in ("codec", "pexip", "external"):
                for phase in ("dial", "verify"):
                    with self.subTest(caller=caller, direction=direction,
                                      phase=phase):
                        pexip = FakePexip()
                        orch, codec, db, _ = make_orchestrator(
                            pexip=pexip, auto_answer=True,
                            dial_direction="pexip" if direction == "pexip" else "codec")
                        codec.set("Room A")
                        sites = ([{"site": "College", "destination": "college@example.org"}]
                                 if direction == "external" else None)
                        sid = orch.connect_now(
                            ["Room A"], "dl-test@example.org", occurrence_id=1,
                            external_sites=sites, background=False)
                        session = orch.session(sid)
                        leg = leg_named(session, "College" if sites else "Room A")
                        leg.state = LEG_RETRYING
                        entered, release = threading.Event(), threading.Event()
                        teardown_started, teardown_done = threading.Event(), threading.Event()
                        failures = []
                        if direction == "codec":
                            client = codec
                            method = "dial" if phase == "dial" else "fetch_status_xml"
                        else:
                            client = pexip
                            method = "dial_out" if phase == "dial" else "get_participant"
                        # A fresh identity distinguishes the late call from
                        # the old one teardown already knew about.
                        dial_client = codec if direction == "codec" else pexip
                        dial_method = "dial" if direction == "codec" else "dial_out"
                        original_dial = getattr(dial_client, dial_method)

                        # B023: these closures read this iteration's locals; every thread
                        # they run on is joined before the iteration ends.
                        def fresh_dial(*args, **kwargs):
                            result = original_dial(*args, **kwargs)  # noqa: B023
                            return ({**result, "call_id": "new-call"}
                                    if direction == "codec" else "new-participant")  # noqa: B023

                        setattr(dial_client, dial_method, fresh_dial)
                        if direction == "codec":
                            original_status = codec.fetch_status_xml

                            def fresh_status(*args, **kwargs):
                                xml, proto, latency = original_status(*args, **kwargs)  # noqa: B023
                                return xml.replace(b'item="42"', b'item="new-call"'), proto, latency

                            codec.fetch_status_xml = fresh_status
                        original = getattr(client, method)

                        def blocked(*args, **kwargs):
                            entered.set()  # noqa: B023
                            if not release.wait(5):  # noqa: B023
                                raise RuntimeError("test did not release recovery")
                            return original(*args, **kwargs)  # noqa: B023

                        setattr(client, method, blocked)
                        begin = orch._begin_teardown

                        def begin_teardown(session_id):
                            result = begin(session_id)  # noqa: B023
                            teardown_started.set()  # noqa: B023
                            return result

                        orch._begin_teardown = begin_teardown

                        def teardown():
                            try:
                                failures.extend(orch.teardown(sid))  # noqa: B023
                            finally:
                                teardown_done.set()  # noqa: B023

                        recover = threading.Thread(target=(
                            lambda: orch.redial_leg(sid, leg.device_name, background=False))  # noqa: B023
                            if caller == "board" else (
                            lambda: orch.monitor_session(sid, background=False)))  # noqa: B023
                        ending = threading.Thread(target=teardown)
                        recover.start()
                        try:
                            self.assertTrue(entered.wait(5))
                            ending.start()
                            self.assertTrue(teardown_started.wait(5))
                            self.assertFalse(teardown_done.wait(0.05),
                                             "teardown finished while recovery could still dial/write")
                        finally:
                            release.set()
                            recover.join(5)
                            if ending.ident is not None:
                                ending.join(5)
                        self.assertFalse(recover.is_alive())
                        self.assertFalse(ending.is_alive())
                        self.assertEqual(failures, [])
                        self.assertIsNone(orch.session(sid))
                        self.assertEqual(leg.state, LEG_DISCONNECTED)
                        self.assertEqual(db.calls.session_for_occurrence(1)["state"], "disconnected")
                        self.assertTrue(all(row["state"] == LEG_DISCONNECTED
                                            for row in db.calls.session_legs(sid)))
                        if direction == "codec":
                            self.assertIn(("Room A", "new-call"), codec.disconnected)
                        elif direction == "pexip":
                            self.assertIn("new-participant", pexip.participant_disconnects)
                        self.assertEqual(pexip.conference_disconnects, [session.conference])
                        db.close()

    def test_queued_recovery_leaves_teardown_outcome_untouched(self):
        for hangup_fails in (False, True):
            with self.subTest(hangup_fails=hangup_fails):
                orch, codec, db, _ = make_orchestrator(pexip=FakePexip())
                codec.set("Room A")
                sid = orch.connect_now(["Room A"], "dl-test@example.org",
                                       occurrence_id=1, background=False)
                session = orch.session(sid)
                leg = session.legs[0]
                leg.redials = 2
                leg.recovery_exhausted = True
                queued = []
                orch._spawn = lambda target, name, args=(): queued.append((target, args))  # noqa: B023
                orch.monitor_session(sid)
                orch.redial_leg(sid, "Room A", direction="pexip")
                if hangup_fails:
                    def fail(*args):
                        raise OSError("hangup unavailable")
                    codec.disconnect_call = fail
                failures = orch.teardown(sid)
                self.assertEqual(bool(failures), hangup_fails)
                before = db.calls.session_legs(sid)
                state = session.state
                for target, args in queued:
                    target(*args)
                self.assertEqual(db.calls.session_legs(sid), before)
                self.assertEqual(session.state, state)
                self.assertEqual(leg.redials, 2)
                self.assertTrue(leg.recovery_exhausted)
                self.assertEqual(leg.dial_direction, "codec")
                self.assertEqual(len(codec.dialed), 1)
                db.close()

    def test_teardown_closes_a_leg_that_never_placed_a_call(self):
        # A re-dial whose Dial raised leaves the leg `retrying` with no
        # CallId to sweep; it must still close, as failed — it was never in.
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        session = orch.session(sid)
        leg = session.legs[0]
        # The network call has not returned a call identity yet.
        leg.state = LEG_RETRYING
        leg.codec_call_id = None
        leg.connected_at = None
        leg.error = "re-dial failed: timed out"
        session.state = SESSION_FAILED

        self.assertEqual(orch.teardown(sid), [])

        self.assertIsNone(orch.session(sid))
        row = db.calls.session_legs(sid)[0]
        self.assertEqual(row["state"], LEG_FAILED)
        self.assertEqual(row["last_error"], "re-dial failed: timed out")

    def test_teardown_keeps_the_captured_room_after_it_leaves_current_config(self):
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        session = orch.session(sid)
        session.legs[0].state = LEG_RETRYING
        session.state = SESSION_FAILED
        orch.config.devices = [d for d in orch.config.devices
                               if d.name != "Room A"]

        self.assertEqual(orch.teardown(sid), [])
        self.assertIsNone(orch.session_state(sid))
        self.assertEqual(db.calls.session_legs(sid)[0]["state"], LEG_DISCONNECTED)
        self.assertEqual(codec.disconnected, [("Room A", "42")])

    def test_force_disconnect_without_owned_identity_requires_manual_cleanup(self):
        pexip = FakePexip()
        orch, codec, _, _ = make_orchestrator(pexip=pexip)
        failures = orch.force_disconnect(["Room A", "Room B"], "dl-test@example.org",
                                         destination_kind=None)
        self.assertEqual([name for name, _error in failures], ["Room A", "Room B"])
        self.assertTrue(all("no recorded owned call identity" in error for _name, error in failures))
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.conference_disconnects, [])

    def test_force_disconnect_reports_rooms_it_could_not_reach(self):
        orch, codec, _, _ = make_orchestrator()

        def boom(device, call_id=None):
            raise OSError("unreachable")
        codec.disconnect_call = boom

        failures = orch.force_disconnect(["Room A"], "dl-test@example.org",
                                         destination_kind=None)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][0], "Room A")

    def test_force_disconnect_keeps_unknown_or_changed_rooms_unconfirmed(self):
        orch, codec, _, _ = make_orchestrator()
        failures = orch.force_disconnect(["Switch", "Ghost"], "", destination_kind=None)
        self.assertEqual([name for name, _error in failures], ['Switch', 'Ghost'])
        self.assertIn('no longer configured', failures[1][1])
        self.assertEqual(codec.disconnected, [])


class ConnectVsTeardownTests(unittest.TestCase):
    """A class ended while its start sequence is still dialling (#405).

    Each test holds the real SentinelConnect-<id> thread inside a verify
    poll, runs the real teardown() the board's End class and the scheduler
    use, then lets the connect thread finish."""

    def _consistent_owned_id(self, codec):
        # FakeCodec returns CallId42 but its generic status fixture says1.
        # Teardown now verifies the exact owned ID before a late hangup.
        original = codec.fetch_status_xml

        def status(device):
            xml, proto, latency = original(device)
            return xml.replace(b'item="1"', b'item="42"'), proto, latency

        codec.fetch_status_xml = status

    def _gate(self, client, method, when):
        """Block the first call to client.method made while when() holds."""
        entered, release = threading.Event(), threading.Event()
        original = getattr(client, method)

        def gated(*args, **kwargs):
            if when() and not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release the gate")
            return original(*args, **kwargs)

        setattr(client, method, gated)
        return entered, release

    def _end_during_connect(self, orch, entered, release, external_sites=None,
                            at_teardown=lambda: None, held=()):
        """Returns (session id, at_teardown() read before the release).

        held: more (entered, release) gates, for the other legs, that must
        also be holding before teardown runs."""
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=1, external_sites=external_sites)
        try:
            self.assertTrue(entered.wait(5))
            for other_entered, _ in held:
                self.assertTrue(other_entered.wait(5))
            self.assertEqual(orch.teardown(sid), [])
            self.assertEqual(orch.db.calls.session_for_occurrence(1)["state"],
                             "disconnected")
            seen = at_teardown()
        finally:
            release.set()
            for _, other_release in held:
                other_release.set()
            finished = orch.join_workers(5)
        self.assertTrue(finished)
        return sid, seen

    def test_ending_a_class_on_the_last_attempt_does_not_page_call_failed(self):
        # Pexip direction: the room rings through attempt 1 and is still
        # ringing in attempt 2's verify when the class is ended. The loop
        # used to fall through to "Call Failed" and write the row `failed`.
        pexip, alerter = FakePexip(), FakeAlerter()
        pexip.answers = False
        orch, _, db, _ = make_orchestrator(pexip=pexip, alerter=alerter,
                                           auto_answer=True,
                                           dial_direction="pexip")
        entered, release = self._gate(pexip, "get_participant",
                                      lambda: len(pexip.dialouts) == 2)
        self._end_during_connect(orch, entered, release)

        self.assertNotIn("Call Failed", alerter.titles())
        self.assertEqual(db.calls.session_for_occurrence(1)["state"], "disconnected")
        db.close()

    def test_ending_a_class_stops_the_codec_directions_dialout_fallback(self):
        # Codec direction: attempt 2 never connects and the class is ended
        # during its verify. The fallback used to have Pexip dial the room
        # into the VMR after teardown had already ended the conference.
        pexip, alerter = FakePexip(), FakeAlerter()
        orch, codec, db, _ = make_orchestrator(pexip=pexip, alerter=alerter,
                                               auto_answer=True)
        codec.set("Room A", dial_ok=True, connects=False)
        entered, release = self._gate(codec, "fetch_status_xml",
                                      lambda: len(codec.dialed) == 2)
        self._end_during_connect(orch, entered, release)

        self.assertEqual(pexip.dialouts, [])
        self.assertNotIn("Call Failed", alerter.titles())
        self.assertEqual(db.calls.session_for_occurrence(1)["state"], "disconnected")
        db.close()

    def test_a_room_answering_during_teardown_does_not_reopen_the_class(self):
        # The leg's verify saw the answer after teardown had swept it. Its
        # CONNECTED write, then _run_connect's session write, used to reopen
        # the ended row as active/partial, and a restart re-adopted it.
        site = [{"site": "College", "destination": "college@example.org"}]
        for direction in ("pexip", "codec", "external"):
            with self.subTest(direction=direction):
                pexip = FakePexip()
                orch, codec, db, _ = make_orchestrator(
                    pexip=pexip, auto_answer=True,
                    dial_direction="pexip" if direction == "pexip" else "codec")
                codec.set("Room A")
                self._consistent_owned_id(codec)
                held = []
                if direction == "codec":
                    entered, release = self._gate(codec, "fetch_status_xml",
                                                  lambda: True)
                    hung_up = codec.disconnected
                    call = ("Room A", "42")
                else:
                    pexip.external_present = (True if direction == "external"
                                              else None)
                    entered, release = self._gate(pexip, "get_participant",
                                                  lambda: True)
                    hung_up = pexip.participant_disconnects
                    call = "pex-dialout-1"
                if direction == "external":
                    # Hold the class's room leg in its verify too (#430).
                    # Left free, it raced teardown and could write DIALING
                    # over the leg teardown had just closed.
                    held.append(self._gate(codec, "fetch_status_xml",
                                           lambda: True))
                sid, hangups_at_teardown = self._end_during_connect(
                    orch, entered, release,
                    external_sites=site if direction == "external" else None,
                    at_teardown=lambda: hung_up.count(call), held=held)  # noqa: B023

                self.assertIsNone(orch.session(sid))
                self.assertEqual(db.calls.session_for_occurrence(1)["state"],
                                 "disconnected")
                self.assertNotIn(LEG_CONNECTED,
                                 [row["state"] for row in db.calls.session_legs(sid)])
                # The late answer is hung up by the connect thread itself.
                self.assertGreater(hung_up.count(call), hangups_at_teardown)
                restarted = Orchestrator(orch.config, FakeCodec(), db,
                                         lambda m: None,
                                         pexip_client=FakePexip())
                self.assertEqual(restarted.restore_sessions(), [])
                db.close()

    def test_a_dial_returning_after_the_sweep_does_not_leave_the_class_open(self):
        # The dial request itself is in flight when the class is ended
        # (#430). Its DIALING write with the new call id landed after
        # teardown had closed the leg. Once teardown was done that left a
        # dialling leg in an ended class, and an external site's call up.
        # Between the sweep and teardown's all-legs-closed check it kept the
        # row `connecting` with the session never pruned, and a restart
        # adopted the ended class.
        site = [{"site": "College", "destination": "college@example.org"}]
        for direction in ("pexip", "codec", "external"):
            for returns in ("after teardown", "during teardown"):
                with self.subTest(direction=direction, returns=returns):
                    self._dial_returns_after_the_sweep(
                        direction, returns == "during teardown", site)

    def _dial_returns_after_the_sweep(self, direction, mid_teardown, site):
        pexip = FakePexip()
        pexip.external_present = True if direction == "external" else None
        orch, codec, db, _ = make_orchestrator(
            pexip=pexip, auto_answer=True,
            dial_direction="pexip" if direction == "pexip" else "codec")
        codec.set("Room A")
        self._consistent_owned_id(codec)
        if direction == "codec":
            dialling, answer = self._gate(codec, "dial", lambda: True)
            hung_up, call = codec.disconnected, ("Room A", "42")
        else:
            dialling, answer = self._gate(pexip, "dial_out", lambda: True)
            hung_up, call = pexip.participant_disconnects, "pex-dialout-1"
        # Holds teardown after its sweep, short of its all-closed check.
        swept, finish = self._gate(pexip, "disconnect_conference",
                                   lambda: mid_teardown)

        rooms = [] if direction == "external" else ["Room A"]
        sid = orch.connect_now(rooms, "dl-test@example.org", occurrence_id=1,
                               external_sites=(site if direction == "external"
                                               else None))
        session = orch.session(sid)
        waiting = threading.Event()
        session._recovery_lock = SignallingLock(session._recovery_lock,
                                                waiting)
        ending = threading.Thread(target=orch.teardown, args=(sid,))
        try:
            self.assertTrue(dialling.wait(5))
            ending.start()
            if mid_teardown:
                self.assertTrue(swept.wait(5))
                answer.set()
                # The connect thread is queued behind teardown's lock.
                self.assertTrue(waiting.wait(5))
            else:
                ending.join(5)
        finally:
            finish.set()
            answer.set()
            ending.join(5)
            finished = orch.join_workers(5)
        self.assertFalse(ending.is_alive())
        self.assertTrue(finished)

        row = db.calls.session_for_occurrence(1)
        self.assertEqual(row["state"], "disconnected")
        self.assertIsNotNone(row["ended_at"])
        self.assertIsNone(orch.session(sid))
        for leg_row in db.calls.session_legs(sid):
            self.assertIn(leg_row["state"], (LEG_DISCONNECTED, LEG_FAILED))
        for leg in session.legs:
            self.assertIn(leg.state, (LEG_DISCONNECTED, LEG_FAILED))
        # The call the late dial placed is hung up.
        self.assertIn(call, hung_up)
        restarted = Orchestrator(orch.config, FakeCodec(), db, lambda m: None,
                                 pexip_client=FakePexip())
        self.assertEqual(restarted.restore_sessions(), [])
        db.close()


class ParallelDialTests(unittest.TestCase):
    def test_legs_are_dialled_in_parallel(self):
        # F7: legs used to be dialled in a plain sequential loop, so one
        # slow-to-answer room delayed dialling every later room — pushing
        # healthy rooms past the bell (DIAL_LEAD_TIME_SEC assumes this is
        # parallel, per spec §8/§5.3). Each fake dial() holds at a barrier
        # until every room's dial is in flight, which can only happen if the
        # dials overlap; dialled one at a time, the first waits alone until
        # the barrier times out. Not wall-clock timed: three real 0.1 s
        # sleeps against a 0.25 s budget flaked on windows-latest (#416).
        rooms = [f"Room {i}" for i in range(1, 4)]
        all_dialling = threading.Barrier(len(rooms), timeout=5)
        broken = []

        class GatedCodec(FakeCodec):
            def dial(self, device, number, protocol="Sip"):
                try:
                    all_dialling.wait()
                except threading.BrokenBarrierError:
                    # _dial_leg takes a raising dial() for an unreachable
                    # room and fails the leg quietly, so record it here.
                    broken.append(device.name)
                    raise
                return super().dial(device, number, protocol)

        config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name=name, school="Brookside", ip=f"10.0.0.{i}")
            for i, name in enumerate(rooms, start=1)
        ])
        codec = GatedCodec()
        for name in rooms:
            codec.set(name)
        db = DB(Path(":memory:"))
        sleep_fn, monotonic_fn = fast_clock()
        orch = Orchestrator(config, codec, db, lambda m: None,
                            sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

        orch.connect_now(rooms, "dl-test@example.org", background=False)

        self.assertEqual(broken, [],
                         "legs were not all dialling at once: dialled serially")
        self.assertEqual(len(codec.dialed), 3)
        db.close()


class SessionIdTests(unittest.TestCase):
    def test_ids_do_not_restart_across_processes(self):
        # Occurrences persist a session_id while sessions live in memory; a
        # counter restarting at 1 could point a stale row at a live session.
        db = DB(Path(":memory:"))
        config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
        ])
        codec = FakeCodec()
        codec.set("Room A")

        first = Orchestrator(config, codec, db, lambda m: None,
                             sleep_fn=lambda s: None)
        first_id = first.connect_now(["Room A"], "dl@x", background=False)

        second = Orchestrator(config, codec, db, lambda m: None,
                              sleep_fn=lambda s: None)
        second_id = second.connect_now(["Room A"], "dl@x", background=False)

        self.assertGreater(second_id, first_id)
        db.close()


class DialoutFallbackTests(unittest.TestCase):
    def test_fallback_rescues_a_failed_leg_without_alerting(self):
        # The alert used to fire on the last dial attempt, so a leg the
        # fallback went on to rescue still paged staff as failed.
        alerter = FakeAlerter()
        codec = None

        class _Wire(FakePexip):
            def dial_out(self, conference_alias, destination, **kw):
                codec.behavior["Room A"]["connects"] = True
                return super().dial_out(conference_alias, destination, **kw)

        pexip = _Wire()
        orch, codec_obj, _, _ = make_orchestrator(pexip=pexip, alerter=alerter,
                                                  auto_answer=True)
        codec = codec_obj
        codec.set("Room A", dial_ok=False, connects=False)

        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertIsNone(leg["error"])
        self.assertEqual(alerter.alerts, [])
        self.assertEqual(pexip.dialouts, [("dl-test", "18101@example.org")])

    def test_a_rescued_leg_is_verified_by_the_id_dial_out_returned(self):
        # dial_out handed the id back, so the alias search must not be
        # consulted at all — and must never overwrite the exact id (#145).
        codec = None

        class _Wire(FakePexip):
            def dial_out(self, conference_alias, destination, **kw):
                codec.behavior["Room A"]["connects"] = True
                return super().dial_out(conference_alias, destination, **kw)

        pexip = _Wire()
        asked = []
        pexip.get_participant = lambda pid: (
            asked.append(pid) or {"id": pid, "service_type": "conference",
                                  "connect_time": "2026-07-29T12:00:00"})
        pexip.find_participant = lambda conf, hints: (_ for _ in ()).throw(
            AssertionError("alias search must not run when an id is known"))

        orch, codec_obj, _, _ = make_orchestrator(pexip=pexip, auto_answer=True)
        codec = codec_obj
        codec.set("Room A", dial_ok=False, connects=False)

        orch.connect_now(["Room A"], "dl-test@example.org", background=False)

        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertEqual(asked, ["pex-dialout-1"])

    def test_a_rescued_room_gets_the_role_it_would_have_had_dialling_in(self):
        # Our VMRs carry no PIN and do not enable guests, so Pexip makes
        # every codec that dials in a chair. Leaving the dial-out default at
        # "guest" meant the fallback silently changed a room's role relative
        # to the path it normally takes (#144).
        codec = None

        class _Wire(FakePexip):
            def dial_out(self, conference_alias, destination, **kw):
                codec.behavior["Room A"]["connects"] = True
                return super().dial_out(conference_alias, destination, **kw)

        pexip = _Wire()
        orch, codec_obj, _, _ = make_orchestrator(pexip=pexip, auto_answer=True)
        codec = codec_obj
        codec.set("Room A", dial_ok=False, connects=False)

        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertEqual(pexip.dialout_roles,
                         [("18101@example.org", "chair")])

    def test_failed_leg_alerts_exactly_once(self):
        alerter = FakeAlerter()
        orch, codec, _, _ = make_orchestrator(alerter=alerter)
        codec.set("Room A", dial_ok=False)
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertEqual([t for t, _ in alerter.alerts], ["Call Failed"])

    def test_fallback_is_skipped_for_rooms_that_do_not_auto_answer(self):
        # Dialling a room that will not pick up just rings a dark classroom
        # and reports it as a recovery attempt (spec §4.1).
        pexip = FakePexip()
        orch, codec, _, _ = make_orchestrator(pexip=pexip, auto_answer=False)
        codec.set("Room A", dial_ok=False)
        orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1, background=False)
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(orch.sessions_snapshot()[0]["legs"][0]["state"], LEG_FAILED)

    def test_fallback_is_skipped_without_a_sip_uri(self):
        pexip = FakePexip()
        config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="", auto_answer=True),
        ])
        codec = FakeCodec()
        codec.set("Room A", dial_ok=False)
        db = DB(Path(":memory:"))
        orch = Orchestrator(config, codec, db, lambda m: None,
                            pexip_client=pexip, sleep_fn=lambda s: None)
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertEqual(pexip.dialouts, [])
        db.close()

    def test_fallback_failure_alerts_once(self):
        alerter = FakeAlerter()
        pexip = FakePexip()
        pexip.answers = False        # the dial-out rings and nobody picks up
        orch, codec, _, _ = make_orchestrator(pexip=pexip, alerter=alerter,
                                              auto_answer=True)
        codec.set("Room A", dial_ok=False, connects=False)
        orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1, background=False)
        self.assertEqual(pexip.dialouts, [("dl-test", "18101@example.org")])
        self.assertEqual([t for t, _ in alerter.alerts], ["Call Failed"])
        self.assertEqual(orch.sessions_snapshot()[0]["legs"][0]["state"], LEG_FAILED)

    def test_fallback_verifies_via_pexip_when_the_codec_api_is_dead(self):
        # The #30 Phase 4 live failure (2026-07-29): a codec whose
        # management API is down is the case the fallback exists to rescue,
        # and the old verify asked that same dead API whether the rescue
        # worked. Riverbend CSD Room 1 sat connected in its class for eight
        # minutes while the board said failed and "Call Failed" paged.
        alerter = FakeAlerter()
        pexip = FakePexip()
        orch, codec, db, _ = make_orchestrator(pexip=pexip, alerter=alerter,
                                               auto_answer=True)
        codec.set("Room A", dial_ok=False)

        def dead_api(_device):
            raise OSError("HTTP Error 400: Bad Request")
        codec.fetch_status_xml = dead_api

        orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1,
                         background=False)
        leg = orch.sessions_snapshot()[0]["legs"][0]
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertTrue(leg["pexip_verified"])
        self.assertEqual(alerter.alerts, [])
        kinds = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dial_fallback_ok", kinds)
        db.close()

    def test_an_unanswered_fallback_clears_its_stray_participant(self):
        # An unanswered dial-out used to strand a `connecting` participant
        # ringing the room until the class ended (§6.2) — that was written
        # when this install was believed to have no per-participant
        # disconnect. It has one (#151), so the stray is now hung up.
        pexip = FakePexip()
        pexip.answers = False
        orch, codec, _, _ = make_orchestrator(pexip=pexip, auto_answer=True)
        codec.set("Room A", dial_ok=False, connects=False)
        orch.connect_now(["Room A"], "dl-test@example.org", occurrence_id=1,
                         background=False)
        self.assertEqual(orch.sessions_snapshot()[0]["legs"][0]["state"],
                         LEG_FAILED)
        self.assertEqual(pexip.participant_disconnects, ["pex-dialout-1"])

    def test_a_leg_reads_dialing_while_its_fallback_rings(self):
        # The leg used to sit FAILED for the fallback's whole verify window,
        # so the board offered Pull in and Re-dial, and either one dialled
        # the room a second time and overwrote the id the verify polls
        # (#420). Held at the fallback's first poll, then let go to show
        # each outcome still lands as before.
        for answers in (True, False):
            with self.subTest(answers=answers):
                alerter, pexip = FakeAlerter(), FakePexip()
                pexip.answers = answers
                orch, codec, db, _ = make_orchestrator(
                    pexip=pexip, alerter=alerter, auto_answer=True)
                codec.set("Room A", dial_ok=False)
                polling, release = threading.Event(), threading.Event()
                plain_poll = pexip.get_participant

                def held_poll(pid, plain_poll=plain_poll, polling=polling,
                              release=release):
                    if not polling.is_set():
                        polling.set()
                        release.wait(5)
                    return plain_poll(pid)
                pexip.get_participant = held_poll

                orch.connect_now(["Room A"], "dl-test@example.org",
                                 occurrence_id=1)
                try:
                    self.assertTrue(polling.wait(5))
                    leg = orch.sessions_snapshot()[0]["legs"][0]
                    self.assertEqual(leg["state"], LEG_DIALING)
                    self.assertEqual(leg["pexip_participant_id"],
                                     "pex-dialout-1")
                    action = compute_suggested_action(
                        leg["state"], None, leg["error"], leg["attempts"],
                        True, True, False)
                    self.assertEqual(action["action"], "wait")
                finally:
                    release.set()
                    finished = orch.join_workers(5)
                self.assertTrue(finished)

                leg = orch.sessions_snapshot()[0]["legs"][0]
                if answers:
                    self.assertEqual(leg["state"], LEG_CONNECTED)
                    self.assertEqual(alerter.alerts, [])
                    self.assertEqual(db.calls.session_for_occurrence(1)["state"],
                                     SESSION_ACTIVE)
                else:
                    self.assertEqual(leg["state"], LEG_FAILED)
                    self.assertEqual(leg["error"],
                                     "fallback dial-out failed to verify")
                    self.assertEqual(alerter.titles(), ["Call Failed"])
                    self.assertEqual(db.calls.session_for_occurrence(1)["state"],
                                     SESSION_FAILED)
                db.close()


    def test_a_codec_redial_stops_asking_about_the_dial_out_participant(self):
        """The leg a rescued room drops and re-dials itself into is a *new*
        Pexip participant, so the id `dial_out` handed back is spent.

        Keeping it makes _pexip_confirm ask about a participant that belongs
        to a call that has ended, which answers either way and is wrong both
        times: gone, and a healthy leg is reported unconfirmed by Pexip; still
        stranded in `connecting`, and the leg is "verified" against a ghost
        rather than the call the room is actually in — the exact
        matched-the-wrong-participant failure #145 exists to remove.
        """
        codec = None

        class _Wire(FakePexip):
            """Tracks which participants exist, rather than answering yes to
            any id at all."""

            def __init__(self):
                super().__init__()
                self.live_ids = set()
                self.asked = []

            def dial_out(self, conference_alias, destination, **kw):
                codec.behavior["Room A"]["connects"] = True
                pid = super().dial_out(conference_alias, destination, **kw)
                self.live_ids.add(pid)
                return pid

            def get_participant(self, participant_id):
                self.asked.append(participant_id)
                # connect_time set: the dial-out verify reads it (#30 Phase 4).
                return ({"id": participant_id,
                         "connect_time": "2026-07-29T12:00:00"}
                        if participant_id in self.live_ids else None)

            def find_participant(self, conference, hints):
                return {"id": "pex-codec-leg"}

        pexip = _Wire()
        orch, codec_obj, db, _ = make_orchestrator(pexip=pexip, auto_answer=True)
        codec = codec_obj
        # A re-dial from the codec connects; the first dial does not, which is
        # what sends the leg down the fallback path.
        plain_dial = codec.dial

        def dial(device, number, protocol="Sip"):
            result = plain_dial(device, number, protocol)
            codec.behavior[device.name]["connects"] = True
            return result

        codec.dial = dial
        codec.set("Room A", dial_ok=False, connects=False)

        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               background=False)
        leg = leg_named(orch.session(sid), "Room A")
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-dialout-1")

        # The room drops out mid-class and the dial-out leg ends with it.
        codec.behavior["Room A"].update({"dial_ok": True, "connects": False})
        pexip.live_ids.discard("pex-dialout-1")
        pexip.asked.clear()

        result = orch.monitor_session(sid, background=False)

        self.assertEqual(result["recovered"], ["Room A"])
        self.assertNotIn("pex-dialout-1", pexip.asked)
        self.assertEqual(leg.pexip_participant_id, "pex-codec-leg")
        self.assertTrue(leg.pexip_verified)

class DialoutPullInTests(unittest.TestCase):
    """"Pull room in" resolves itself now (#30 Phase 4, 2026-07-29): the old
    handler placed the dial and walked away, so the leg sat RETRYING with no
    recovery stamp and the next monitor pass had the codec dial the room
    Pexip had already pulled in — Riverbend CSD Room 2 spent a live class in
    its own VMR twice."""

    def _class_with_a_dropped_room(self):
        # Room B keeps the class alive: dropping the only room ends the
        # session, and there is nothing left to pull anything into.
        pexip = FakePexip()
        orch, codec, db, _ = make_orchestrator(pexip=pexip, auto_answer=True)
        codec.set("Room A")
        codec.set("Room B")
        sid = orch.connect_now(["Room A", "Room B"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        orch.disconnect_leg(sid, "Room A")
        pexip.dialouts.clear()
        return orch, codec, pexip, db, sid

    @staticmethod
    def _leg(orch, name):
        return next(leg for leg in orch.sessions_snapshot()[0]["legs"]
                    if leg["device_name"] == name)

    def test_pull_in_connects_without_a_codec_redial(self):
        orch, codec, pexip, db, sid = self._class_with_a_dropped_room()
        dialled_before = len(codec.dialed)

        orch.dialout_leg(sid, "Room A")
        leg = self._leg(orch, "Room A")
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertTrue(leg["pexip_verified"])

        # The monitor pass that used to double-dial has nothing to do.
        orch.monitor_session(sid, background=False)
        self.assertEqual(len(codec.dialed), dialled_before)
        self.assertEqual(orch.sessions_snapshot()[0]["state"], SESSION_ACTIVE)
        kinds = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dialout_pull_ok", kinds)
        db.close()

    def test_an_unanswered_pull_in_is_cleared_and_not_immediately_redialled(self):
        orch, codec, pexip, db, sid = self._class_with_a_dropped_room()
        pexip.answers = False
        dialled_before = len(codec.dialed)

        orch.dialout_leg(sid, "Room A")
        leg = self._leg(orch, "Room A")
        self.assertEqual(leg["state"], LEG_RETRYING)
        self.assertIn("did not answer", leg["error"])
        # The stray ringing participant is hung up rather than left on the
        # conference for the rest of the class.
        self.assertEqual(pexip.participant_disconnects, ["pex-dialout-1"])

        # The dial-out consumed the recovery stamp: the monitor waits out
        # FAILED_LEG_RETRY_SEC before falling back to a codec-side re-dial.
        orch.monitor_session(sid, background=False)
        self.assertEqual(len(codec.dialed), dialled_before)
        db.close()


class _RacingPexip(FakePexip):
    """Participants that come and go by id, rooms that ring without
    answering, and a one-shot gate that holds one call "on the wire"."""

    def __init__(self):
        super().__init__()
        self.live = {}          # participant id -> destination
        self.ringing = set()    # destinations that ring but never answer
        self.gate = None        # (method, entered, release)
        self.dialled = None     # Event set by each dial_out once armed
        self.hung_up = None     # Event set by each participant disconnect

    def _hold(self, method):
        gate = self.gate
        if gate is not None and gate[0] == method:
            self.gate = None
            gate[1].set()
            gate[2].wait(5)

    def dial_out(self, conference_alias, destination, **kw):
        super().dial_out(conference_alias, destination, **kw)
        pid = f"pex-{len(self.dialouts)}"
        self.live[pid] = destination
        if self.dialled is not None:
            self.dialled.set()
        self._hold("dial_out")
        return pid

    def get_participant(self, participant_id):
        self._hold("get_participant")
        destination = self.live.get(participant_id)
        if destination is None:
            return None
        return {"id": participant_id,
                "connect_time": (None if destination in self.ringing
                                 else "2026-09-28T08:00:00")}

    def disconnect_participant(self, participant_id):
        super().disconnect_participant(participant_id)
        self.live.pop(participant_id, None)
        if self.hung_up is not None:
            self.hung_up.set()
        return True


class BoardActionVsMonitorTests(unittest.TestCase):
    """The board's Pull in (#408) and Drop (#409) ran without the session's
    _recovery_lock, so a monitor pass on the same room could dial it at the
    same time, or dial a dropped room straight back in. Each test holds one
    thread in a Pexip call and lets the other run until it either acts or
    queues on the lock; `progressed` is set by whichever happens."""

    ROOM_A = "18101@example.org"

    def _class(self, room_a_answers=True):
        pexip = _RacingPexip()
        if not room_a_answers:
            pexip.ringing.add(self.ROOM_A)
        orch, codec, db, _ = make_orchestrator(
            pexip=pexip, auto_answer=True, dial_direction="pexip")
        codec.set("Room A")
        codec.set("Room B")
        sid = orch.connect_now(["Room A", "Room B"], "60009@example.org",
                               occurrence_id=1, background=False)
        session = orch.session(sid)
        progressed = threading.Event()
        session._recovery_lock = SignallingLock(session._recovery_lock,
                                                progressed)
        pexip.ringing.clear()
        return orch, pexip, db, sid, leg_named(session, "Room A"), progressed

    def _room_a_dials(self, pexip):
        return sum(1 for _alias, dest in pexip.dialouts if dest == self.ROOM_A)

    @staticmethod
    def _join(orch):
        orch.join_workers(5)

    def test_monitor_does_not_redial_a_room_being_pulled_in(self):
        orch, pexip, db, sid, leg, progressed = self._class(room_a_answers=False)
        self.assertEqual(leg.state, LEG_FAILED)     # the board offers Pull in
        before = self._room_a_dials(pexip)

        entered, release = threading.Event(), threading.Event()
        pexip.gate = ("dial_out", entered, release)
        orch.dialout_leg(sid, "Room A", background=True)
        self.assertTrue(entered.wait(5))            # Pull in is ringing it

        pexip.dialled = progressed
        orch.monitor_session(sid, background=True)  # the scheduler's pass
        self.assertTrue(progressed.wait(5))
        release.set()
        self._join(orch)

        self.assertEqual(self._room_a_dials(pexip) - before, 1)
        self.assertEqual(leg.state, LEG_CONNECTED)
        db.close()

    def test_pull_in_from_a_stale_board_does_not_ring_a_recovered_room(self):
        # The monitor is already re-dialling; the board, up to 5 s old,
        # still shows FAILED with Pull in as the action. Taking the lock
        # only puts the two dials in order: the Pull in must also see that
        # the room came back while it waited.
        orch, pexip, db, sid, leg, progressed = self._class(room_a_answers=False)
        before = self._room_a_dials(pexip)

        entered, release = threading.Event(), threading.Event()
        pexip.gate = ("dial_out", entered, release)
        orch.monitor_session(sid, background=True)
        self.assertTrue(entered.wait(5))
        self.assertEqual(leg.state, LEG_RETRYING)

        pexip.dialled = progressed
        orch.dialout_leg(sid, "Room A", background=True)
        self.assertTrue(progressed.wait(5))
        release.set()
        self._join(orch)

        self.assertEqual(self._room_a_dials(pexip) - before, 1)
        self.assertEqual(len([d for d in pexip.live.values()
                              if d == self.ROOM_A]), 1)
        self.assertEqual(leg.state, LEG_CONNECTED)
        db.close()

    def test_a_drop_during_the_monitor_drop_check_stays_dropped(self):
        # The monitor has read Room A connected and is asking Pexip whether
        # it is still there when the operator drops it. It used to read the
        # operator's own hang-up as a mid-class drop and dial the room back.
        orch, pexip, db, sid, leg, progressed = self._class()
        self.assertEqual(leg.state, LEG_CONNECTED)
        before = self._room_a_dials(pexip)

        entered, release = threading.Event(), threading.Event()
        pexip.gate = ("get_participant", entered, release)
        orch.monitor_session(sid, background=True)
        self.assertTrue(entered.wait(5))

        pexip.hung_up = progressed
        orch.disconnect_leg(sid, "Room A", background=True)
        self.assertTrue(progressed.wait(5))
        release.set()
        self._join(orch)

        self.assertEqual(self._room_a_dials(pexip) - before, 0)
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertTrue(leg.dropped_by_operator)
        db.close()


class MonitorStartRaceTests(unittest.TestCase):
    def test_the_monitor_waits_for_the_start_sequence(self):
        # Live test 2026-07-29 (#30 Phase 4): mid_call_redial fired ten
        # seconds after the bell, while the start sequence was between its
        # two dial attempts — two threads dialling one room.
        orch, codec, db, _ = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        session = orch.session(sid)
        leg = session.legs[0]

        # Freeze the picture the monitor saw: state not yet settled, the
        # leg parked RETRYING between attempts.
        session.state = SESSION_CONNECTING
        leg.state = LEG_RETRYING
        dialled_before = len(codec.dialed)

        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(len(codec.dialed), dialled_before)
        self.assertEqual(leg.state, LEG_RETRYING)
        db.close()

    def test_failed_ad_hoc_session_is_pruned(self):
        orch, codec, _, _ = make_orchestrator()
        codec.set("Room A", dial_ok=False)
        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)
        self.assertIsNone(orch.session(sid))

    def test_orchestrator_stop_marks_sessions_closing(self):
        orch, codec, _, _ = make_orchestrator()
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)
        session = orch.session(sid)
        orch.stop()
        self.assertTrue(session.closing)


class StopJoinsWorkersTests(unittest.TestCase):
    """stop() must wait for background workers, not just flag them (#171):
    an in-flight dial or monitor pass kept writing leg state after stop()
    returned, which surfaced as a worker thread hitting an already-closed
    database at process teardown."""

    def test_stop_joins_a_finished_connect_worker(self):
        import threading

        orch, codec, db, _ = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        gate = threading.Event()
        release = threading.Event()
        real_dial = codec.dial

        def gated_dial(device, number, protocol="Sip"):
            gate.set()
            release.wait(timeout=5)
            return real_dial(device, number, protocol)

        codec.dial = gated_dial
        orch.connect_now(["Room A"], "12345@example.org")   # background
        self.assertTrue(gate.wait(timeout=5))
        release.set()

        self.assertTrue(orch.stop())
        self.assertEqual([t.name for t in threading.enumerate()
                          if t.name.startswith("SentinelConnect")], [])
        db.close()

    def test_stop_is_bounded_when_a_worker_is_wedged(self):
        import threading
        import time as time_mod

        orch, codec, db, _ = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        gate = threading.Event()
        release = threading.Event()

        def wedged_dial(device, number, protocol="Sip"):
            gate.set()
            release.wait(timeout=10)
            raise CodecCommandError("gave up")

        codec.dial = wedged_dial
        orch.connect_now(["Room A"], "12345@example.org")   # background
        self.assertTrue(gate.wait(timeout=5))

        started = time_mod.monotonic()
        finished = orch.stop(timeout=0.2)
        self.assertLess(time_mod.monotonic() - started, 2.0)
        self.assertFalse(finished)      # honest: the worker is still out there

        release.set()                    # let the worker die before teardown
        orch.join_workers(5)
        db.close()


class StopIsNotTeardownTests(unittest.TestCase):
    """A service stop while one room is still dialling or verifying left
    the late call to the bell's cleanup, which hung up every leg of the
    class and ended the session, so the restart adopted nothing (2.17.2).
    A stop keeps the class for the next start; only the bell ends it."""

    def _open_after(self, orch, db, sid):
        self.assertTrue(orch.join_workers(5))
        row = db.calls.session_detail(sid)
        return row, [r["id"] for r in db.calls.load_open_sessions()]

    def test_a_dial_returning_after_stop_hangs_up_nothing(self):
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A")
        codec.set("Room B")
        real_dial = codec.dial
        stopped = threading.Event()

        def dial(device, number, protocol="Sip"):
            if device.name == "Room B":
                orch.begin_stop()     # the service stops mid-dial
                stopped.set()
            return real_dial(device, number, protocol)

        codec.dial = dial
        real_dial_codec = orch._dial_codec

        def a_first(session, dev):
            if dev.name == "Room B":
                for _ in range(500):
                    if leg_named(session, "Room A").state == LEG_CONNECTED:
                        break
                    threading.Event().wait(0.01)
            return real_dial_codec(session, dev)

        orch._dial_codec = a_first
        sid = orch.connect_now(["Room A", "Room B"], "60002", background=False)
        self.assertTrue(stopped.is_set())
        self.assertEqual(codec.disconnected, [])
        row, open_ids = self._open_after(orch, db, sid)
        self.assertIsNone(row["ended_at"])
        self.assertIn(sid, open_ids)
        legs = {leg["device_name"]: leg for leg in db.calls.session_legs(sid)}
        self.assertEqual(legs["Room A"]["state"], LEG_CONNECTED)
        # B's placed call keeps its identity for the restart to re-check.
        self.assertEqual(legs["Room B"]["codec_call_id"], "42")
        db.close()

    def test_a_stop_while_a_room_verifies_hangs_up_nothing(self):
        orch, codec, db, _ = make_orchestrator()
        codec.set("Room A")
        codec.set("Room B", connects=False)
        polls = {"b": 0}
        real_fetch = codec.fetch_status_xml

        def fetch(device):
            if device.name == "Room B":
                polls["b"] += 1
                if polls["b"] == 3:
                    orch.begin_stop()
            return real_fetch(device)

        codec.fetch_status_xml = fetch
        sid = orch.connect_now(["Room A", "Room B"], "60002", background=False)
        self.assertGreaterEqual(polls["b"], 3)
        self.assertEqual(codec.disconnected, [])
        row, open_ids = self._open_after(orch, db, sid)
        self.assertIsNone(row["ended_at"])
        self.assertIn(sid, open_ids)
        db.close()


class _Response:
    def __init__(self, obj):
        self.raw = json.dumps(obj).encode("utf-8")

    def read(self, size=-1):
        return self.raw if size < 0 else self.raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class LossyDialNode:
    """Stands in for urlopen under a real PexipClient (#399). Every dial POST
    places a live, answered participant, as the node does: the command
    returns before the call connects. The first one's response is lost to a
    read timeout after the call has been placed."""

    CONFERENCE = "University Algebra"

    def __init__(self):
        self.participants = {}
        self.dial_posts = 0

    def urlopen(self, req, data=None, timeout=None, context=None):
        url = urlsplit(req.full_url)
        path = url.path
        body = json.loads(data) if data else None
        if path == "/api/admin/configuration/v1/conference/":
            return _Response({"objects": [
                {"id": 7, "name": self.CONFERENCE,
                 "aliases": [{"alias": "12345"}]}]})
        if path == "/api/admin/command/v1/participant/dial/":
            self.dial_posts += 1
            pid = f"pex-{self.dial_posts}"
            self.participants[pid] = {
                "id": pid, "conference": self.CONFERENCE,
                "destination_alias": body["destination"],
                "connect_time": "2026-09-28T08:00:06"}
            if self.dial_posts == 1:
                raise socket.timeout("The read operation timed out")
            return _Response({"status": "success",
                              "data": {"participant_id": pid}})
        if path.startswith("/api/admin/status/v1/participant/"):
            pid = path.rstrip("/").rsplit("/", 1)[-1]
            if pid == "participant":
                conference = parse_qs(url.query).get("conference", [None])[0]
                return _Response({"objects": [
                    p for p in self.participants.values()
                    if conference in (None, p["conference"])]})
            if pid in self.participants:
                return _Response(self.participants[pid])
            raise HTTPError(req.full_url, 404, "not found", {}, None)
        return _Response({"objects": []})


class ExternalLegTests(unittest.TestCase):
    """External participants (#127): the colleges a DL Junction import
    records, which have no codec and join because Pexip dials the Zoom CRC
    out of the class VMR."""

    SITE = [{"site": "University of Brightview",
             "destination": "12345678901@zoomcrc.com", "kind": "external"}]

    def _orch(self, joins=True, alerter=None):
        pexip = FakePexip()
        pexip.external_present = joins
        orch, codec, db, log = make_orchestrator(pexip=pexip, alerter=alerter)
        codec.set("Room A")
        return orch, codec, db, log, pexip

    def test_pexip_dials_the_site_into_the_class_vmr(self):
        orch, _codec, db, _log, pexip = self._orch()
        orch.connect_now(["Room A"], "12345@example.org",
                         background=False, external_sites=self.SITE)
        self.assertEqual(pexip.dialouts,
                         [("12345", "12345678901@zoomcrc.com")])
        legs = {leg["device_name"]: leg for leg in orch.sessions_snapshot()[0]["legs"]}
        site = legs["University of Brightview"]
        self.assertEqual(site["state"], LEG_CONNECTED)
        self.assertTrue(site["external"])
        self.assertEqual(site["external_label"], "Zoom meeting 12345678901")
        self.assertEqual(orch.sessions_snapshot()[0]["state"], SESSION_ACTIVE)
        # Deliberately NOT promoted to chair alongside our own rooms (#144):
        # a far-end bridge is not ours, and if a host/guest distinction is
        # ever configured, handing an outside party host rights is the wrong
        # side to err on.
        self.assertEqual(pexip.dialout_roles,
                         [("12345678901@zoomcrc.com", None)])
        db.close()

    def test_the_external_destination_is_persisted_on_the_leg(self):
        orch, _codec, db, _log, _pexip = self._orch()
        orch.connect_now(["Room A"], "12345@example.org", background=False,
                         external_sites=self.SITE)
        legs = {leg["device_name"]: leg for leg in db.calls.session_legs(1)}
        self.assertIsNone(legs["Room A"]["external_destination"])
        self.assertEqual(legs["University of Brightview"]["external_destination"],
                         "12345678901@zoomcrc.com")
        db.close()

    def test_a_ringing_site_is_not_connected_and_is_hung_up(self):
        """An unanswered participant must not make the class look healthy (#522)."""
        for participant in ({"id": "pex-dialout-1"},
                            {"id": "pex-dialout-1", "connect_time": None},
                            {"id": "pex-dialout-1", "connect_time": ""}):
            with self.subTest(participant=participant):
                orch, _codec, db, _log, pexip = self._orch()
                self.addCleanup(db.close)
                pexip.get_participant = lambda _pid, participant=participant: participant
                pexip.find_participant = lambda *_args, participant=participant: participant
                sid = orch.connect_now(
                    ["Room A"], "12345@example.org", background=False,
                    external_sites=self.SITE)

                site = next(leg for leg in orch.sessions_snapshot()[0]["legs"]
                            if leg["external"])
                self.assertEqual(site["state"], LEG_FAILED)
                self.assertFalse(site["pexip_verified"])
                self.assertIsNone(site["connected_at"])
                self.assertEqual(orch.session_state(sid), SESSION_PARTIAL)
                self.assertEqual(len(pexip.participant_disconnects),
                                 len(pexip.dialouts))
                self.assertEqual(set(pexip.participant_disconnects),
                                 {"pex-dialout-1"})

    def test_a_site_can_answer_after_ringing_during_verification(self):
        orch, _codec, db, _log, pexip = self._orch()
        self.addCleanup(db.close)
        observed = []
        answered = pexip.get_participant

        def poll(pid):
            observed.append(next(leg for leg in
                                 orch.sessions_snapshot()[0]["legs"]
                                 if leg["external"])["state"])
            return ({"id": pid, "connect_time": None}
                    if len(observed) < 3 else answered(pid))

        pexip.get_participant = poll
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)

        self.assertEqual(observed, [LEG_DIALING] * 3)
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)
        self.assertEqual(pexip.participant_disconnects, [])

    def test_a_retry_clears_the_unanswered_site_before_dialling_again(self):
        from sentinel.orchestrator import FAILED_LEG_RETRY_SEC

        orch, _codec, db, _log, pexip = self._orch()
        self.addCleanup(db.close)
        active = {}
        before_dial = []
        dial = pexip.dial_out
        hangup = pexip.disconnect_participant

        def place(conference, destination, **kw):
            before_dial.append(list(active))
            dial(conference, destination, **kw)
            pid = f"site-{len(before_dial)}"
            active[pid] = {"id": pid, "connect_time": None}
            return pid

        def clear(pid):
            active.pop(pid, None)
            return hangup(pid)

        pexip.dial_out = place
        pexip.disconnect_participant = clear
        pexip.get_participant = active.get
        pexip.find_participant = lambda *_args: next(iter(active.values()), None)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        initial_dials = len(before_dial)
        self.assertGreater(initial_dials, 0)
        orch.sleep(FAILED_LEG_RETRY_SEC)
        orch.monitor_session(sid, background=False)

        self.assertEqual(before_dial, [[]] * (initial_dials + 1))
        self.assertEqual(pexip.participant_disconnects,
                         [f"site-{i}" for i in range(1, initial_dials + 2)])
        self.assertEqual(active, {})
        self.assertEqual(leg_named(orch.session(sid),
                                  "University of Brightview").state, LEG_RETRYING)

    def test_a_site_retry_clears_the_previous_error_while_in_flight(self):
        orch, _codec, db, _log, pexip = self._orch(joins=False)
        self.addCleanup(db.close)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        self.assertIsNotNone(leg_named(orch.session(sid),
                                      "University of Brightview").error)
        pexip.external_present = True
        observed = []
        answered = pexip.get_participant

        def poll(pid):
            site = next(leg for leg in orch.sessions_snapshot()[0]["legs"]
                        if leg["external"])
            observed.append((site["state"], site["error"]))
            return answered(pid)

        pexip.get_participant = poll
        orch.redial_leg(sid, "University of Brightview", background=False)

        self.assertEqual(observed, [(LEG_RETRYING, None)])
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)

    def test_a_site_that_never_joins_alerts_in_its_own_words(self):
        alerter = FakeAlerter()
        orch, _codec, db, _log, _pexip = self._orch(joins=False, alerter=alerter)
        orch.connect_now(["Room A"], "12345@example.org", background=False,
                         external_sites=self.SITE)
        legs = {leg["device_name"]: leg for leg in orch.sessions_snapshot()[0]["legs"]}
        self.assertEqual(legs["University of Brightview"]["state"], LEG_FAILED)
        # The class itself is up: one room in, one site out.
        self.assertEqual(orch.sessions_snapshot()[0]["state"], SESSION_PARTIAL)
        titles = [t for t, _m in alerter.alerts]
        self.assertEqual(titles, ["External Site Did Not Join"])
        db.close()

    def test_external_legs_stay_out_of_the_room_reports(self):
        # They have no codec, no school and no uptime history, so counting
        # one as a room would invent a room that does not exist.
        orch, _codec, db, _log, _pexip = self._orch()
        orch.connect_now(["Room A"], "12345@example.org", background=False,
                         external_sites=self.SITE)
        names = {leg["device_name"]
                 for leg in db.calls.legs_in_range("2000-01-01", "2100-01-01")}
        self.assertEqual(names, {"Room A"})
        db.close()

    def test_a_dropped_site_is_redialled_by_the_monitor(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()

        # Pexip stops reporting it: the site left the conference.
        pexip.external_present = False
        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["lost"], ["University of Brightview"])
        self.assertEqual(len(pexip.dialouts), 1)

        # It answers the next re-dial. (The retry interval has elapsed —
        # the fake clock only moves when something sleeps.)
        session = orch.session(sid)
        leg_named(session, "University of Brightview").last_recovery_at = None
        pexip.external_present = True
        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["recovered"], ["University of Brightview"])
        db.close()

    def test_an_unreachable_pexip_is_not_read_as_a_drop(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()

        def boom(_conference):
            raise RuntimeError("management node unreachable")
        pexip.participants = boom

        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["lost"], [])
        self.assertEqual(pexip.dialouts, [])
        db.close()

    def test_external_identity_requires_an_exact_alias(self):
        for present in (False, True):
            with self.subTest(present=present):
                orch, _codec, db, _log, pexip = self._orch()
                self.addCleanup(db.close)
                sid = orch.connect_now(
                    ["Room A"], "12345@example.org", background=False,
                    external_sites=self.SITE, auto_reconnect=False)
                leg = leg_named(orch.session(sid), "University of Brightview")
                # Without an id, monitoring must decide by the exact identity.
                leg.pexip_participant_id = None
                listing = [{"id": "wrong", "destination_alias":
                            "sip:123456789010@zoomcrc.com"}]
                if present:
                    listing.append({"id": "right", "destination_alias":
                                    "SIP:12345678901@ZoomCRC.COM"})
                pexip.participants = lambda _conference, listing=listing: listing

                orch.monitor_session(sid, background=False)

                self.assertEqual(leg.state, LEG_CONNECTED if present
                                 else LEG_DISCONNECTED)
                self.assertEqual(leg.dropped_by_operator, not present)

    def _connected_site(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()
        session = orch.session(sid)
        leg = leg_named(session, "University of Brightview")
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertTrue(leg.pexip_participant_id)
        return orch, db, pexip, sid, session, leg

    def test_an_empty_listing_does_not_drop_a_leg_live_by_id(self):
        # French 3, 2026-09-28 (#390): the conference name had not resolved
        # yet, the listing came back empty, and the Zoom leg that was still
        # in the class was dialled a second time.
        orch, db, pexip, sid, session, leg = self._connected_site()
        pexip.participants = lambda _conference: []

        result = orch.monitor_session(sid, background=False)
        self.assertEqual((result["recovered"], result["lost"]), ([], []))
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg.state, LEG_CONNECTED)
        db.close()

    def test_a_participant_lookup_that_fails_is_not_a_drop(self):
        orch, db, pexip, sid, session, leg = self._connected_site()
        pexip.participants = lambda _conference: []

        def boom(_participant_id):
            raise RuntimeError("management node unreachable")
        pexip.get_participant = boom

        self.assertEqual(orch.monitor_session(sid, background=False),
                         {"recovered": [], "lost": []})
        self.assertEqual(pexip.dialouts, [])
        db.close()

    def test_a_participant_gone_by_id_is_a_drop(self):
        # The id is the exact answer, so a listing that still shows a match
        # does not outvote a 404.
        orch, db, pexip, sid, session, leg = self._connected_site()
        session.auto_reconnect = False
        pexip.get_participant = lambda _participant_id: None
        pexip.participants = lambda _conference: [
            {"id": "stale", "destination_alias": "12345678901@zoomcrc.com"}]

        orch.monitor_session(sid, background=False)
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertTrue(leg.dropped_by_operator)
        db.close()

    def test_recovery_adopts_a_site_already_in_the_conference(self):
        orch, db, pexip, sid, _session, leg = self._connected_site()
        pexip.get_participant = (
            lambda pid: {"id": pid, "connect_time": "2026-09-28T08:00:06"}
            if pid == "pex-ext-2" else None)
        pexip.find_participant = lambda _conference, _hints: {
            "id": "pex-ext-2", "connect_time": "2026-09-28T08:00:06"}

        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["recovered"], ["University of Brightview"])
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-ext-2")
        self.assertEqual(leg.redials, 0)

        # Adopted by id, so the next pass sees it as live and does nothing.
        result = orch.monitor_session(sid, background=False)
        self.assertEqual((result["recovered"], result["lost"]), ([], []))
        self.assertEqual(pexip.dialouts, [])
        db.close()

    def test_recovery_does_not_dial_blind_when_pexip_cannot_be_asked(self):
        orch, db, pexip, sid, _session, leg = self._connected_site()
        pexip.get_participant = lambda _participant_id: None

        def boom(_conference, _hints):
            raise RuntimeError("management node unreachable")
        pexip.find_participant = boom

        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["lost"], ["University of Brightview"])
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg.state, LEG_RETRYING)
        self.assertEqual(leg.redials, 0)
        db.close()

    def test_a_second_attempt_adopts_a_site_that_joined_late(self):
        # Attempt 1 "never joined" is only what verification saw; the site
        # may be in the conference by the time attempt 2 would dial it.
        orch, _codec, db, _log, pexip = self._orch(joins=False)
        pexip.find_participant = lambda _conference, _hints: {
            "id": "pex-late", "connect_time": "2026-09-28T08:00:40"}
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)

        self.assertEqual(len(pexip.dialouts), 1)
        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-late")
        db.close()

    def test_a_ringing_participant_is_not_adopted(self):
        # Without a connect_time nobody has answered; that is not a site in
        # the class, so the re-dial goes ahead.
        orch, db, pexip, sid, _session, _leg = self._connected_site()
        pexip.get_participant = lambda _participant_id: None
        pexip.find_participant = lambda _conference, _hints: {
            "id": "pex-ringing", "connect_time": None}

        orch.monitor_session(sid, background=False)
        self.assertEqual(len(pexip.dialouts), 1)
        db.close()

    def test_the_board_redial_still_dials_a_site_pexip_shows_live(self):
        # The operator pressed Re-dial because of something Pexip cannot
        # see; adopting the participant instead would make the button a
        # no-op exactly when it is wanted.
        orch, db, pexip, sid, _session, _leg = self._connected_site()
        pexip.find_participant = lambda _conference, _hints: {
            "id": "pex-ext-1", "connect_time": "2026-09-28T08:00:06"}
        orch.redial_leg(sid, "University of Brightview", background=False)
        self.assertEqual(len(pexip.dialouts), 1)
        db.close()

    def test_a_dial_whose_response_is_lost_leaves_one_site_leg(self):
        # #399: the node placed the call, then the response timed out. A
        # transport retry re-POSTed it and put the site in twice; the
        # decision to dial again belongs to attempt 2, behind the #391
        # adoption guard, which finds the first call live and keeps it.
        node = LossyDialNode()
        with mock.patch.object(http_module, "urlopen", node.urlopen):
            pexip = PexipClient(PexipConfig(address="https://pexip.example",
                                            username="u", password="p"),
                                sleep_fn=lambda _s: None)
            orch, codec, db, _log = make_orchestrator(pexip=pexip)
            codec.set("Room A")
            sid = orch.connect_now(["Room A"], "12345@example.org",
                                   background=False, external_sites=self.SITE)
            leg = leg_named(orch.session(sid), "University of Brightview")

        self.assertEqual(node.dial_posts, 1)
        self.assertEqual(list(node.participants), ["pex-1"])
        self.assertEqual(leg.pexip_participant_id, "pex-1")
        self.assertEqual(leg.state, LEG_CONNECTED)
        db.close()

    def test_auto_reconnect_off_lets_a_site_leave(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE,
                               auto_reconnect=False)
        pexip.dialouts.clear()
        pexip.external_present = False
        result = orch.monitor_session(sid, background=False)
        self.assertEqual((result["recovered"], result["lost"]), ([], []))
        self.assertEqual(pexip.dialouts, [])
        db.close()

    def test_teardown_ends_the_conference_and_closes_the_leg(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        orch.teardown(sid)
        legs = {leg["device_name"]: leg for leg in db.calls.session_legs(1)}
        self.assertEqual(legs["University of Brightview"]["state"], LEG_DISCONNECTED)
        self.assertEqual(pexip.conference_disconnects, ["12345"])
        db.close()

    def test_a_site_cannot_be_dropped_from_the_class_board(self):
        orch, _codec, db, _log, _pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        with self.assertRaises(ValueError):
            orch.disconnect_leg(sid, "University of Brightview")
        with self.assertRaises(ValueError):
            orch.dialout_leg(sid, "University of Brightview")
        db.close()

    def test_the_board_redial_button_dials_the_site_again(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()
        orch.redial_leg(sid, "University of Brightview", background=False)
        self.assertEqual(len(pexip.dialouts), 1)
        db.close()

    def test_without_pexip_the_rooms_still_dial(self):
        # Only Pexip can bring an external site in, and a class must not
        # fail to start because it cannot.
        orch, codec, db, log = make_orchestrator(pexip=None)
        codec.set("Room A")
        orch.connect_now(["Room A"], "12345@example.org",
                         background=False, external_sites=self.SITE)
        names = [leg["device_name"] for leg in orch.sessions_snapshot()[0]["legs"]]
        self.assertEqual(names, ["Room A"])
        db.close()

    def test_external_sites_are_ignored_on_a_call_we_do_not_host(self):
        orch, codec, db, log = make_orchestrator(pexip=FakePexip())
        codec.set("Room A")
        orch.connect_now(["Room A"], "98765432109@zoomcrc.com",
                         background=False, external_sites=self.SITE)
        names = [leg["device_name"] for leg in orch.sessions_snapshot()[0]["legs"]]
        self.assertEqual(names, ["Room A"])
        db.close()

    def test_a_site_that_collides_with_a_room_is_refused(self):
        orch, codec, db, _log, _pexip = self._orch()
        with self.assertRaises(ValueError):
            orch.connect_now(["Room A"], "12345@example.org", background=False,
                             external_sites=[{"site": "Room A",
                                              "destination": "1@zoomcrc.com"}])
        db.close()

    def test_a_lost_site_exhausts_its_budget_with_exactly_one_alert(self):
        # The mid-class recovery budget (#177): a site that connected and
        # then dropped gets MIDCALL_REDIAL_ATTEMPTS re-dials, then one
        # "External Site Lost From Class" alert — and only one, however many
        # monitor passes follow.
        from sentinel.orchestrator import (
            FAILED_LEG_RETRY_SEC,
            MIDCALL_REDIAL_ATTEMPTS,
        )

        alerter = FakeAlerter()
        orch, _codec, db, _log, pexip = self._orch(alerter=alerter)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.external_present = False

        # Drop + first failed re-dial, then keep the monitor coming back
        # until the budget is spent and the exhaustion pass has run.
        for _ in range(MIDCALL_REDIAL_ATTEMPTS + 2):
            orch.monitor_session(sid, background=False)
            orch.sleep(FAILED_LEG_RETRY_SEC + 1)

        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertEqual(leg.state, LEG_FAILED)
        self.assertTrue(leg.recovery_exhausted)
        self.assertEqual(leg.redials, MIDCALL_REDIAL_ATTEMPTS)
        lost_alerts = [t for t, _m in alerter.alerts
                       if t == "External Site Lost From Class"]
        self.assertEqual(len(lost_alerts), 1)

        # The budget is persisted, so a restart cannot refresh it.
        row = {leg["device_name"]: leg for leg in db.calls.session_legs(sid)}
        self.assertEqual(row["University of Brightview"]["redials"],
                         MIDCALL_REDIAL_ATTEMPTS)
        self.assertTrue(row["University of Brightview"]["recovery_exhausted"])
        db.close()

    def test_a_site_that_never_joined_is_retried_past_the_drop_budget(self):
        # A leg that never connected is the other case (spec §8): it keeps
        # being retried every FAILED_LEG_RETRY_SEC until the period ends,
        # uncapped, and is never mislabelled as "lost from" a call it was
        # never in.
        from sentinel.orchestrator import (
            FAILED_LEG_RETRY_SEC,
            MIDCALL_REDIAL_ATTEMPTS,
        )

        alerter = FakeAlerter()
        orch, _codec, db, _log, pexip = self._orch(joins=False,
                                                   alerter=alerter)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()

        passes = MIDCALL_REDIAL_ATTEMPTS + 2
        for _ in range(passes):
            orch.monitor_session(sid, background=False)
            orch.sleep(FAILED_LEG_RETRY_SEC + 1)

        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertFalse(leg.recovery_exhausted)
        self.assertEqual(leg.redials, passes)
        self.assertEqual(len(pexip.dialouts), passes)
        titles = [t for t, _m in alerter.alerts]
        self.assertNotIn("External Site Lost From Class", titles)
        db.close()

    def test_a_never_joined_site_is_not_retried_before_the_interval(self):
        orch, _codec, db, _log, pexip = self._orch(joins=False)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()

        orch.monitor_session(sid, background=False)      # first retry fires
        first = len(pexip.dialouts)
        # The failed verify loop already advanced the fake clock by
        # VERIFY_TIMEOUT_SEC (60s) — still inside FAILED_LEG_RETRY_SEC
        # (120s), so the next pass must not dial again yet.
        orch.monitor_session(sid, background=False)      # too soon
        self.assertEqual(len(pexip.dialouts), first)
        db.close()

    def test_left_early_is_recorded_but_never_read_as_a_failure(self):
        # auto_reconnect off (#114): the site leaving is logged as an event,
        # the leg is excluded from session state, and no alert fires.
        alerter = FakeAlerter()
        orch, _codec, db, _log, pexip = self._orch(alerter=alerter)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE,
                               auto_reconnect=False)
        pexip.external_present = False
        orch.monitor_session(sid, background=False)

        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertTrue(leg.dropped_by_operator)
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)
        kinds = [e[1] for e in db.fleet.device_events("University of Brightview")]
        self.assertIn("left_early", kinds)
        self.assertEqual([t for t, _m in alerter.alerts], [])
        db.close()

    def test_a_site_gone_after_restart_is_redialled(self):
        # A site gone after a restart is treated as one that drops live
        # (#410): the first monitor pass dials it at once.
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        orch = restart_orchestrator(orch)
        pexip.dialouts.clear()

        orch.restore_sessions()
        pexip.external_present = False

        orch.monitor_session(sid, background=False)
        self.assertEqual(pexip.dialouts,
                         [("12345", "12345678901@zoomcrc.com")])
        db.close()

    def test_a_restored_site_gone_without_auto_reconnect_left_early(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE,
                               auto_reconnect=False)
        orch = restart_orchestrator(orch)
        pexip.dialouts.clear()

        orch.restore_sessions()
        pexip.external_present = False
        orch.monitor_session(sid, background=False)
        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertTrue(leg.dropped_by_operator)
        # Room A is still in, so the class reads active, not degraded.
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)
        self.assertEqual(pexip.dialouts, [])
        db.close()

    # -- the last minutes of class (#444) ------------------------------

    def test_a_site_that_drops_in_the_last_five_minutes_is_left_out(self):
        alerter = FakeAlerter()
        orch, _codec, db, _log, pexip = self._orch(alerter=alerter)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()
        pexip.external_present = False

        orch.monitor_session(sid, background=False,
                             ends_in_sec=END_OF_CLASS_NO_REDIAL_SEC - 1)

        self.assertEqual(pexip.dialouts, [])
        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertTrue(leg.dropped_by_operator)
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)
        self.assertEqual(alerter.alerts, [])
        kinds = [e[1] for e in db.fleet.device_events("University of Brightview")]
        self.assertIn("left_early", kinds)
        self.assertNotIn("external_drop", kinds)
        db.close()

    def test_a_site_that_drops_before_the_last_five_minutes_is_redialled(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        pexip.dialouts.clear()
        pexip.external_present = False

        orch.monitor_session(sid, background=False,
                             ends_in_sec=END_OF_CLASS_NO_REDIAL_SEC + 1)

        self.assertEqual(pexip.dialouts,
                         [("12345", "12345678901@zoomcrc.com")])
        db.close()

    def test_a_site_still_retrying_is_not_retried_in_the_last_minutes(self):
        orch, _codec, db, _log, pexip = self._orch(joins=False)
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        state = leg_named(orch.session(sid), "University of Brightview").state
        pexip.dialouts.clear()

        orch.monitor_session(sid, background=False,
                             ends_in_sec=END_OF_CLASS_NO_REDIAL_SEC - 1)

        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg_named(orch.session(sid), "University of Brightview").state,
                         state)
        db.close()

    def test_a_restored_site_gone_in_the_last_minutes_is_left_out(self):
        orch, _codec, db, _log, pexip = self._orch()
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False, external_sites=self.SITE)
        orch = restart_orchestrator(orch)
        pexip.dialouts.clear()

        orch.restore_sessions()
        # No occurrence row behind this session, so the restored end is
        # set by hand: what _restored_end reads from a real occurrence.
        orch.session(sid).ends_at_mono = (orch.monotonic()
                                            + END_OF_CLASS_NO_REDIAL_SEC - 1)
        pexip.external_present = False
        orch.monitor_session(sid, background=False)

        leg = leg_named(orch.session(sid), "University of Brightview")
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertEqual(pexip.dialouts, [])
        db.close()


class PexipRoomAdoptionTests(unittest.TestCase):
    """A room Pexip dials is checked for in the conference before any
    re-dial (#424), the room counterpart of ExternalLegTests' #390 guard."""

    LIVE = {"id": "pex-live", "connect_time": "2026-09-28T08:00:06"}

    def _connected_room(self):
        pexip = FakePexip(sees_participants=True)
        orch, _codec, db, _log = make_orchestrator(
            pexip=pexip, auto_answer=True, dial_direction="pexip")
        sid = orch.connect_now(["Room A"], "12345@example.org",
                               background=False)
        pexip.dialouts.clear()
        leg = leg_named(orch.session(sid), "Room A")
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-dialout-1")
        # The leg's own participant is gone, so the monitor reads a drop.
        pexip.get_participant = (
            lambda pid: dict(self.LIVE) if pid == "pex-live" else None)
        return orch, db, pexip, sid, leg

    def test_a_room_dial_whose_response_is_lost_leaves_one_room_leg(self):
        # The node placed the call and the response was lost (#399), so
        # attempt 1 raised. Attempt 2 finds the room live and keeps it
        # rather than ringing it again mid-lesson.
        node = LossyDialNode()
        with mock.patch.object(http_module, "urlopen", node.urlopen):
            pexip = PexipClient(PexipConfig(address="https://pexip.example",
                                            username="u", password="p"),
                                sleep_fn=lambda _s: None)
            orch, codec, db, _log = make_orchestrator(
                pexip=pexip, auto_answer=True, dial_direction="pexip")
            sid = orch.connect_now(["Room A"], "12345@example.org",
                                   background=False)
            leg = leg_named(orch.session(sid), "Room A")

        self.assertEqual(node.dial_posts, 1)
        self.assertEqual(list(node.participants), ["pex-1"])
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-1")
        self.assertTrue(leg.pexip_verified)
        self.assertEqual(codec.dialed, [])
        db.close()

    def test_recovery_adopts_a_room_already_in_the_conference(self):
        orch, db, pexip, sid, leg = self._connected_room()
        pexip.find_participant = lambda _conference, hints: (
            dict(self.LIVE) if "18101@example.org" in hints else None)

        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["recovered"], ["Room A"])
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(leg.pexip_participant_id, "pex-live")
        self.assertEqual(leg.redials, 0)

        # Adopted by id, so the next pass sees it as live and does nothing.
        result = orch.monitor_session(sid, background=False)
        self.assertEqual((result["recovered"], result["lost"]), ([], []))
        self.assertEqual(pexip.dialouts, [])
        db.close()

    def test_recovery_does_not_dial_a_room_blind_when_pexip_cannot_be_asked(self):
        orch, db, pexip, sid, leg = self._connected_room()

        def boom(_conference, _hints):
            raise RuntimeError("management node unreachable")
        pexip.find_participant = boom

        result = orch.monitor_session(sid, background=False)
        self.assertEqual(result["lost"], ["Room A"])
        self.assertEqual(pexip.dialouts, [])
        self.assertEqual(leg.state, LEG_RETRYING)
        self.assertIn("re-dial held", leg.error)
        self.assertEqual(leg.redials, 0)
        db.close()

    def test_a_ringing_room_participant_is_not_adopted(self):
        # No connect_time: the room has not answered, so it is not in the
        # class and the re-dial goes ahead.
        orch, db, pexip, sid, _leg = self._connected_room()
        pexip.find_participant = lambda _conference, _hints: {
            "id": "pex-ringing", "connect_time": None}

        orch.monitor_session(sid, background=False)
        self.assertEqual(pexip.dialouts, [("12345", "18101@example.org")])
        db.close()

    def test_the_board_redial_still_dials_a_room_pexip_shows_live(self):
        orch, db, pexip, sid, _leg = self._connected_room()
        pexip.find_participant = lambda _conference, _hints: dict(self.LIVE)

        orch.redial_leg(sid, "Room A", background=False)
        self.assertEqual(pexip.dialouts, [("12345", "18101@example.org")])
        db.close()


class ManagementNode(PexipClient):
    """A real PexipClient over a fake Management Node with one VMR, 60009.
    Status queries filter on the conference *name*, as the live node does,
    so a query by a stale or unresolved name lists nothing. Before
    `down_until` (on the orchestrator's clock) everything but a dial fails."""

    def __init__(self):
        super().__init__(PexipConfig(address="https://pexip.example",
                                     username="u", password="p",
                                     system_location="loc"))
        self.clock = lambda: 0.0
        self.down_until = None
        self.conf = {"id": 7, "name": "French 3",
                     "aliases": [{"alias": "60009"},
                                 {"alias": "60009@example.org"}]}
        self.live = None            # the running conference's name
        self.legs = []
        self.dialouts = []
        self.ended = []

    def _request(self, method, path, params=None, body=None, retry=True):
        params = params or {}
        if path == "/api/admin/command/v1/participant/dial/":
            self.dialouts.append(body["conference_alias"])
            self.live = self.conf["name"]
            pid = f"pex-zoom-{len(self.dialouts)}"
            self.legs.append({"id": pid, "connect_time": "2026-09-28T08:00:06",
                              "destination_alias": f"sip:{body['destination']}"})
            return {"status": "success", "data": {"participant_id": pid}}
        if self.down_until is not None and self.clock() < self.down_until:
            raise PexipError(f"{method} {path} -> HTTP 503")
        if path == "/api/admin/configuration/v1/conference/":
            return {"objects": [dict(self.conf)]}
        if path == "/api/admin/configuration/v1/conference/7/":
            self.conf.update(body)
            return {}
        if path == "/api/admin/status/v1/conference/":
            live = self.live and params.get("name") == self.live
            return {"objects": [{"id": "live-7"}] if live else []}
        if path == "/api/admin/status/v1/participant/":
            live = self.live and params.get("conference") == self.live
            return {"objects": list(self.legs) if live else []}
        if path.startswith("/api/admin/status/v1/participant/"):
            pid = path.rstrip("/").rsplit("/", 1)[-1]
            for leg in self.legs:
                if leg["id"] == pid:
                    return dict(leg)
            raise PexipError(f"GET {path} -> HTTP 404")
        if path == "/api/admin/command/v1/conference/disconnect/":
            self.ended.append(body["conference_id"])
            self.live, self.legs = None, []
            return {"status": "success"}
        raise AssertionError(f"unexpected {method} {path}")


class AliasCacheTests(unittest.TestCase):
    """The real alias -> name lookup under the orchestrator (#397, #398): a
    conference name that is stale or unresolved must never read as "the
    Zoom leg is not there"."""

    SITE = [{"site": "Maplecrest (Zoom)", "kind": "external",
             "destination": "91234567802@zoomcrc.com"}]

    def setUp(self):
        self.node = ManagementNode()
        self.orch, _codec, self.db, _log = make_orchestrator(pexip=self.node)
        self.addCleanup(self.db.close)
        self.node.clock = self.orch.monotonic

    def _run_class(self):
        return self.orch.connect_now([], "60009@example.org",
                                     background=False,
                                     external_sites=self.SITE)

    def test_teardown_ends_a_conference_renamed_since_the_last_class(self):
        # #397. Monday's class resolves 60009 -> "French 3" and caches it.
        self.db.schedule.claim_bridged_alias("French 3", "60009")
        materializer = Materializer(self.db)
        materializer.sync_vmrs(self.node)
        self.assertEqual(self.orch.teardown(self._run_class()), [])

        # Renamed in the series editor; the scheduler's materialize pass
        # PATCHes the new name through the orchestrator's own client.
        self.db.schedule.claim_bridged_alias("Spanish III", "60009",
                                             previous_name="French 3")
        materializer.sync_vmrs(self.orch.pexip)
        self.assertEqual(self.node.conf["name"], "Spanish III")

        # Tuesday: the conference is ended, not left up with the Zoom leg.
        self.assertEqual(self.orch.teardown(self._run_class()), [])
        self.assertEqual(self.node.ended, ["live-7", "live-7"])

    def test_a_failed_listing_does_not_dial_a_second_external_leg(self):
        # #398. Cold cache, and the API is down until t=65: the Zoom dial is
        # accepted, but attempt 1 cannot see it join.
        self.node.down_until = 65
        # A room's lookup on the same client fails first. The throttle runs on
        # the real clock, so its window is still open when attempt 2 asks at
        # t=70, as it is after a lookup that fails at t=45.
        with self.assertRaises(PexipError):
            self.node.participants("60009")
        sid = self._run_class()

        self.assertEqual(self.node.dialouts, ["60009"])
        [leg] = self.db.calls.session_legs(sid)
        self.assertIn("cleanup is unconfirmed", leg["last_error"])
        self.assertEqual(leg['pexip_participant_id'], 'pex-zoom-1')

    def test_a_teardown_after_a_failed_listing_records_a_failure(self):
        # #398. The class is up and nothing has resolved 60009 yet. A quality
        # read during a blip fails the listing; the node is back for the bell.
        sid = self._run_class()
        self.node.down_until = self.orch.monotonic() + 5
        with self.assertRaises(PexipError):
            self.node.participants("60009")
        self.orch.sleep(10)

        failures = self.orch.teardown(sid)
        self.assertEqual([name for name, _error in failures], ["pexip"])


class LateVerificationTests(unittest.TestCase):
    """#230: Pexip is asked to confirm a leg once, the instant the *codec*
    says Connected, and the participant is not always listed by then. Two
    rooms dialled into one VMR were seen 113 ms apart on 2026-08-10; the
    second wore "unconfirmed by Pexip" for the whole class while the node
    listed it throughout. The monitor re-asks until it converges."""

    def _counting_pexip(self):
        """A FakePexip that starts blind and counts every lookup, so a test
        can assert both that re-asking happens and that it stops."""
        pexip = FakePexip(sees_participants=False)
        pexip.lookups = 0
        find, get = pexip.find_participant, pexip.get_participant

        def counted_find(conference, hints):
            pexip.lookups += 1
            return find(conference, hints)

        def counted_get(participant_id):
            pexip.lookups += 1
            return get(participant_id)

        pexip.find_participant = counted_find
        pexip.get_participant = counted_get
        return pexip

    def _connected_but_unverified(self):
        pexip = self._counting_pexip()
        orch, codec, db, log = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=1, background=False)
        leg = leg_named(orch.session(sid), "Room A")
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertFalse(leg.pexip_verified, "precondition: the race happened")
        return orch, codec, pexip, db, log, sid, leg

    def test_a_participant_that_appears_late_is_confirmed_on_the_next_pass(self):
        orch, _codec, pexip, db, _log, sid, leg = self._connected_but_unverified()

        pexip.sees = True                      # the node lists it a moment later
        orch.monitor_session(sid, background=False)

        self.assertTrue(leg.pexip_verified)
        persisted = {leg["device_name"]: leg for leg in db.calls.session_legs(sid)}
        self.assertEqual(persisted["Room A"]["pexip_verified"], 1,
                         "the flip must reach the board, not just memory")
        db.close()

    def test_the_room_is_not_re_dialled_to_fix_a_reporting_gap(self):
        # The leg is in the call. Re-confirming must never look like recovery:
        # no redial, no drop event, and the class stays active.
        orch, codec, pexip, db, _log, sid, _leg = self._connected_but_unverified()
        dialled_before = len(codec.dialed)

        pexip.sees = True
        result = orch.monitor_session(sid, background=False)

        self.assertEqual(len(codec.dialed), dialled_before)
        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)
        kinds = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertNotIn("mid_call_drop", kinds)
        self.assertNotIn("mid_call_redial", kinds)
        db.close()

    def test_a_leg_pexip_cannot_confirm_stops_being_asked(self):
        # A node that is down, or an alias that will never match, must not
        # turn every monitor pass for the rest of the period into a lookup.
        orch, _codec, pexip, db, _log, sid, leg = self._connected_but_unverified()
        pexip.lookups = 0

        for _ in range(8):
            orch.monitor_session(sid, background=False)

        self.assertFalse(leg.pexip_verified)
        self.assertEqual(pexip.lookups, VERIFY_RECHECK_ATTEMPTS)
        db.close()

    def test_an_already_verified_leg_is_never_re_asked(self):
        pexip = FakePexip()
        orch, codec, db, _log = make_orchestrator(pexip=pexip)
        codec.set("Room A")
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               background=False)
        leg = leg_named(orch.session(sid), "Room A")
        self.assertTrue(leg.pexip_verified)

        asked = []
        pexip.get_participant = lambda pid: asked.append(pid)
        pexip.find_participant = lambda conf, hints: asked.append(hints)
        orch.monitor_session(sid, background=False)

        self.assertEqual(asked, [])
        db.close()


if __name__ == "__main__":
    unittest.main()
