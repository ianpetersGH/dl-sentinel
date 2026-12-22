"""Comprehensive unit tests for Pexip-initiated dial-out (Issue #338).

Covers:
1. Global default startup via Pexip dial-out (no codec.dial called).
2. Codec auto-answer and verification via Pexip participant ID and connect_time.
3. Ineligible room failure (missing SIP URI, auto_answer=False) with actionable errors and NO codec fallback.
4. Unanswered dial-out clears stranded participant and fails without codec fallback.
5. Mid-class recovery uses Pexip dial-out, recording dialout_redial and dialout_recovered.
6. Manual redial uses Pexip dial-out.
7. Disconnect leg calls pexip.disconnect_participant when codec_call_id is None.
8. Session disconnect and teardown.
9. Session restore from DB preserves dial_direction and verifies via Pexip.
10. Direct external classes strictly remain codec outbound dialing.
"""

from pathlib import Path
import unittest
from unittest import mock

from fixtures import leg_named, make_config
from helpers import FakeCodec, FakePexip, fast_clock
from sentinel.config import DeviceConfig, SentinelConfig
from sentinel.constants import (
    DEFAULT_DIAL_DIRECTION,
    DIAL_DIRECTION_CODEC,
    DIAL_DIRECTION_PEXIP,
)
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_DISCONNECTED,
    LEG_FAILED,
    LEG_RETRYING,
    Orchestrator,
    ROOM_DIALOUT_ROLE,
    SESSION_ACTIVE,
    SESSION_FAILED,
)


def make_dialout_orchestrator(pexip=None, alerter=None, auto_answer=True,
                              dial_direction=None, sip_uris=None):
    if sip_uris is None:
        sip_uris = {
            "Room A": "18101@example.org",
            "Room B": "18102@example.org",
        }
    cfg_kwargs = {
        "devices": [
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri=sip_uris.get("Room A", ""), auto_answer=auto_answer),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri=sip_uris.get("Room B", ""), auto_answer=auto_answer),
        ]
    }
    if dial_direction is not None:
        cfg_kwargs["dial_direction"] = dial_direction
    config = make_config(**cfg_kwargs)

    codec = FakeCodec()
    codec.set("Room A")
    codec.set("Room B")
    db = DB(Path(":memory:"))
    log = []
    sleep_fn, monotonic_fn = fast_clock()
    orch = Orchestrator(config, codec, db, log.append, alerter=alerter,
                        pexip_client=pexip, sleep_fn=sleep_fn,
                        monotonic_fn=monotonic_fn)
    return orch, codec, db, log


class PexipDialoutOrchestratorTest(unittest.TestCase):

    def test_default_config_dial_direction_is_pexip(self):
        self.assertEqual(DEFAULT_DIAL_DIRECTION, "pexip")
        config = SentinelConfig()
        self.assertEqual(config.dial_direction, "pexip")

    def test_pexip_dialout_happy_path_all_legs_connected(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)

        sid = orch.connect_now(["Room A", "Room B"], "12345@example.org",
                               background=False)
        snap = orch.sessions_snapshot()[0]

        self.assertEqual(snap["id"], sid)
        self.assertEqual(snap["state"], SESSION_ACTIVE)
        self.assertEqual(snap["dial_direction"], DIAL_DIRECTION_PEXIP)

        # Codec was NEVER called to dial
        self.assertEqual(len(codec.dialed), 0)

        # Pexip dial-out was invoked for both rooms
        self.assertEqual(len(fake_pexip.dialouts), 2)
        self.assertIn(("12345", "18101@example.org"), fake_pexip.dialouts)
        self.assertIn(("12345", "18102@example.org"), fake_pexip.dialouts)

        # Correct chair role was passed
        for _dest, role in fake_pexip.dialout_roles:
            self.assertEqual(role, ROOM_DIALOUT_ROLE)

        # Both legs connected, verified via Pexip, no codec call ID
        for leg in snap["legs"]:
            self.assertEqual(leg["state"], LEG_CONNECTED)
            self.assertEqual(leg["dial_direction"], DIAL_DIRECTION_PEXIP)
            self.assertTrue(leg["pexip_verified"])
            self.assertIsNone(leg["codec_call_id"])
            self.assertEqual(leg["pexip_participant_id"], "pex-dialout-1")

        # Events recorded in DB
        events_a = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dialout_attempt", events_a)
        self.assertIn("dialout_ok", events_a)

        db.close()

    def test_pexip_dialout_missing_sip_uri_fails_without_fallback(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(
            pexip=fake_pexip, sip_uris={"Room A": "", "Room B": "18102@example.org"})

        orch.connect_now(["Room A"], "12345@example.org", occurrence_id=1, background=False)
        snap = orch.sessions_snapshot()[0]

        self.assertEqual(snap["state"], SESSION_FAILED)
        leg_a = snap["legs"][0]
        self.assertEqual(leg_a["state"], LEG_FAILED)
        self.assertIn("no SIP URI configured", leg_a["error"])

        # Codec must NEVER be dialed
        self.assertEqual(len(codec.dialed), 0)
        self.assertEqual(len(fake_pexip.dialouts), 0)

        events_a = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dialout_fail", events_a)
        self.assertNotIn("dial_attempt", events_a)

        db.close()

    def test_pexip_dialout_auto_answer_false_fails_without_fallback(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(
            pexip=fake_pexip, auto_answer=False)

        orch.connect_now(["Room A"], "12345@example.org", occurrence_id=1, background=False)
        snap = orch.sessions_snapshot()[0]

        self.assertEqual(snap["state"], SESSION_FAILED)
        leg_a = snap["legs"][0]
        self.assertEqual(leg_a["state"], LEG_FAILED)
        self.assertIn("does not auto-answer", leg_a["error"])

        # Codec must NEVER be dialed
        self.assertEqual(len(codec.dialed), 0)
        self.assertEqual(len(fake_pexip.dialouts), 0)

        events_a = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dialout_fail", events_a)
        self.assertNotIn("dial_attempt", events_a)

        db.close()

    def test_pexip_dialout_unconfigured_pexip_fails_without_fallback(self):
        orch, codec, db, _ = make_dialout_orchestrator(pexip=None)

        orch.connect_now(["Room A"], "12345@example.org", occurrence_id=1, background=False)
        snap = orch.sessions_snapshot()[0]

        self.assertEqual(snap["state"], SESSION_FAILED)
        leg_a = snap["legs"][0]
        self.assertEqual(leg_a["state"], LEG_FAILED)
        self.assertIn("Pexip is not configured", leg_a["error"])

        # Codec must NEVER be dialed
        self.assertEqual(len(codec.dialed), 0)

        db.close()

    def test_pexip_dialout_unanswered_clears_participant_and_fails_without_fallback(self):
        fake_pexip = FakePexip(sees_participants=True)
        fake_pexip.answers = False  # room rings but does not pick up
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)

        orch.connect_now(["Room A"], "12345@example.org", occurrence_id=1, background=False)
        snap = orch.sessions_snapshot()[0]

        self.assertEqual(snap["state"], SESSION_FAILED)
        leg_a = snap["legs"][0]
        self.assertEqual(leg_a["state"], LEG_FAILED)
        self.assertIn("room did not answer", leg_a["error"])

        # Codec must NEVER be dialed
        self.assertEqual(len(codec.dialed), 0)

        # Unanswered participant should have been disconnected
        self.assertIn("pex-dialout-1", fake_pexip.participant_disconnects)

        events_a = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dialout_fail", events_a)

        db.close()

    def test_pexip_dialout_midclass_recovery_redials_via_pexip(self):
        class _Wire(FakePexip):
            def __init__(self):
                super().__init__(sees_participants=True)
                self.live_ids = set()
                self._next_id = 1

            def dial_out(self, conference_alias, destination, **kw):
                super().dial_out(conference_alias, destination, **kw)
                pid = f"pex-dialout-{self._next_id}"
                self._next_id += 1
                self.live_ids.add(pid)
                return pid

            def get_participant(self, participant_id):
                return ({"id": participant_id,
                         "connect_time": "2026-07-29T12:00:00"}
                        if participant_id in self.live_ids else None)

            def find_participant(self, conference, hints):
                return {"id": next(iter(self.live_ids))} if self.live_ids else None

        pexip = _Wire()
        orch, codec, db, _ = make_dialout_orchestrator(pexip=pexip)

        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)
        snap = orch.sessions_snapshot()[0]
        self.assertEqual(snap["legs"][0]["state"], LEG_CONNECTED)
        self.assertEqual(snap["legs"][0]["pexip_participant_id"], "pex-dialout-1")

        # Room drops on Pexip
        pexip.live_ids.clear()
        res = orch.monitor_session(sid, background=False)

        self.assertEqual(res["recovered"], ["Room A"])
        leg = next(candidate for candidate in db.calls.session_legs(sid) if candidate["device_name"] == "Room A")
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertEqual(leg["pexip_participant_id"], "pex-dialout-2")

        # Codec was never dialed during initial connect or recovery
        self.assertEqual(len(codec.dialed), 0)

        # Pexip dial-out was called twice (initial + recovery)
        self.assertEqual(len(pexip.dialouts), 2)

        events_a = [e[1] for e in db.fleet.device_events("Room A")]
        self.assertIn("dialout_redial", events_a)
        self.assertIn("dialout_recovered", events_a)

        db.close()

    def test_pexip_dialout_manual_redial(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)

        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)
        self.assertEqual(len(fake_pexip.dialouts), 1)

        orch.redial_leg(sid, "Room A", background=False)

        self.assertEqual(len(codec.dialed), 0)
        self.assertEqual(len(fake_pexip.dialouts), 2)
        self.assertEqual(fake_pexip.dialouts[1], ("12345", "18101@example.org"))

        db.close()

    def test_pexip_dialout_disconnect_leg(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)

        sid = orch.connect_now(["Room A", "Room B"], "12345@example.org", background=False)
        self.assertEqual(len(fake_pexip.participant_disconnects), 0)

        orch.disconnect_leg(sid, "Room A")

        # Disconnect called on Pexip participant
        self.assertIn("pex-dialout-1", fake_pexip.participant_disconnects)
        # Codec disconnect_call was not called because codec_call_id is None
        self.assertEqual(len(codec.disconnected), 0)

        snap = orch.sessions_snapshot()[0]
        leg_a = next(leg for leg in snap["legs"] if leg["device_name"] == "Room A")
        leg_b = next(leg for leg in snap["legs"] if leg["device_name"] == "Room B")
        self.assertEqual(leg_a["state"], LEG_DISCONNECTED)
        self.assertEqual(leg_b["state"], LEG_CONNECTED)

        db.close()

    def test_pexip_dialout_session_disconnect(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)

        sid = orch.connect_now(["Room A", "Room B"], "12345@example.org", background=False)
        orch.disconnect(sid, background=False)

        # Conference was disconnected
        self.assertIn("12345", fake_pexip.conference_disconnects)

        db.close()

    def test_direct_external_class_uses_codec_even_when_default_is_pexip(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(
            pexip=fake_pexip, dial_direction="pexip")

        # Connect a direct external class (Zoom CRC)
        orch.connect_now(
            ["Room A"], "123456789@zoomcrc.com",
            destination_kind=KIND_EXTERNAL,
            background=False,
        )
        snap = orch.sessions_snapshot()[0]

        # Session and leg must use codec dial direction
        self.assertEqual(snap["dial_direction"], DIAL_DIRECTION_CODEC)
        leg_a = snap["legs"][0]
        self.assertEqual(leg_a["dial_direction"], DIAL_DIRECTION_CODEC)
        self.assertEqual(leg_a["state"], LEG_CONNECTED)

        # Codec WAS called
        self.assertEqual(len(codec.dialed), 1)
        self.assertEqual(codec.dialed[0], ("Room A", "123456789@zoomcrc.com"))

        # Pexip dial-out was NOT called
        self.assertEqual(len(fake_pexip.dialouts), 0)

        db.close()

    def test_restore_sessions_preserves_pexip_dial_direction(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)

        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)

        # Create new orchestrator on same db to simulate restart
        log = []
        sleep_fn, monotonic_fn = fast_clock()
        orch2 = Orchestrator(orch.config, codec, db, log.append,
                             pexip_client=fake_pexip, sleep_fn=sleep_fn,
                             monotonic_fn=monotonic_fn)
        restored = orch2.restore_sessions()

        self.assertEqual(len(restored), 1)
        sess = orch2.session(sid)
        self.assertEqual(sess.dial_direction, DIAL_DIRECTION_PEXIP)
        leg = sess.legs[0]
        self.assertEqual(leg.dial_direction, DIAL_DIRECTION_PEXIP)
        self.assertEqual(leg.pexip_participant_id, "pex-dialout-1")
        # Restored legs start unverified until the first monitor pass
        self.assertFalse(leg.pexip_verified)

        orch2.monitor_session(sid, background=False)
        self.assertTrue(leg.pexip_verified)

        db.close()

    def test_recovery_of_a_pexip_leg_never_falls_back_to_codec_dial(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(pexip=fake_pexip)
        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)
        session = orch.session(sid)
        leg = leg_named(session, "Room A")

        # Removing the current client does not rebind a live session.
        orch.pexip = None
        orch.redial_leg(sid, "Room A", background=False)
        self.assertEqual(leg.state, LEG_CONNECTED)
        self.assertEqual(codec.dialed, [])
        # Actual failure of its captured client still cannot fall back to
        # a codec dial into a different transport.
        with mock.patch.object(fake_pexip, 'dial_out', side_effect=OSError('node unavailable')):
            orch.redial_leg(sid, "Room A", background=False)
        self.assertEqual(leg.state, LEG_RETRYING)
        self.assertIn("node unavailable", leg.error)
        self.assertEqual(codec.dialed, [])
        db.close()

    def test_manual_redial_with_a_direction_persists_it_on_the_leg(self):
        fake_pexip = FakePexip(sees_participants=True)
        orch, codec, db, _ = make_dialout_orchestrator(
            pexip=fake_pexip, dial_direction=DIAL_DIRECTION_CODEC)
        sid = orch.connect_now(["Room A"], "12345@example.org", background=False)
        self.assertEqual(len(codec.dialed), 1)
        self.assertEqual(fake_pexip.dialouts, [])

        orch.redial_leg(sid, "Room A", background=False,
                        direction=DIAL_DIRECTION_PEXIP)
        self.assertEqual(len(codec.dialed), 1)          # no second codec Dial
        self.assertEqual(len(fake_pexip.dialouts), 1)
        leg = next(candidate for candidate in db.calls.session_legs(sid) if candidate["device_name"] == "Room A")
        self.assertEqual(leg["dial_direction"], DIAL_DIRECTION_PEXIP)
        self.assertEqual(leg["state"], LEG_CONNECTED)
        db.close()


if __name__ == "__main__":
    unittest.main()
