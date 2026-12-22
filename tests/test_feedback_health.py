"""HttpFeedback slot health (#271): a Failed registration raises an in-app
alert; a recovered one resolves it; an unreachable codec does neither.

Same harness shape as test_drift's AlertTests — a real DB and Alerter, with
the codec read injected — because feedback_health inherits drift's alerting
contract wholesale and these tests pin that the inheritance is real.
"""

import unittest
from pathlib import Path

from sentinel import feedback_health
from sentinel.alerter import Alerter
from sentinel.db import DB
from sentinel.feedback_health import FEEDBACK_ALERT_TITLE, RoomFeedback

from fixtures import make_config


class Device:
    def __init__(self, name):
        self.name = name


# TMS addresses, which codec_fixes now plans to remove (TMS retired), and a
# feedback server that still exists.
LIVE = "https://monitor.example.org/feedback"
TMS_HOST, TMS_IP = "tms.example.org", "192.0.2.228"
TMS_URL = f"https://{TMS_HOST}/tms/public/feedback/code.aspx"
TMS_BY_IP = TMS_URL.replace(TMS_HOST, TMS_IP)
TMS_BY_NAME = TMS_URL
# As config.http_feedback.retired_hosts() would give them (#473).
RETIRED = {TMS_HOST: "points at Cisco TMS, retired 2026-12-03",
           TMS_IP: "points at Cisco TMS, retired 2026-12-03"}


def reader_for(slots_by_room):
    """A read_fn serving canned slots, raising for rooms marked as errors."""
    def read_fn(_codec, device):
        value = slots_by_room[device.name]
        if isinstance(value, Exception):
            raise value
        return value
    return read_fn


def check(slots_by_room):
    devices = [Device(name) for name in slots_by_room]
    return feedback_health.check_devices(devices, codec=None,
                                         read_fn=reader_for(slots_by_room),
                                         retired=RETIRED)


FAILED_TMS_IP = [{"slot": "3", "url": TMS_BY_IP, "status": "Failed",
                  "expressions": ["/Status/Call"]}]
HEALTHY = [{"slot": "3", "url": TMS_BY_NAME, "status": "OK",
            "expressions": ["/Status/Call"]}]


class CheckDevicesTests(unittest.TestCase):
    def test_a_failed_slot_is_reportable_and_names_the_slot(self):
        result = check({"Brookside DL Room": FAILED_TMS_IP})[0]
        self.assertTrue(result.reportable)
        self.assertEqual(result.failed, [("3", TMS_BY_IP, "Failed")])
        self.assertTrue(result.actionable)

    def test_a_healthy_room_is_not_reportable(self):
        result = check({"Brookside DL Room": HEALTHY})[0]
        self.assertFalse(result.reportable)
        self.assertIsNone(result.unread)

    def test_an_unreachable_codec_is_unread_not_failed(self):
        result = check({"Brookside DL Room": TimeoutError("timed out")})[0]
        self.assertFalse(result.reportable)
        self.assertIn("TimeoutError", result.unread)

    def test_an_actionable_failure_points_at_the_prepared_repair(self):
        result = check({"Brookside DL Room": FAILED_TMS_IP})[0]
        self.assertIn("prepare_http_feedback", result.message())
        self.assertIn("slot 3 Failed", result.message())
        self.assertIn(TMS_BY_IP, result.message())

    def test_a_failure_with_no_automatic_repair_says_so(self):
        # A failed slot on a live server next to a working one matches none
        # of plan_for's branches: the registration itself looks right, and
        # the alert must say the remedy lives on that server, not imply the
        # prepare tool would fix it (#260's real cause).
        slots = [{"slot": "3", "url": LIVE, "status": "OK",
                  "expressions": []},
                 {"slot": "4", "url": LIVE + "?x=1", "status": "Failed",
                  "expressions": []}]
        result = check({"Brookside DL Room": slots})[0]
        self.assertTrue(result.reportable)
        self.assertFalse(result.actionable)
        self.assertIn("server it posts to", result.message())
        self.assertNotIn("prepare_http_feedback", result.message())

    def test_a_failed_tms_slot_is_actionable_since_tms_is_retired(self):
        slots = HEALTHY + [{"slot": "4", "url": TMS_BY_NAME + "?x=1",
                            "status": "Failed", "expressions": []}]
        result = check({"Brookside DL Room": slots})[0]
        self.assertTrue(result.actionable)
        self.assertIn("prepare_http_feedback", result.message())


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.logged = []
        self.alerter = Alerter(make_config(devices=[]), self.logged.append,
                               db=self.db)

    def tearDown(self):
        self.db.close()

    def _raise(self, slots_by_room):
        return feedback_health.raise_alerts(check(slots_by_room), self.db,
                                            self.alerter)

    def test_a_failed_slot_raises_one_alert_naming_room_and_slot(self):
        counts = self._raise({"Brookside DL Room": FAILED_TMS_IP})
        self.assertEqual(counts["raised"], 1)
        open_alerts = self.db.alerts.active_alerts()
        self.assertEqual(len(open_alerts), 1)
        self.assertEqual(open_alerts[0]["title"], FEEDBACK_ALERT_TITLE)
        self.assertTrue(open_alerts[0]["message"].startswith("Brookside DL Room:"))
        self.assertIn("slot 3 Failed", open_alerts[0]["message"])
        self.assertIn(TMS_BY_IP, open_alerts[0]["message"])

    def test_the_alert_is_not_device_scoped(self):
        """Device-scoped alerts auto-resolve when the codec transitions back
        to OK — and a rebooting codec must not silently clear a slot that is
        still broken. Load-bearing here exactly as it is for drift."""
        self._raise({"Brookside DL Room": FAILED_TMS_IP})
        self.assertIsNone(self.db.alerts.active_alerts()[0]["device_name"])
        self.db.alerts.resolve_device_alerts("Brookside DL Room")
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_repeated_passes_over_one_unfixed_slot_raise_once(self):
        self._raise({"Brookside DL Room": FAILED_TMS_IP})
        for _ in range(3):
            counts = self._raise({"Brookside DL Room": FAILED_TMS_IP})
            self.assertEqual((counts["raised"], counts["unchanged"]), (0, 1))
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_a_recovered_slot_resolves_the_alert(self):
        self._raise({"Brookside DL Room": FAILED_TMS_IP})
        counts = self._raise({"Brookside DL Room": HEALTHY})
        self.assertEqual(counts["resolved"], 1)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_an_unreachable_codec_neither_raises_nor_resolves(self):
        """The merge-only rule, and the regression most worth pinning: 13 of
        today's fleet-wide prepare errors were exactly the 13 DOWN rooms,
        and none of them may raise or clear a feedback alert."""
        self._raise({"Brookside DL Room": FAILED_TMS_IP})
        counts = self._raise({"Brookside DL Room": TimeoutError("timed out")})
        self.assertEqual(counts, {"raised": 0, "unchanged": 0, "resolved": 0})
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_a_changed_failure_replaces_the_open_alert(self):
        self._raise({"Brookside DL Room": FAILED_TMS_IP})
        moved = [{"slot": "2", "url": TMS_BY_IP, "status": "Failed",
                  "expressions": []}]
        counts = self._raise({"Brookside DL Room": moved})
        self.assertEqual((counts["raised"], counts["resolved"]), (1, 1))
        open_alerts = self.db.alerts.active_alerts()
        self.assertEqual(len(open_alerts), 1)
        self.assertIn("slot 2 Failed", open_alerts[0]["message"])

    def test_other_rooms_alerts_are_left_alone(self):
        self._raise({"Brookside DL Room": FAILED_TMS_IP,
                     "Riverbend DL Room": FAILED_TMS_IP})
        counts = self._raise({"Brookside DL Room": HEALTHY,
                              "Riverbend DL Room": FAILED_TMS_IP})
        self.assertEqual((counts["resolved"], counts["unchanged"]), (1, 1))
        open_alerts = self.db.alerts.active_alerts()
        self.assertEqual([a["message"].split(":\n")[0] for a in open_alerts],
                         ["Riverbend DL Room"])

    def test_unrelated_open_alerts_are_never_touched(self):
        self.alerter.notify("Device DOWN", "Brookside DL Room went down",
                            device_name="Brookside DL Room")
        self._raise({"Brookside DL Room": HEALTHY})
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_room_feedback_unread_default_shape(self):
        room = RoomFeedback(name="X", unread="no answer")
        self.assertFalse(room.reportable)
        self.assertFalse(room.actionable)


if __name__ == "__main__":
    unittest.main()
