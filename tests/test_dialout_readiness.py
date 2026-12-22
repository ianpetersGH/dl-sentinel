"""Dial-out readiness as a tri-state (#30 Phase 3).

The load-bearing case is the regression at the bottom of this file. Two
studio rooms are configured, registered, auto-answering,
sit on a subnet whose other rooms connect in two seconds, and cannot be rung.
No observable property distinguishes them from working rooms, so any test
here that lets a room reach VERIFIED without a recorded dial is testing the
wrong thing.
"""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sentinel.config import DeviceConfig
from sentinel.dialout_probe import (
    PROBE_CONNECTED,
    PROBE_ERROR,
    PROBE_NO_PARTICIPANT,
    PROBE_REFUSED,
    PROBE_STUCK_CONNECTING,
)
from sentinel.readiness import (
    DIALOUT_PROBE_FRESH_SEC,
    READINESS_BLOCKED,
    READINESS_UNPROVEN,
    READINESS_VERIFIED,
)
from sentinel.db import DB
from sentinel.readiness import compute_class_readiness


def _room(name, **kw):
    kw.setdefault("school", "Local")
    kw.setdefault("ip", "10.20.32.56")
    kw.setdefault("sip_uri", "90021@example.org")
    kw.setdefault("auto_answer", True)
    return DeviceConfig(name=name, **kw)


def _probe(outcome, ts):
    return {"outcome": outcome, "ts": ts.isoformat(), "participant_id": "pid-1"}


class DialoutReadinessTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 7, 29, 8, 45, tzinfo=timezone.utc)
        self.devices = [_room("STC Studio Room")]
        self.fleet = {"STC Studio Room": {"status": "OK"}}

    def readiness(self, probes=None, **kw):
        return compute_class_readiness(
            participants=["STC Studio Room"],
            vmr_alias="7001",
            fleet=kw.pop("fleet", self.fleet),
            config_devices=kw.pop("devices", self.devices),
            known_vmr_aliases={"7001"},
            dialout_probes=probes,
            now=self.now,
            registered_aliases=kw.pop("registered_aliases", None),
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None,
        )

    def test_no_probe_is_unproven_not_verified(self):
        """The default is a non-claim. Absence of evidence is not evidence."""
        res = self.readiness()
        self.assertEqual(res["dialout_state"], READINESS_UNPROVEN)
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)
        self.assertEqual(res["dialout_warnings"], [])

    def test_unprobed_room_does_not_warn(self):
        """Never probed is the resting state of a healthy fleet; warning about
        it would make the warning list useless from day one."""
        self.assertEqual(self.readiness()["dialout_warnings"], [])

    def test_fresh_success_verifies(self):
        probes = {"STC Studio Room": _probe(PROBE_CONNECTED,
                                          self.now - timedelta(hours=2))}
        res = self.readiness(probes)
        self.assertEqual(res["dialout_state"], READINESS_VERIFIED)
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_VERIFIED)

    def test_legacy_success_has_unknown_elapsed_age(self):
        probe = _probe(PROBE_CONNECTED, self.now.replace(tzinfo=None))
        self.assertEqual(self.readiness({"STC Studio Room": probe})["dialout_state"],
                         READINESS_UNPROVEN)

    def test_stale_success_decays_to_unproven(self):
        """A room that connected once can stop answering later. A success
        has a shelf life."""
        stale = self.now - timedelta(seconds=DIALOUT_PROBE_FRESH_SEC + 60)
        res = self.readiness({"STC Studio Room": _probe(PROBE_CONNECTED, stale)})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)

    def test_failed_probe_blocks_and_says_why(self):
        for outcome in (PROBE_STUCK_CONNECTING, PROBE_NO_PARTICIPANT):
            with self.subTest(outcome=outcome):
                res = self.readiness(
                    {"STC Studio Room": _probe(outcome, self.now - timedelta(minutes=5))})
                self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
                self.assertEqual(res["dialout_state"], READINESS_BLOCKED)
                self.assertTrue(any(outcome in w for w in res["dialout_warnings"]))

    def test_a_refused_dial_is_not_evidence_about_the_room(self):
        """`refused` describes the request, not the room.

        The probe records it whenever `dial_out` raises, which includes a
        Management Node that cannot be reached at all — so one sweep run
        against a node that was down would block the entire fleet, on file,
        for as long as nobody reprobed. The only refusals already in the
        ledger are two HTTP 400s, one of them against a room that works
        (§6.5), and §6.6 settles it: read the detail, not the class. The
        room-specific refusal (Eastfield Valley) is caught by the live
        registration check in tier 1, which needs no probe at all.
        """
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_REFUSED,
                                     self.now - timedelta(minutes=5))})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)
        self.assertEqual(res["dialout_warnings"], [])

    def test_a_probe_that_could_not_complete_is_not_a_verdict(self):
        """`error` means the probe broke, not the room — the observation loop
        lost the Management Node partway through. Reading it as a demonstrated
        failure blocks a room on the health of the probe."""
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_ERROR,
                                     self.now - timedelta(minutes=5))})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)
        self.assertEqual(res["dialout_warnings"], [])

    def test_a_refused_dial_does_not_shield_a_config_problem_either(self):
        """Carrying no verdict means falling through to the config checks, not
        short-circuiting to UNPROVEN — the same rule a stale success follows."""
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_REFUSED,
                                     self.now - timedelta(minutes=5))},
            devices=[_room("STC Studio Room", sip_uri="")])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
        self.assertIn("no SIP URI", res["dialout_warnings"][0])

    def test_missing_sip_uri_blocks_dialout(self):
        res = self.readiness(devices=[_room("STC Studio Room", sip_uri="")])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
        self.assertIn("no SIP URI", res["dialout_warnings"][0])

    def test_no_auto_answer_blocks_dialout(self):
        res = self.readiness(devices=[_room("STC Studio Room", auto_answer=False)])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
        self.assertIn("auto-answer", res["dialout_warnings"][0])

    def test_dialout_problems_do_not_block_the_class(self):
        """A room that cannot be dialled out to can still dial in itself, and
        dial-in is the primary path — so `ready` stays true and #97 does not
        page anyone over a degraded fallback."""
        res = self.readiness(devices=[_room("STC Studio Room", auto_answer=False)])
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])
        self.assertTrue(res["dialout_warnings"])

    def test_a_successful_dial_outranks_a_config_that_says_it_cannot_answer(self):
        """Two rooms whose config contradicts a successful dial.

        Both carry `auto_answer: false` from an import that never established
        the real value; both codecs report AutoAnswer On and both were watched
        connecting. Checking config first reported them `blocked` minutes
        after a successful dial — a passive claim overruling direct evidence,
        which is the exact failure this model exists to prevent.
        """
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_CONNECTED,
                                     self.now - timedelta(minutes=5))},
            devices=[_room("STC Studio Room", auto_answer=False)])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_VERIFIED)
        self.assertEqual(res["dialout_warnings"], [])

    def test_a_stale_success_does_not_shield_a_config_problem(self):
        """Evidence outranks config only while it is still evidence. Once the
        success has expired, a room whose SIP URI has since been removed is
        blocked on the config again rather than coasting on history."""
        stale = self.now - timedelta(seconds=DIALOUT_PROBE_FRESH_SEC + 60)
        res = self.readiness({"STC Studio Room": _probe(PROBE_CONNECTED, stale)},
                             devices=[_room("STC Studio Room", sip_uri="")])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
        self.assertIn("no SIP URI", res["dialout_warnings"][0])

    def test_a_down_room_is_blocked_even_with_a_fresh_success(self):
        """Live state outranks the probe in the other direction: a room that
        is DOWN right now is down, whatever it did an hour ago."""
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_CONNECTED,
                                     self.now - timedelta(minutes=5))},
            fleet={"STC Studio Room": {"status": "DOWN"}})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)

    def test_a_busy_room_is_blocked_even_with_a_fresh_success(self):
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_CONNECTED,
                                     self.now - timedelta(minutes=5))},
            fleet={"STC Studio Room": {"status": "IN_CALL"}})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)

    def test_a_failed_probe_still_beats_a_healthy_looking_config(self):
        """The ETC direction — config says fine, the dial says otherwise."""
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_NO_PARTICIPANT,
                                     self.now - timedelta(minutes=5))})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)

    def test_no_live_registration_blocks(self):
        """Eastfield Valley: registered only on a node the deployment no longer
        has. Pexip refuses the dial outright with no participant_id, so this
        is knowable without ringing anything."""
        res = self.readiness(registered_aliases=set())
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
        self.assertIn("no live registration", res["dialout_warnings"][0])

    def test_a_live_registration_alone_does_not_verify(self):
        """The other half of the asymmetry, and the one that matters: seven
        rooms are registered on the current node and cannot be rung."""
        res = self.readiness(registered_aliases={"90021@example.org"})
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)

    def test_registration_check_is_case_insensitive(self):
        res = self.readiness(registered_aliases={"90021@EXAMPLE.ORG".lower()},
                             devices=[_room("STC Studio Room",
                                            sip_uri="  90021@Example.org  ")])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)

    def test_unknown_registrations_skip_the_check_entirely(self):
        """None means Pexip was never reached. Blocking the whole fleet
        because the Management Node is down would be a worse answer than
        saying nothing — the same reason known_vmr_aliases defaults this way."""
        res = self.readiness(registered_aliases=None)
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)
        self.assertEqual(res["dialout_warnings"], [])

    def test_missing_registration_outranks_a_fresh_success(self):
        """Live Pexip state beats a past dial, for the same reason DOWN does:
        a room that connected on Tuesday cannot be dialled today if its
        registration has lapsed since."""
        res = self.readiness(
            {"STC Studio Room": _probe(PROBE_CONNECTED,
                                     self.now - timedelta(minutes=5))},
            registered_aliases=set())
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)

    def test_a_room_with_no_sip_uri_reports_that_instead(self):
        """Both are true of such a room; "no SIP URI" is the actionable one."""
        res = self.readiness(registered_aliases=set(),
                             devices=[_room("STC Studio Room", sip_uri="")])
        self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_BLOCKED)
        self.assertIn("no SIP URI", res["dialout_warnings"][0])

    def test_down_room_still_blocks_the_class(self):
        res = self.readiness(fleet={"STC Studio Room": {"status": "DOWN"}})
        self.assertFalse(res["ready"])
        self.assertEqual(res["dialout_state"], READINESS_BLOCKED)

    def test_class_verified_only_when_every_room_is(self):
        devices = [_room("STC Studio Room"), _room("Riverbend CSD Room 1")]
        fleet = {"STC Studio Room": {"status": "OK"},
                 "Riverbend CSD Room 1": {"status": "OK"}}
        probes = {"Riverbend CSD Room 1": _probe(PROBE_CONNECTED,
                                               self.now - timedelta(hours=1))}
        res = compute_class_readiness(
            participants=["STC Studio Room", "Riverbend CSD Room 1"],
            vmr_alias="7001", fleet=fleet, config_devices=devices,
            known_vmr_aliases={"7001"}, dialout_probes=probes, now=self.now,
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None)
        self.assertEqual(res["dialout_state"], READINESS_UNPROVEN)


class UndetectableFaultRoomsTest(unittest.TestCase):
    """The two rooms that must never come back green.

    Everything a passive check can see is healthy for these rooms. That is
    precisely the point: this asserts the readiness model refuses to claim
    reachability rather than asserting it detects the fault, because the
    fault is not detectable from any API reachable from here (§6.1, §4.7).
    """

    def setUp(self):
        self.rooms = ["NTC Studio Room", "STC Studio Room"]
        self.devices = [
            _room("NTC Studio Room", ip="10.20.161.50", sip_uri="90020@example.org"),
            _room("STC Studio Room", ip="10.20.32.56", sip_uri="90021@example.org"),
        ]
        # Exactly how the poller sees them: up, idle, nothing wrong.
        self.fleet = {n: {"status": "OK"} for n in self.rooms}

    def test_perfect_passive_health_never_reaches_verified(self):
        res = compute_class_readiness(
            participants=self.rooms, vmr_alias="7001", fleet=self.fleet,
            config_devices=self.devices, known_vmr_aliases={"7001"},
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None)
        self.assertNotEqual(res["dialout_state"], READINESS_VERIFIED)
        for room in res["rooms"]:
            self.assertEqual(room["dialout_ready"], READINESS_UNPROVEN,
                             f"{room['device_name']} was green-lit passively")

    def test_a_successful_dial_in_does_not_verify_dial_out(self):
        """The trap that killed the ledger-derived design.

        NTC ETC carries a `dial_ok` event and a call_legs row with
        pexip_verified=1 from 2026-07-28 — both describing the *codec dialling
        in*, which works for that room while Pexip dialling out to it does
        not. Readiness must read only dial-out probes, so a room with a
        perfect dial-in record stays UNPROVEN.
        """
        db = DB(Path(":memory:"))
        try:
            db.fleet.record_event("NTC Studio Room", "2026-07-28T09:19:16", "dial_ok",
                                  detail="session=5001 call_id=10")
            res = compute_class_readiness(
                participants=["NTC Studio Room"], vmr_alias="7001",
                fleet={"NTC Studio Room": {"status": "OK"}},
                config_devices=self.devices, known_vmr_aliases={"7001"},
                dialout_probes=db.fleet.latest_dialout_probes(),
                destination_kind=None, external_mode=None, destination="7001",
                dial_direction=None)
            self.assertEqual(res["rooms"][0]["dialout_ready"], READINESS_UNPROVEN)
        finally:
            db.close()


class BoardPayloadContractTest(unittest.TestCase):
    """Fields sentinel/static/js/board.js reads off `readiness`.

    The board renders the only readiness surface an operator sees, and a
    rename on the Python side would degrade it silently — the tooltip would
    just stop explaining itself rather than raising anything.
    """

    def test_payload_carries_every_field_the_board_reads(self):
        res = compute_class_readiness(
            participants=["STC Studio Room"], vmr_alias="7001",
            fleet={"STC Studio Room": {"status": "OK"}},
            config_devices=[_room("STC Studio Room")],
            known_vmr_aliases={"7001"},
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None)
        for field in ("ready", "dialout_state", "reasons", "dialout_warnings"):
            self.assertIn(field, res)
        self.assertIsInstance(res["reasons"], list)
        self.assertIsInstance(res["dialout_warnings"], list)

    def test_the_green_light_no_longer_claims_reachability(self):
        """Regression on the wording, not just the value. The board used to
        render 'All rooms reachable, configured, and VMR ready' off `ready`,
        which is the overclaim this phase exists to remove."""
        board_js = (Path(__file__).resolve().parent.parent
                    / "sentinel" / "static" / "js" / "board.js").read_text()
        self.assertNotIn("All rooms reachable", board_js)
        self.assertIn("dialout_state", board_js)


class DialoutProbeStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_roundtrip(self):
        self.db.fleet.record_dialout_probe(
            "Riverbend CSD Room 1", "2026-07-29T10:00:00", PROBE_CONNECTED,
            participant_id="pid-1", destination="18115@example.org")
        row = self.db.fleet.latest_dialout_probes()["Riverbend CSD Room 1"]
        self.assertEqual(row["outcome"], PROBE_CONNECTED)
        self.assertEqual(row["participant_id"], "pid-1")

    def test_newest_probe_wins(self):
        """A room that connected last month and failed this morning is a
        failing room, not a passing one."""
        self.db.fleet.record_dialout_probe("STC Studio Room", "2026-07-01T10:00:00",
                                           PROBE_CONNECTED)
        self.db.fleet.record_dialout_probe("STC Studio Room", "2026-07-29T10:00:00",
                                           PROBE_NO_PARTICIPANT)
        row = self.db.fleet.latest_dialout_probes()["STC Studio Room"]
        self.assertEqual(row["outcome"], PROBE_NO_PARTICIPANT)

    def test_history_is_kept(self):
        for ts in ("2026-07-01T10:00:00", "2026-07-29T10:00:00"):
            self.db.fleet.record_dialout_probe("STC Studio Room", ts, PROBE_CONNECTED)
        count = self.db.conn.execute(
            "SELECT COUNT(*) FROM dialout_probes").fetchone()[0]
        self.assertEqual(count, 2)

    def test_unprobed_room_is_absent_rather_than_defaulted(self):
        self.assertEqual(self.db.fleet.latest_dialout_probes(), {})


if __name__ == "__main__":
    unittest.main()
