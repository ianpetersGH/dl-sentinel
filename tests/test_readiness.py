"""Unit tests for compute_class_readiness (Issue #62)."""

import unittest
from sentinel.config import DeviceConfig
from sentinel.destinations import KIND_EXTERNAL, KIND_VMR, MODE_BRIDGED, MODE_DIRECT
from sentinel.readiness import is_class_own_call, split_endpoint
from sentinel.readiness import compute_class_readiness


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        self.devices = [
            DeviceConfig(name="Northview DL Room", school="Northview", ip="198.51.100.104", auto_answer=True),
            DeviceConfig(name="WDV Room 1", school="Woodview", ip="198.51.100.105", auto_answer=False),
        ]

    def test_all_rooms_ready_and_vmr_exists(self):
        fleet = {
            "Northview DL Room": {"status": "OK"},
            "WDV Room 1": {"status": "OK"},
        }
        res = compute_class_readiness(
            participants=["Northview DL Room", "WDV Room 1"],
            vmr_alias="7001",
            fleet=fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None,
        )
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])
        self.assertTrue(res["vmr_exists"])
        self.assertEqual(len(res["rooms"]), 2)

    def test_room_down_marks_not_ready(self):
        fleet = {
            "Northview DL Room": {"status": "DOWN"},
            "WDV Room 1": {"status": "OK"},
        }
        res = compute_class_readiness(
            participants=["Northview DL Room", "WDV Room 1"],
            vmr_alias="7001",
            fleet=fleet,
            config_devices=self.devices,
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None,
        )
        self.assertFalse(res["ready"])
        self.assertIn("Northview DL Room is DOWN", res["reasons"])

    def test_room_busy_in_call_marks_not_ready(self):
        fleet = {
            "Northview DL Room": {"status": "IN_CALL", "call_info": {"far_end": "10.0.0.1"}},
            "WDV Room 1": {"status": "OK"},
        }
        res = compute_class_readiness(
            participants=["Northview DL Room", "WDV Room 1"],
            vmr_alias="7001",
            fleet=fleet,
            config_devices=self.devices,
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None,
        )
        self.assertFalse(res["ready"])
        self.assertIn("Northview DL Room is busy in another call", res["reasons"])

    def test_missing_vmr_marks_not_ready(self):
        fleet = {
            "Northview DL Room": {"status": "OK"},
            "WDV Room 1": {"status": "OK"},
        }
        res = compute_class_readiness(
            participants=["Northview DL Room", "WDV Room 1"],
            vmr_alias="9999",
            fleet=fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001", "7002"},
            destination_kind=None, external_mode=None, destination="9999",
            dial_direction=None,
        )
        self.assertFalse(res["ready"])
        self.assertFalse(res["vmr_exists"])
        self.assertIn("VMR 9999 missing on Pexip", res["reasons"])

    def test_unconfigured_room_marks_not_ready(self):
        fleet = {"Unknown Room": {"status": "OK"}}
        res = compute_class_readiness(
            participants=["Unknown Room"],
            vmr_alias="7001",
            fleet=fleet,
            config_devices=self.devices,
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None,
        )
        self.assertFalse(res["ready"])
        self.assertIn("Unknown Room not in config", res["reasons"])


class ExternalDestinationReadinessTest(unittest.TestCase):
    """Room-side checks only for a direct-dial class (#291, spec §6 / §8
    trap 4).

    There is no conference of ours behind a Zoom-hosted class, so the
    "VMR ... missing on Pexip" reason is skipped rather than failed. A
    bridged class keeps it: that one provisions a real VMR our rooms really
    do join.

    A direct class already skipped the check by accident, because its alias
    is `''` and the guard is falsy on it. These tests exist because that is
    an accident — the blank-alias guard is one plausible tidy-up away from
    being rewritten as `known_vmr_aliases is not None`, and what that
    produces is every OAKMERE class in the district reporting not-ready at
    08:59 over a conference nobody ever meant to provision.
    """

    def setUp(self):
        self.devices = [
            DeviceConfig(name="Northview DL Room", school="Northview",
                         ip="198.51.100.104", auto_answer=True),
        ]
        self.fleet = {"Northview DL Room": {"status": "OK"}}

    def readiness(self, vmr_alias, **kwargs):
        for name in ("destination_kind", "external_mode", "dial_direction"):
            kwargs.setdefault(name, None)
        kwargs.setdefault("destination", vmr_alias)
        return compute_class_readiness(
            participants=["Northview DL Room"],
            vmr_alias=vmr_alias,
            fleet=self.fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            **kwargs)

    def test_a_vmr_class_still_checks_its_conference(self):
        res = self.readiness("9999")
        self.assertFalse(res["ready"])
        self.assertFalse(res["vmr_exists"])
        self.assertIn("VMR 9999 missing on Pexip", res["reasons"])

    def test_a_vmr_class_checks_it_when_the_kind_is_stated(self):
        """Stating the kind explicitly is the same answer as omitting it.

        No merged caller passes it yet — service.py and scheduler.py are
        out of this PR's scope and the wiring is PR3's — so this pins the
        parameter's behaviour ahead of the callers that will use it, for
        whichever kind they hand it.
        """
        res = self.readiness("9999", destination_kind=KIND_VMR)
        self.assertFalse(res["ready"])
        self.assertIn("VMR 9999 missing on Pexip", res["reasons"])

    def test_a_direct_class_skips_the_conference_check(self):
        res = self.readiness("", destination_kind=KIND_EXTERNAL,
                             external_mode=MODE_DIRECT)
        self.assertTrue(res["ready"])
        self.assertTrue(res["vmr_exists"])
        self.assertEqual(res["reasons"], [])

    def test_a_direct_class_skips_it_deliberately_not_by_blankness(self):
        """The point of passing the kind: a stale alias left on a series
        that was switched to direct dial must not resurrect the check for a
        conference the class does not use."""
        res = self.readiness("9999", destination_kind=KIND_EXTERNAL,
                             external_mode=MODE_DIRECT)
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])

    def test_a_direct_class_with_no_mode_recorded_skips_it_too(self):
        # 'direct' is the documented default, and external_mode is NULL on
        # a row written before the column had a value.
        res = self.readiness("", destination_kind=KIND_EXTERNAL)
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])

    def test_a_bridged_class_keeps_the_conference_check(self):
        res = self.readiness("9999", destination_kind=KIND_EXTERNAL,
                             external_mode=MODE_BRIDGED)
        self.assertFalse(res["ready"])
        self.assertFalse(res["vmr_exists"])
        self.assertIn("VMR 9999 missing on Pexip", res["reasons"])

    def test_a_direct_class_still_reports_a_room_that_is_down(self):
        """Skipped, not weakened: everything room-side stays in force."""
        res = compute_class_readiness(
            participants=["Northview DL Room"],
            vmr_alias="",
            fleet={"Northview DL Room": {"status": "DOWN"}},
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            destination_kind=KIND_EXTERNAL,
            external_mode=MODE_DIRECT, destination="", dial_direction=None)
        self.assertFalse(res["ready"])
        self.assertIn("Northview DL Room is DOWN", res["reasons"])


class OwnCallTest(unittest.TestCase):
    """A room in *this* class's call is connected, not busy.

    The bug this covers turned every class amber the moment it started
    working: `busy` was read off the IN_CALL status alone, so a room that
    had joined its own class was reported with the same words as one tied
    up somewhere else — "is busy in another call" — and `ready` went False
    on the healthy case.
    """

    def setUp(self):
        self.devices = [
            DeviceConfig(name="Hillcrest DL Room 2", school="Hillcrest",
                         ip="198.51.100.104", auto_answer=True),
            DeviceConfig(name="Westlake DL Room 1", school="Westlake",
                         ip="198.51.100.118", auto_answer=True),
        ]
        self.rooms = [d.name for d in self.devices]

    def readiness(self, far_end, **kw):
        call_info = {"far_end": far_end} if far_end else None
        fleet = {r: {"status": "IN_CALL", "call_info": call_info}
                 for r in self.rooms}
        kw.setdefault("vmr_alias", "60008")
        kw.setdefault("known_vmr_aliases", {"60008"})
        for name in ("destination_kind", "external_mode", "dial_direction"):
            kw.setdefault(name, None)
        kw.setdefault("destination", kw["vmr_alias"])
        return compute_class_readiness(
            participants=self.rooms, fleet=fleet,
            config_devices=self.devices, **kw)

    def test_a_room_handing_off_from_a_class_ending_first_is_ready(self):
        res = self.readiness("sip:60019@example.org",
                             handoffs={r: ["60019"] for r in self.rooms})
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])

    def test_a_handoff_for_another_destination_does_not_excuse_it(self):
        res = self.readiness("sip:60019@example.org",
                             handoffs={r: ["60004"] for r in self.rooms})
        self.assertFalse(res["ready"])
        self.assertIn("Hillcrest DL Room 2 is busy in another call",
                      res["reasons"])

    def test_rooms_in_this_classes_vmr_are_ready(self):
        res = self.readiness("sip:60008@example.org")
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])
        self.assertEqual(res["connected_rooms"], self.rooms)
        self.assertTrue(all(r["in_class_call"] for r in res["rooms"]))
        self.assertFalse(any(r["busy"] for r in res["rooms"]))

    def test_the_host_the_codec_reports_does_not_have_to_match(self):
        """The alias is dialled bare, so the far end names whichever host the
        codec actually reached — the Pexip node's IP as readily as the SIP
        domain. Requiring the hosts to agree would fail the case this
        recognises."""
        res = self.readiness("sip:60008@198.51.100.101")
        self.assertTrue(res["ready"])
        self.assertEqual(res["connected_rooms"], self.rooms)

    def test_a_bare_alias_far_end_still_matches(self):
        res = self.readiness("60008")
        self.assertTrue(res["ready"])
        self.assertEqual(res["connected_rooms"], self.rooms)

    def test_a_genuinely_different_conference_is_still_busy(self):
        res = self.readiness("sip:60001@example.org")
        self.assertFalse(res["ready"])
        self.assertIn("Hillcrest DL Room 2 is busy in another call",
                      res["reasons"])
        self.assertEqual(res["connected_rooms"], [])

    def test_another_schedulers_conference_is_still_busy(self):
        """Another scheduler on the same Pexip node: its own
        conference, nothing to do with this class."""
        res = self.readiness("sip:Sports_Marketing_25020@198.51.100.101")
        self.assertFalse(res["ready"])
        self.assertEqual(res["connected_rooms"], [])

    def test_an_unreadable_far_end_stays_busy(self):
        """The safe direction: with nothing to identify the call by, the
        blocker is still raised rather than silenced."""
        res = self.readiness(None)
        self.assertFalse(res["ready"])
        self.assertIn("Hillcrest DL Room 2 is busy in another call",
                      res["reasons"])

    def test_a_direct_external_class_matches_on_its_dial_string(self):
        """The alias is '' for a direct class, so only the resolved
        destination can answer this."""
        res = self.readiness(
            "sip:12345678901@zoomcrc.com", vmr_alias="",
            destination="12345678901@zoomcrc.com",
            destination_kind=KIND_EXTERNAL, external_mode=MODE_DIRECT)
        self.assertTrue(res["ready"])
        self.assertEqual(res["connected_rooms"], self.rooms)

    def test_the_same_meeting_id_on_another_bridge_does_not_match(self):
        """Both sides name a host, so a disagreement is real and refuses."""
        res = self.readiness(
            "sip:12345678901@other-bridge.example", vmr_alias="",
            destination="12345678901@zoomcrc.com",
            destination_kind=KIND_EXTERNAL, external_mode=MODE_DIRECT)
        self.assertFalse(res["ready"])
        self.assertEqual(res["connected_rooms"], [])

    def test_partly_connected_reports_only_the_rooms_that_are_in(self):
        fleet = {
            "Hillcrest DL Room 2": {"status": "IN_CALL",
                                   "call_info": {"far_end": "sip:60008@example.org"}},
            "Westlake DL Room 1": {"status": "OK"},
        }
        res = compute_class_readiness(
            participants=self.rooms, vmr_alias="60008", fleet=fleet,
            config_devices=self.devices, known_vmr_aliases={"60008"},
            destination_kind=None, external_mode=None, destination="60008",
            dial_direction=None)
        self.assertTrue(res["ready"])
        self.assertEqual(res["connected_rooms"], ["Hillcrest DL Room 2"])

    def test_a_down_room_still_beats_a_connected_one(self):
        """Discounting the busy check must not discount anything else."""
        fleet = {
            "Hillcrest DL Room 2": {"status": "IN_CALL",
                                   "call_info": {"far_end": "sip:60008@example.org"}},
            "Westlake DL Room 1": {"status": "DOWN"},
        }
        res = compute_class_readiness(
            participants=self.rooms, vmr_alias="60008", fleet=fleet,
            config_devices=self.devices, known_vmr_aliases={"60008"},
            destination_kind=None, external_mode=None, destination="60008",
            dial_direction=None)
        self.assertFalse(res["ready"])
        self.assertIn("Westlake DL Room 1 is DOWN", res["reasons"])
        self.assertEqual(res["connected_rooms"], ["Hillcrest DL Room 2"])


class SplitEndpointTest(unittest.TestCase):
    def test_it_tolerates_what_each_side_actually_carries(self):
        for text, expected in [
            ("sip:60008@example.org", ("60008", "example.org")),
            ("SIP:60008@EXAMPLE.ORG", ("60008", "example.org")),
            ("  60008@example.org:5060  ", ("60008", "example.org")),
            ("h323:60008@198.51.100.101", ("60008", "198.51.100.101")),
            ("60008@example.org;transport=tls", ("60008", "example.org")),
            ("60008", ("60008", "")),
            ("10.0.0.1", ("10.0.0.1", "")),
            ("", ("", "")),
            (None, ("", "")),
        ]:
            with self.subTest(text=text):
                self.assertEqual(split_endpoint(text), expected)

    def test_an_empty_side_never_matches(self):
        self.assertFalse(is_class_own_call("", "60008"))
        self.assertFalse(is_class_own_call("sip:60008@x", ""))
        self.assertFalse(is_class_own_call(None, None))
        self.assertFalse(is_class_own_call("sip:@example.org", "60008"))


class PexipDialoutReadinessTest(unittest.TestCase):
    def setUp(self):
        self.dev_ok = DeviceConfig(
            name="Room OK", school="Northview", ip="198.51.100.104",
            sip_uri="room_ok@example.org", auto_answer=True)
        self.dev_no_sip = DeviceConfig(
            name="Room No SIP", school="Woodview", ip="198.51.100.105",
            sip_uri="", auto_answer=True)
        self.dev_no_auto = DeviceConfig(
            name="Room No Auto", school="Brookside", ip="198.51.100.106",
            sip_uri="room_no_auto@example.org", auto_answer=False)
        self.devices = [self.dev_ok, self.dev_no_sip, self.dev_no_auto]
        self.fleet = {
            "Room OK": {"status": "OK"},
            "Room No SIP": {"status": "OK"},
            "Room No Auto": {"status": "OK"},
        }

    def test_pexip_dialout_ready_when_sip_and_auto_answer_present(self):
        res = compute_class_readiness(
            participants=["Room OK"],
            vmr_alias="7001",
            fleet=self.fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            dial_direction="pexip",
            destination_kind=None, external_mode=None, destination="7001",
        )
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])

    def test_pexip_dialout_blocked_when_sip_uri_missing(self):
        res = compute_class_readiness(
            participants=["Room No SIP"],
            vmr_alias="7001",
            fleet=self.fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            dial_direction="pexip",
            destination_kind=None, external_mode=None, destination="7001",
        )
        self.assertFalse(res["ready"])
        self.assertIn("Room No SIP has no SIP URI configured", res["reasons"])

    def test_pexip_dialout_blocked_when_auto_answer_false(self):
        res = compute_class_readiness(
            participants=["Room No Auto"],
            vmr_alias="7001",
            fleet=self.fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            dial_direction="pexip",
            destination_kind=None, external_mode=None, destination="7001",
        )
        self.assertFalse(res["ready"])
        self.assertIn("Room No Auto does not auto-answer", res["reasons"])

    def test_codec_dial_direction_ignores_sip_uri_and_auto_answer(self):
        res = compute_class_readiness(
            participants=["Room No SIP", "Room No Auto"],
            vmr_alias="7001",
            fleet=self.fleet,
            config_devices=self.devices,
            known_vmr_aliases={"7001"},
            dial_direction="codec",
            destination_kind=None, external_mode=None, destination="7001",
        )
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])

    def test_direct_external_ignores_sip_uri_and_auto_answer_even_with_pexip_direction(self):
        res = compute_class_readiness(
            participants=["Room No SIP", "Room No Auto"],
            vmr_alias="",
            fleet=self.fleet,
            config_devices=self.devices,
            destination_kind=KIND_EXTERNAL,
            external_mode=MODE_DIRECT,
            dial_direction="pexip", destination="",
        )
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])


if __name__ == "__main__":
    unittest.main()
