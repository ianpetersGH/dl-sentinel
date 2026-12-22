"""Process elapsed clocks and persisted instants must survive DST and NTP."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fixtures import make_config, make_service
from sentinel.constants import HEARTBEAT_POLLER, SERVICE_EVENT_DEVICE
from sentinel.db import DB
from sentinel.health import _backup_health
from sentinel.maintenance import (LAST_BACKUP_SETTING, LAST_FEEDBACK_CHECK_SETTING,
                                  MaintenanceThread)
from sentinel.timeutil import age_seconds, get_zone
from sentinel.upgrade.updater import _tick_after_start

UTC = timezone.utc
NY = get_zone("America/New_York")


class PersistedClockTests(unittest.TestCase):
    def test_spring_forward_is_one_elapsed_minute(self):
        self.assertEqual(age_seconds("2026-03-08T01:59:30-05:00",
                                     datetime(2026, 3, 8, 3, 0, 30, tzinfo=NY)), 60)

    def test_fall_back_distinguishes_both_folds(self):
        now = datetime(2026, 11, 1, 1, 0, 30, tzinfo=NY, fold=1)
        self.assertEqual(age_seconds("2026-11-01T01:59:30-04:00", now), 60)
        self.assertEqual(age_seconds("2026-11-01T01:00:30-04:00", now), 3600)

    def test_legacy_and_future_values_are_unknown(self):
        now = datetime(2026, 12, 4, 12, tzinfo=UTC)
        for value in ("2026-11-01T01:30:00", "2026-03-08T02:30:00",
                      "2026-12-04T12:01:00+00:00", "bad", None):
            with self.subTest(value=value):
                self.assertIsNone(age_seconds(value, now))

    def test_upgrade_gate_accepts_utc_and_legacy_package_heartbeats(self):
        started = datetime(2026, 3, 8, 1, 59, 30, tzinfo=NY)
        self.assertTrue(_tick_after_start(
            datetime(2026, 3, 8, 7, 0, 30, tzinfo=UTC), started))
        self.assertFalse(_tick_after_start(
            datetime(2026, 3, 8, 6, 59, 20, tzinfo=UTC), started))
        host_start = started.astimezone().replace(tzinfo=None)
        self.assertTrue(_tick_after_start(host_start + timedelta(seconds=1), started))
        self.assertFalse(_tick_after_start(host_start - timedelta(minutes=1), started))
        self.assertFalse(_tick_after_start(None, started))

    def test_restart_does_not_assign_a_zone_to_legacy_heartbeat(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        db.record_heartbeat("scheduler", ts="2026-03-08T01:59:30")
        service = make_service(make_config(), db)
        self.assertNotIn("service_downtime", [e[1] for e in
                         db.fleet.device_events(SERVICE_EVENT_DEVICE)])
        self.assertTrue(any("heartbeat age is unknown" in line for line in service._log))

    def test_downtime_uses_latest_instant_not_lexicographic_offset(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        db.record_heartbeat("poller", ts="2026-12-04T13:00:00+03:00")
        db.record_heartbeat("scheduler", ts="2026-12-04T11:59:00+00:00")
        with patch("sentinel.service.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=UTC)
            make_service(make_config(), db)
        self.assertNotIn("service_downtime", [e[1] for e in
                         db.fleet.device_events(SERVICE_EVENT_DEVICE)])

    def test_mixed_legacy_heartbeat_does_not_invent_a_downtime_window(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        db.record_heartbeat("poller", ts="2020-01-01T00:00:00+00:00")
        db.record_heartbeat("scheduler", ts="2026-12-04T07:00:00")
        make_service(make_config(), db)
        self.assertNotIn("service_downtime", [e[1] for e in
                         db.fleet.device_events(SERVICE_EVENT_DEVICE)])


class ProcessClockTests(unittest.TestCase):
    def test_future_or_invalid_backup_time_does_not_claim_recent_coverage(self):
        service = make_service(make_config())
        self.addCleanup(service.db.close)
        now = datetime(2026, 12, 4, 12, tzinfo=UTC)
        for stamp in ("2026-12-05T12:00:00+00:00", "bad", "2026-12-04T07:00:00"):
            with self.subTest(stamp=stamp), patch.object(
                    service.maintenance_thread, "latest_backup",
                    return_value=("copy.db", stamp, 100)):
                problems = []
                backup = _backup_health(service, now, 3600, problems)
            self.assertTrue(backup["stale"])
            self.assertIsNone(backup["age_sec"])
            self.assertEqual(problems, ["the newest database backup has an unknown age (copy.db)"])

    def test_daily_maintenance_uses_configured_date_and_hour(self):
        instant = datetime(2026, 7, 22, 6, 30, tzinfo=UTC)
        for zone, expected in (("America/Los_Angeles", "2026-07-21"),
                               ("America/New_York", None)):
            with self.subTest(zone=zone), tempfile.TemporaryDirectory() as tmp:
                db = DB(Path(":memory:"))
                try:
                    maint = MaintenanceThread(
                        db, lambda _: None, config=make_config(timezone=zone),
                        backup_dir=Path(tmp), now_fn=lambda: instant)
                    maint.tick()
                    self.assertEqual(db.get_setting(LAST_BACKUP_SETTING), expected)
                finally:
                    db.close()

    def test_heartbeat_uses_elapsed_clock_and_reopening_forgets_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.db"
            db = DB(path)
            with patch("sentinel.db.time.monotonic", return_value=100):
                stamp = db.record_heartbeat("scheduler")
            self.assertEqual(datetime.fromisoformat(stamp).utcoffset(), timedelta(0))
            with patch("sentinel.db.time.monotonic", return_value=160):
                self.assertEqual(db.heartbeat_age("scheduler"), 60)
            db.close()
            restarted = DB(path)
            try:
                self.assertEqual(restarted.get_heartbeats()["scheduler"]["ts"], stamp)
                self.assertIsNone(restarted.heartbeat_age("scheduler"))
            finally:
                restarted.close()

    def test_rolled_back_heartbeat_is_not_current_evidence(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        with self.assertRaises(ValueError), db.transaction():
            db.record_heartbeat("scheduler")
            raise ValueError("rollback")
        self.assertIsNone(db.heartbeat_age("scheduler"))

    def test_rollback_restores_prior_heartbeat_with_repeated_or_changed_wall_time(self):
        for repeated in (True, False):
            with self.subTest(repeated=repeated):
                db = DB(Path(":memory:"))
                try:
                    wall = datetime(2026, 12, 4, 12, tzinfo=UTC)
                    with patch("sentinel.db.datetime", wraps=datetime) as clock, \
                            patch("sentinel.db.time.monotonic", return_value=100) as mono:
                        clock.now.return_value = wall
                        stamp = db.record_heartbeat("scheduler")
                        clock.now.return_value = wall if repeated else wall + timedelta(seconds=100)
                        mono.return_value = 200
                        with self.assertRaises(ValueError), db.transaction():
                            db.record_heartbeat("scheduler")
                            raise ValueError("rollback")
                        mono.return_value = 210
                        self.assertEqual(db.heartbeat_age("scheduler"), 110)
                        self.assertEqual(db.get_heartbeats()["scheduler"]["ts"], stamp)
                finally:
                    db.close()

    def test_nested_rollback_keeps_the_outer_transaction_heartbeat(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        with patch("sentinel.db.time.monotonic", return_value=100) as mono:
            db.record_heartbeat("scheduler")
            with db.transaction():
                mono.return_value = 200
                db.record_heartbeat("scheduler")
                with self.assertRaises(ValueError), db.transaction():
                    mono.return_value = 300
                    db.record_heartbeat("scheduler")
                    raise ValueError("inner rollback")
                mono.return_value = 310
                self.assertEqual(db.heartbeat_age("scheduler"), 110)
            self.assertEqual(db.heartbeat_age("scheduler"), 110)

    def test_health_elapsed_ages_ignore_wall_clock_jumps(self):
        with patch("sentinel.service.time.monotonic", return_value=100):
            service = make_service(make_config())
        self.addCleanup(service.db.close)
        service.last_outcome_monotonic = 130
        with patch("sentinel.db.time.monotonic", return_value=150):
            service.db.record_heartbeat(HEARTBEAT_POLLER)
        for wall in (datetime(2026, 3, 8, 7, tzinfo=UTC),
                     datetime(2025, 1, 1, tzinfo=UTC)):
            with patch("sentinel.health.datetime", wraps=datetime) as clock, \
                    patch("sentinel.health.time.monotonic", return_value=160):
                clock.now.return_value = wall
                payload, _ = service.health()
            self.assertEqual(payload["uptime_sec"], 60)
            self.assertEqual(payload["seconds_since_last_poll_outcome"], 30)
            self.assertEqual(payload["components"][HEARTBEAT_POLLER]["age_sec"], 10)

    def test_feedback_interval_is_monotonic_then_utc_on_restart(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        mono = [100]
        checks = []
        def make():
            return MaintenanceThread(db, lambda _: None, hour=25,
                                     feedback_check_fn=lambda: checks.append(1),
                                     monotonic_fn=lambda: mono[0])
        maint = make()
        first = datetime(2026, 3, 8, 1, 59, 30, tzinfo=NY)
        maint._maybe_check_feedback(first)
        self.assertEqual(db.get_setting(LAST_FEEDBACK_CHECK_SETTING),
                         "2026-03-08T06:59:30+00:00")
        mono[0] += 60
        later = datetime(2026, 3, 8, 3, 0, 30, tzinfo=NY)
        maint._maybe_check_feedback(later)
        make()._maybe_check_feedback(later)
        self.assertEqual(len(checks), 1)
        mono[0] += 3600
        maint._maybe_check_feedback(first - timedelta(days=1))
        self.assertEqual(len(checks), 2)

    def test_legacy_feedback_runs_once_then_uses_elapsed_interval(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        db.set_setting(LAST_FEEDBACK_CHECK_SETTING, "2026-11-01T01:30:00")
        checks = []
        maint = MaintenanceThread(db, lambda _: None, hour=25,
                                  feedback_check_fn=lambda: checks.append(1),
                                  monotonic_fn=lambda: 10)
        now = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=1)
        maint._maybe_check_feedback(now)
        maint._maybe_check_feedback(now)
        self.assertEqual(len(checks), 1)
