"""Self-monitoring: SentinelService.health() and the /healthz contract.

/healthz used to answer "ok" whenever Flask could reply, which is the one
thing an external watchdog can already determine for itself. These tests pin
the useful version: a service that is up but whose scheduler has stopped
ticking must report a problem and a non-200.
"""

import tempfile
import time
from unittest.mock import patch
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sentinel.config import DeviceConfig
from sentinel.constants import (
    HEARTBEAT_MAINTENANCE,
    HEARTBEAT_POLLER,
    HEARTBEAT_SCHEDULER,
)
from sentinel.web import create_app

from fixtures import make_config, make_service


class FakeThread:
    """Stands in for a started background thread. The real ones are never
    started in tests — polling would reach for the network."""

    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        return self.alive


class HealthTestCase(unittest.TestCase):
    def setUp(self):
        config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2"),
        ])
        self.service = make_service(config)
        self.tmp = tempfile.TemporaryDirectory()
        self.service.maintenance_thread.backup_dir = Path(self.tmp.name)
        self.all_threads_running()

    def tearDown(self):
        self.service.db.close()
        self.tmp.cleanup()

    def all_threads_running(self, poller=True, scheduler=True, maintenance=True):
        self.service.poller.thread = FakeThread(poller)
        self.service.scheduler_thread._thread = FakeThread(scheduler)
        self.service.maintenance_thread._thread = FakeThread(maintenance)

    def beat(self, component, ago_sec=0):
        with patch("sentinel.db.time.monotonic", return_value=time.monotonic() - ago_sec):
            self.service.db.record_heartbeat(component)

    def beat_all(self, ago_sec=0):
        for name in (HEARTBEAT_POLLER, HEARTBEAT_SCHEDULER,
                     HEARTBEAT_MAINTENANCE):
            self.beat(name, ago_sec)

    def age_the_service(self, seconds):
        """Pretend this process started `seconds` ago, so the startup grace
        window is over and heartbeats are held to their cadence."""
        self.service.started_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        self.service.started_monotonic = time.monotonic() - seconds


class ServiceHealthTests(HealthTestCase):
    def test_a_freshly_started_service_is_healthy(self):
        # Nothing has reported yet, but nothing has had a turn yet either.
        payload, ok = self.service.health()
        self.assertTrue(ok, payload["problems"])
        self.assertEqual(payload["problems"], [])

    def test_a_ticking_service_is_healthy(self):
        self.age_the_service(3600)
        self.beat_all()
        payload, ok = self.service.health()
        self.assertTrue(ok, payload["problems"])
        self.assertFalse(payload["components"][HEARTBEAT_SCHEDULER]["stale"])

    def test_a_stopped_scheduler_is_a_problem(self):
        # The case this endpoint exists for: the process is up, Flask is
        # answering, and no class will ever be dialled again.
        self.age_the_service(3600)
        self.beat(HEARTBEAT_POLLER)
        self.beat(HEARTBEAT_MAINTENANCE)
        self.beat(HEARTBEAT_SCHEDULER, ago_sec=3600)

        payload, ok = self.service.health()
        self.assertFalse(ok)
        self.assertTrue(payload["components"][HEARTBEAT_SCHEDULER]["stale"])
        self.assertIn("scheduler", " ".join(payload["problems"]))

    def test_a_dead_thread_is_a_problem_even_within_the_grace_window(self):
        self.all_threads_running(poller=False)
        payload, ok = self.service.health()
        self.assertFalse(ok)
        self.assertIn("poller thread is not running", payload["problems"])

    def test_a_heartbeat_from_the_previous_run_does_not_count(self):
        # Heartbeats persist across restarts; a stale one must not be read as
        # evidence about the process that is running now.
        self.beat_all(ago_sec=86400)
        self.age_the_service(3600)
        payload, ok = self.service.health()
        self.assertFalse(ok)
        self.assertEqual(len(payload["problems"]), 3)

    def test_the_scheduler_is_not_expected_when_scheduling_is_disabled(self):
        self.service.config.scheduling_enabled = False
        self.all_threads_running(scheduler=False)
        self.age_the_service(3600)
        self.beat(HEARTBEAT_POLLER)
        self.beat(HEARTBEAT_MAINTENANCE)

        payload, ok = self.service.health()
        self.assertTrue(ok, payload["problems"])
        self.assertFalse(payload["components"][HEARTBEAT_SCHEDULER]["expected"])

    def test_the_poller_is_held_to_its_configured_interval(self):
        # A 5-minute poll interval must not read as a stalled poller.
        self.service.config.poll_interval_sec = 300
        self.age_the_service(3600)
        self.beat_all(ago_sec=600)
        payload, _ = self.service.health()
        self.assertFalse(payload["components"][HEARTBEAT_POLLER]["stale"])
        self.assertTrue(payload["components"][HEARTBEAT_SCHEDULER]["stale"])

    def test_an_unreadable_heartbeat_is_not_treated_as_healthy(self):
        self.age_the_service(3600)
        self.beat_all()
        self.service.db.record_heartbeat(HEARTBEAT_SCHEDULER, ts="not a date")
        payload, ok = self.service.health()
        self.assertFalse(ok)
        self.assertIsNone(payload["components"][HEARTBEAT_SCHEDULER]["age_sec"])


class BackupHealthTests(HealthTestCase):
    def test_a_new_deployment_without_a_backup_yet_is_fine(self):
        self.age_the_service(3600)
        self.beat_all()
        payload, ok = self.service.health()
        self.assertTrue(ok, payload["problems"])
        self.assertIsNone(payload["backup"]["last"])

    def test_days_of_uptime_with_no_backup_is_a_problem(self):
        self.age_the_service(5 * 86400)
        self.beat_all()
        payload, ok = self.service.health()
        self.assertFalse(ok)
        self.assertIn("no database backup", " ".join(payload["problems"]))

    def test_a_recent_backup_is_reported(self):
        self.age_the_service(5 * 86400)
        self.beat_all()
        backup = Path(self.tmp.name) / "sentinel_history-2026-07-21.db"
        self.service.db.backup_to(backup)
        # Filesystem and wall-clock precision need not match on Windows.
        # Test a known recent instant, not whichever clock ticks first.
        now = datetime(2026, 7, 21, 12, tzinfo=timezone.utc)
        recent = (now - timedelta(seconds=60)).timestamp()
        import os
        os.utime(backup, (recent, recent))
        with patch("sentinel.health.datetime") as clock:
            clock.now.return_value = now
            payload, ok = self.service.health()
        self.assertTrue(ok, payload["problems"])
        self.assertEqual(payload["backup"]["age_sec"], 60)
        self.assertEqual(payload["backup"]["name"], backup.name)
        self.assertFalse(payload["backup"]["stale"])

    def test_a_backup_that_stopped_happening_is_a_problem(self):
        self.age_the_service(5 * 86400)
        self.beat_all()
        backup = Path(self.tmp.name) / "sentinel_history-2026-07-01.db"
        self.service.db.backup_to(backup)
        old = (datetime.now() - timedelta(days=6)).timestamp()
        import os
        os.utime(backup, (old, old))

        payload, ok = self.service.health()
        self.assertFalse(ok)
        self.assertTrue(payload["backup"]["stale"])
        self.assertIn("backup is", " ".join(payload["problems"]))


class BackupHealthReadsNoBackupTests(HealthTestCase):
    def test_healthz_never_reads_a_backups_pages(self):
        # 2.17.2: every /healthz ran PRAGMA quick_check on the newest backup,
        # which froze the four waitress threads for minutes on prod.
        self.age_the_service(3600)
        self.beat_all()
        backup = Path(self.tmp.name) / "sentinel_history-2026-07-21.db"
        self.service.db.backup_to(backup)
        from sentinel import maintenance as module
        with patch.object(module, "verify_backup",
                          side_effect=AssertionError("read a backup")) as check:
            payload, ok = self.service.health()
        check.assert_not_called()
        self.assertTrue(ok, payload["problems"])
        self.assertEqual(payload["backup"]["name"], backup.name)
        self.assertFalse(payload["backup"]["verified"])


class HealthzEndpointTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.client = create_app(self.service).test_client()

    def test_healthy_is_200(self):
        self.age_the_service(3600)
        self.beat_all()
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])

    def test_unhealthy_is_503_and_says_why(self):
        # The status code is the contract an uptime ping consumes; the body
        # is what tells the technician which thread stopped.
        self.age_the_service(3600)
        self.beat(HEARTBEAT_POLLER)
        self.beat(HEARTBEAT_MAINTENANCE)
        self.beat(HEARTBEAT_SCHEDULER, ago_sec=7200)

        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 503)
        body = resp.get_json()
        self.assertFalse(body["ok"])
        self.assertTrue(body["problems"])
        self.assertIn("scheduler", body["components"])


class AlertingVisibilityTests(HealthTestCase):
    """Alerting is in-app by policy (in-app alerting spec §5): /healthz
    states the mode and the open-alert counts, and open alerts are visible
    without ever flipping the watchdog's status code."""

    def setUp(self):
        super().setUp()
        self.client = create_app(self.service).test_client()

    def test_healthz_reports_in_app_mode_and_zero_counts(self):
        self.assertEqual(self.service.health()[0]["alerting"],
                         {"mode": "in-app",
                          "active": {"critical": 0, "warning": 0, "info": 0}})

    def test_open_alerts_are_counted(self):
        self.service.alerter.notify("Device DOWN", "Room A went down",
                                    severity="critical", device_name="Room A")
        self.service.alerter.notify("Database Backup Failed", "disk full")
        alerting = self.service.health()[0]["alerting"]
        self.assertEqual(alerting["active"],
                         {"critical": 1, "warning": 1, "info": 0})

    def test_open_alerts_do_not_make_healthz_503(self):
        # Reported, not a problem: the watchdog's contract is "the threads
        # are ticking", and it must not flap at 503 because a class alert
        # is waiting for an ack on the dashboard panel.
        self.service.alerter.notify("Class Missed", "never connected",
                                    severity="critical")
        self.age_the_service(3600)
        self.beat_all()
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json()["alerting"]["active"]["critical"], 1)

    def test_status_no_longer_carries_the_dead_chip_flag(self):
        self.assertNotIn("alerts_configured",
                         self.client.get("/api/status").get_json())


if __name__ == "__main__":
    unittest.main()
