"""Unit tests for compute_suggested_action (Issue #61)."""

import unittest
from sentinel.readiness import compute_suggested_action


class SuggestedActionTest(unittest.TestCase):
    def test_dialing_or_retrying_in_progress_suggests_wait(self):
        res = compute_suggested_action(
            leg_state="dialing", device_status="OK", error=None, attempts=1,
            auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res["action"], "wait")
        # Phrased off the real budget (#173), not a literal 2, so the board
        # follows DIAL_ATTEMPTS if it ever changes.
        from sentinel.constants import DIAL_ATTEMPTS
        self.assertIn(f"attempt 1 of {DIAL_ATTEMPTS}", res["label"])

    def test_retrying_parked_after_a_failed_re_dial_is_actionable(self):
        # #418: between monitor passes nothing is dialling. "Wait" there
        # disabled Re-dial and Pull in for the rest of the class.
        kw = dict(leg_state="retrying", device_status="OK",
                  error="re-dial did not connect", attempts=2,
                  has_sip_uri=True, is_external=False)
        self.assertEqual(
            compute_suggested_action(auto_answer=True, **kw)["action"],
            "dialout")
        self.assertEqual(
            compute_suggested_action(auto_answer=False, **kw)["action"],
            "redial")
        kw["device_status"] = "DOWN"
        self.assertEqual(
            compute_suggested_action(auto_answer=True, **kw)["action"],
            "check_network")

    def test_retrying_while_a_re_dial_is_in_flight_still_waits(self):
        # A re-dial clears the leg's error as it starts (#418), so no error
        # on a retrying leg means the dial is out now.
        res = compute_suggested_action(
            leg_state="retrying", device_status="OK", error=None, attempts=2,
            auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res["action"], "wait")

    def test_retrying_between_start_attempts_still_waits(self):
        # The start sequence parks RETRYING, error and all, for
        # DIAL_RETRY_DELAY_SEC before its next attempt; a board click there
        # would dial alongside it.
        res = compute_suggested_action(
            leg_state="retrying", device_status="OK",
            error="dialed but never connected", attempts=1,
            auto_answer=True, has_sip_uri=True, is_external=False,
            start_in_progress=True
        )
        self.assertEqual(res["action"], "wait")

    def test_a_mid_class_re_dial_is_labelled_by_its_re_dial_count(self):
        # #425: attempts counts the start sequence, which finished long ago.
        # A room that failed both start attempts and is on its third re-dial
        # read "attempt 2 of 2".
        res = compute_suggested_action(
            leg_state="retrying", device_status="OK", error=None, attempts=2,
            auto_answer=True, has_sip_uri=True, is_external=False, redials=3
        )
        self.assertEqual(res["action"], "wait")
        self.assertEqual(res["label"], "Wait — re-dial 3 in progress")
        self.assertIn("re-dial 3", res["why"])
        self.assertNotIn("attempt", res["label"] + res["why"])

    def test_a_mid_class_re_dial_without_a_count_is_labelled_generically(self):
        # No count to hand (or Pull in, which resets it to 0): still not a
        # start-sequence attempt.
        for redials in (None, 0):
            res = compute_suggested_action(
                leg_state="retrying", device_status="OK", error=None,
                attempts=2, auto_answer=True, has_sip_uri=True,
                is_external=False, redials=redials
            )
            self.assertEqual(res["label"], "Wait — re-dial in progress")

    def test_the_start_sequence_keeps_its_attempt_label(self):
        # #425 changes the mid-class wording only.
        from sentinel.constants import DIAL_ATTEMPTS
        res = compute_suggested_action(
            leg_state="retrying", device_status="OK",
            error="dialed but never connected", attempts=1,
            auto_answer=True, has_sip_uri=True, is_external=False,
            start_in_progress=True, redials=0
        )
        self.assertEqual(res["label"], f"Wait — attempt 1 of {DIAL_ATTEMPTS}")
        self.assertEqual(
            res["why"],
            "Dial in progress (attempt 1); waiting for codec response")

    def test_unreachable_or_poller_down_suggests_check_network(self):
        res_err = compute_suggested_action(
            leg_state="failed", device_status="OK", error="unreachable: 198.51.100.104: timeout",
            attempts=2, auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res_err["action"], "check_network")

        res_down = compute_suggested_action(
            leg_state="failed", device_status="DOWN", error=None,
            attempts=2, auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res_down["action"], "check_network")
        self.assertIn("off the network", res_down["why"])

    def test_rejected_error_suggests_redial(self):
        res = compute_suggested_action(
            leg_state="failed", device_status="OK", error="rejected: 486 Busy Here",
            attempts=2, auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res["action"], "redial")
        self.assertIn("call rejected", res["label"])

    def test_failed_with_auto_answer_suggests_dialout(self):
        res = compute_suggested_action(
            leg_state="failed", device_status="OK", error="connection dropped",
            attempts=2, auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res["action"], "dialout")
        self.assertIsNone(res["blocked_reason"])

    def test_failed_without_auto_answer_or_sip_uri_suggests_redial_with_blocked_reason(self):
        res_no_auto = compute_suggested_action(
            leg_state="failed", device_status="OK", error="connection dropped",
            attempts=2, auto_answer=False, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res_no_auto["action"], "redial")
        self.assertEqual(res_no_auto["blocked_reason"], "room does not auto-answer")

        res_no_sip = compute_suggested_action(
            leg_state="failed", device_status="OK", error="connection dropped",
            attempts=2, auto_answer=True, has_sip_uri=False, is_external=False
        )
        self.assertEqual(res_no_sip["action"], "redial")
        self.assertEqual(res_no_sip["blocked_reason"], "no SIP URI configured")

        res_ext = compute_suggested_action(
            leg_state="failed", device_status="OK", error="connection dropped",
            attempts=2, auto_answer=True, has_sip_uri=True, is_external=True
        )
        self.assertEqual(res_ext["action"], "redial")
        self.assertEqual(res_ext["blocked_reason"], "external bridge call")

    def test_connected_with_poller_down_suggests_check_codec(self):
        res = compute_suggested_action(
            leg_state="connected", device_status="DOWN", error=None,
            attempts=1, auto_answer=True, has_sip_uri=True, is_external=False
        )
        self.assertEqual(res["action"], "check_codec")

    def test_connected_unverified_pexip_suggests_check_codec(self):
        res = compute_suggested_action(
            leg_state="connected", device_status="OK", error=None,
            attempts=1, auto_answer=True, has_sip_uri=True, is_external=False,
            pexip_verified=False
        )
        self.assertEqual(res["action"], "check_codec")

    def test_connected_healthy_has_no_action(self):
        res = compute_suggested_action(
            leg_state="connected", device_status="OK", error=None,
            attempts=1, auto_answer=True, has_sip_uri=True, is_external=False,
            pexip_verified=True
        )
        self.assertIsNone(res["action"])
        self.assertEqual(res["label"], "Connected")


if __name__ == "__main__":
    unittest.main()
