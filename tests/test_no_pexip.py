"""Sentinel with no Pexip at all (#569): the rooms dial their classes, and
nothing on the board, in readiness or in the dial-direction switch offers or
expects what only Pexip could do."""

import unittest

from fixtures import make_config, make_service, room
from sentinel.config import PexipConfig
from sentinel.constants import STATUS_OK
from sentinel.destinations import KIND_EXTERNAL, MODE_BRIDGED, MODE_DIRECT
from sentinel.readiness import (READINESS_UNPROVEN, compute_class_readiness,
                                compute_suggested_action)
from sentinel.service import DIAL_DIRECTION_OVERRIDE_KEY


def _suggest(**overrides):
    args = dict(leg_state="failed", device_status=STATUS_OK, error=None,
                attempts=3, auto_answer=True, has_sip_uri=True,
                is_external=False, pexip_verified=False)
    args.update(overrides)
    return compute_suggested_action(**args)


class SuggestedActionTests(unittest.TestCase):
    def test_with_pexip_a_failed_leg_offers_pull_in(self):
        self.assertEqual(_suggest()["action"], "dialout")

    def test_without_pexip_a_failed_leg_offers_re_dial_and_says_why(self):
        action = _suggest(pexip_configured=False)
        self.assertEqual(action["action"], "redial")
        self.assertEqual(action["blocked_reason"], "no Pexip configured")

    def test_without_pexip_a_connected_leg_is_not_flagged_unconfirmed(self):
        action = _suggest(leg_state="connected", pexip_configured=False)
        self.assertIsNone(action["action"])
        self.assertEqual(action["label"], "Connected")
        self.assertNotIn("verified", action["why"])

    def test_with_pexip_an_unconfirmed_leg_is_still_flagged(self):
        action = _suggest(leg_state="connected")
        self.assertEqual(action["action"], "check_codec")


class ClassReadinessTests(unittest.TestCase):
    def setUp(self):
        # Neither room could be dialled by Pexip: no SIP URI, no auto answer.
        self.devices = [room("Room A", "10.0.0.1", "Brookside"),
                        room("Room B", "10.0.0.2", "Cedarwood")]
        self.fleet = {"Room A": {"status": STATUS_OK},
                      "Room B": {"status": STATUS_OK}}

    def readiness(self, pexip_configured, **kind):
        kind.setdefault("destination_kind", "vmr")
        kind.setdefault("external_mode", None)
        return compute_class_readiness(
            ["Room A", "Room B"], "60006", self.fleet, self.devices,
            destination="60006", dial_direction="pexip",
            registered_aliases=set(), pexip_configured=pexip_configured,
            **kind)

    def test_with_pexip_the_dial_out_rules_apply(self):
        result = self.readiness(True)
        self.assertFalse(result["ready"])
        self.assertTrue(result["dialout_warnings"])

    def test_without_pexip_the_dial_out_rules_do_not_apply(self):
        result = self.readiness(False)
        self.assertTrue(result["ready"], result["reasons"])
        self.assertEqual(result["dialout_warnings"], [])
        self.assertEqual(result["dialout_state"], READINESS_UNPROVEN)

    def test_without_pexip_a_bridged_class_is_not_ready(self):
        result = self.readiness(False, destination_kind=KIND_EXTERNAL,
                                external_mode=MODE_BRIDGED)
        self.assertFalse(result["ready"])
        self.assertTrue(any("make the series direct" in r
                            for r in result["reasons"]), result["reasons"])

    def test_without_pexip_a_direct_class_is_ready(self):
        result = self.readiness(False, destination_kind=KIND_EXTERNAL,
                                external_mode=MODE_DIRECT)
        self.assertTrue(result["ready"], result["reasons"])


class DialDirectionSwitchTests(unittest.TestCase):
    def service(self, pexip):
        config = make_config(
            dial_direction="codec",
            pexip=(PexipConfig(address="https://pexip.example.org")
                   if pexip else None))
        service = make_service(config)
        self.addCleanup(service.db.close)
        return service

    def test_pexip_cannot_be_chosen_with_no_pexip(self):
        service = self.service(pexip=False)
        with self.assertRaises(ValueError) as caught:
            service.set_dial_direction("pexip")
        self.assertIn("needs Pexip", str(caught.exception))
        self.assertEqual(service.config.dial_direction, "codec")

    def test_a_stored_pexip_override_is_ignored_with_no_pexip(self):
        # Left from before the pexip block was removed.
        service = self.service(pexip=False)
        service.db.set_setting(DIAL_DIRECTION_OVERRIDE_KEY, "pexip")
        service._apply_dial_direction_override()
        self.assertEqual(service.config.dial_direction, "codec")
        state = service.dial_direction_state()
        self.assertEqual((state["effective"], state["source"],
                          state["pexip_configured"]),
                         ("codec", "config", False))

    def test_with_pexip_the_override_still_works(self):
        service = self.service(pexip=True)
        service.set_dial_direction("pexip")
        self.assertEqual(service.config.dial_direction, "pexip")
        self.assertTrue(service.dial_direction_state()["pexip_configured"])


if __name__ == "__main__":
    unittest.main()
