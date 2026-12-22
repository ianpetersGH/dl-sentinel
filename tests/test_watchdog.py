"""The external watchdog: reading /healthz, and when it is allowed to alert.

The alerting rules matter as much as the check. Task Scheduler runs this
every few minutes; a watchdog that alerts on every failed run turns a
one-day outage into 288 identical messages, and staff stop reading them.
"""

import io
import json
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import watchdog                                          # noqa: E402
from sentinel import http                                 # noqa: E402


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def serving(payload, status=200):
    """A urlopen stand-in returning `payload`, as a 200 or an HTTPError."""
    body = json.dumps(payload).encode()

    def fake(req, data=None, timeout=None, context=None):
        if status == 200:
            return FakeResponse(body)
        raise HTTPError(req.full_url, status, "Service Unavailable", {},
                        io.BytesIO(body))
    return fake


_real_urlopen = http.urlopen


class CheckTests(unittest.TestCase):
    def tearDown(self):
        http.urlopen = _real_urlopen

    def test_a_healthy_service_reads_as_healthy(self):
        http.urlopen = serving({"ok": True})
        healthy, summary = watchdog.check("http://x/healthz", 1)
        self.assertTrue(healthy)
        self.assertEqual(summary, "healthy")

    def test_a_503_is_unhealthy_and_the_problems_come_through(self):
        # The service reports *why* in the body of the 503; passing that
        # through is what makes the alert actionable.
        http.urlopen = serving(
            {"ok": False, "problems": ["scheduler thread is not running"]},
            status=503)
        healthy, summary = watchdog.check("http://x/healthz", 1)
        self.assertFalse(healthy)
        self.assertIn("scheduler thread is not running", summary)

    def test_a_dead_service_reads_as_unhealthy(self):
        def refused(req, data=None, timeout=None, context=None):
            raise URLError("Connection refused")
        http.urlopen = refused
        healthy, summary = watchdog.check("http://x/healthz", 1)
        self.assertFalse(healthy)
        self.assertIn("no response", summary)

    def test_something_else_answering_on_the_port_is_not_healthy(self):
        def html(req, data=None, timeout=None, context=None):
            return FakeResponse(b"<html>hello</html>")
        http.urlopen = html
        healthy, _ = watchdog.check("http://x/healthz", 1)
        self.assertFalse(healthy)


class DecideTests(unittest.TestCase):
    """Edge-triggering: one alert when it breaks, reminders on a cadence,
    one when it recovers."""

    def setUp(self):
        self.now = datetime(2026, 7, 21, 9, 0)
        self.state = {}

    def run_check(self, healthy, minutes=0, failures=2, remind=60):
        self.now += timedelta(minutes=minutes)
        subject, _prefix, self.state = watchdog.decide(
            self.state, healthy, failures, remind, self.now)
        return subject

    def test_a_single_failure_stays_quiet(self):
        # A restart or one slow response should not page anyone.
        self.assertIsNone(self.run_check(False))

    def test_two_consecutive_failures_alert_once(self):
        self.assertIsNone(self.run_check(False))
        self.assertEqual(self.run_check(False, minutes=5), "DL Sentinel Is Down")
        self.assertIsNone(self.run_check(False, minutes=5))
        self.assertIsNone(self.run_check(False, minutes=5))

    def test_a_reminder_goes_out_on_the_cadence(self):
        self.run_check(False)
        self.run_check(False, minutes=5)
        self.assertIsNone(self.run_check(False, minutes=30))
        self.assertEqual(self.run_check(False, minutes=31),
                         "DL Sentinel Still Down")

    def test_recovery_is_reported(self):
        self.run_check(False)
        self.run_check(False, minutes=5)
        self.assertEqual(self.run_check(True, minutes=5), "DL Sentinel Recovered")

    def test_recovery_from_a_blip_nobody_was_told_about_stays_quiet(self):
        self.run_check(False)
        self.assertIsNone(self.run_check(True, minutes=5))

    def test_the_streak_resets_after_a_recovery(self):
        self.run_check(False)
        self.run_check(False, minutes=5)
        self.run_check(True, minutes=5)
        self.assertIsNone(self.run_check(False, minutes=5))
        self.assertEqual(self.run_check(False, minutes=5), "DL Sentinel Is Down")

    def test_an_unreadable_alert_timestamp_does_not_suppress_the_reminder(self):
        self.run_check(False)
        self.run_check(False, minutes=5)
        self.state["last_alert_at"] = "corrupted"
        self.assertEqual(self.run_check(False, minutes=1),
                         "DL Sentinel Still Down")


class StateFileTests(unittest.TestCase):
    def test_a_corrupt_state_file_reads_as_empty(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watchdog_state.json"
            path.write_text("{not json")
            self.assertEqual(watchdog.read_state(path), {})

    def test_state_round_trips(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watchdog_state.json"
            watchdog.write_state(path, {"failure_streak": 3})
            self.assertEqual(watchdog.read_state(path)["failure_streak"], 3)


class RecordEventTests(unittest.TestCase):
    """An alert that fired used to vanish once sent (reporting spec §5.7/
    §5.8) — this is the durable record of it, written from a separate
    process against the shared DB file."""

    def setUp(self):
        self._orig_db = watchdog.DB
        self.calls = []

    def tearDown(self):
        watchdog.DB = self._orig_db

    def test_an_alert_firing_is_recorded(self):
        calls = self.calls

        class FakeDB:
            def __init__(self, *a, **kw):
                self.fleet = self.alerts = self

            def record_event(self, *args, **kwargs):
                calls.append(("event", args, kwargs))

            def insert_alert(self, *args, **kwargs):
                calls.append(("alert", args, kwargs))

            def close(self):
                pass

        watchdog.DB = FakeDB
        watchdog._record_watchdog_event("DL Sentinel Is Down", "unhealthy",
                                        healthy=False)
        # Both halves of the record: the durable event for reports, and the
        # in-app alert row the panel shows once the service is back.
        self.assertEqual([c[0] for c in calls], ["event", "alert"])
        self.assertEqual(calls[0][1][2], "watchdog_alert")
        self.assertEqual(calls[1][1][1], "critical")
        self.assertEqual(calls[1][1][2], "DL Sentinel Is Down")

    def test_a_recovery_is_an_info_alert(self):
        calls = self.calls

        class FakeDB:
            def __init__(self, *a, **kw):
                self.fleet = self.alerts = self

            def record_event(self, *args, **kwargs):
                pass

            def insert_alert(self, *args, **kwargs):
                calls.append(args)

            def close(self):
                pass

        watchdog.DB = FakeDB
        watchdog._record_watchdog_event("DL Sentinel Recovered",
                                        "healthy again", healthy=True)
        self.assertEqual(calls[0][1], "info")

    def test_a_db_error_does_not_raise(self):
        class BoomDB:
            def __init__(self, *a, **kw):
                raise RuntimeError("database is locked")

        watchdog.DB = BoomDB
        watchdog._record_watchdog_event("x", "y", healthy=False)   # must not raise


if __name__ == "__main__":
    unittest.main()
