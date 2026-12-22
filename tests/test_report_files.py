"""The weekly and monthly report files, which MaintenanceThread writes.

Driven by tick() with an injected clock. The backup hour is pushed past
midnight so a tick writes reports and nothing else.
"""

import html
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from fixtures import local_clock, make_config
from helpers import FakeAlerter
from sentinel.constants import SERVICE_EVENT_DEVICE
from sentinel.db import DB
from sentinel.maintenance import MaintenanceThread

TEST_DATE = "2026-01-15"


class ReportTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.alerter = FakeAlerter()
        self.log = []
        self.clock = datetime(2026, 1, 15)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.reports_dir = Path(tmp.name)

    def tearDown(self):
        self.db.close()

    def maintenance(self, config=None):
        return MaintenanceThread(self.db, self.log.append, self.alerter,
                                 config=config, hour=25,
                                 now_fn=local_clock(lambda: self.clock),
                                 reports_dir=self.reports_dir)

    def add_series(self, start="09:00", end="10:00", start_date=TEST_DATE,
                   end_date=TEST_DATE):
        return self.db.schedule.insert_series(
            "Algebra 2", "12345@example.org", start, end, "3", start_date,
            end_date, json.dumps(["Room A", "Room B"]))

    # -- digest files (in-app alerting spec §6) -----------------------

    def report_files(self, kind):
        return sorted(self.reports_dir.glob(f"{kind}-*.html"))

    def report_text(self, kind):
        """The newest written digest of `kind`, unescaped back to the
        plain text the composers built."""
        return html.unescape(self.report_files(kind)[-1]
                             .read_text(encoding="utf-8"))

    def report_writes(self, kind):
        """How many times a digest of `kind` was actually written — the
        log line is the write receipt, so overwrites are countable."""
        return sum(1 for line in self.log
                   if f"{kind.capitalize()} report written" in line)

    def test_digest_does_not_report_an_unfinished_failure_as_an_outcome(self):
        sid = self.add_series()
        self.db.schedule.add_occurrence(sid, TEST_DATE)
        occ = self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE)[0]
        self.db.schedule.update_occurrence_status(occ["occurrence_id"], "failed")
        config = make_config(sip=True, auto_answer=True)
        sched = self.maintenance(config=config)
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        weekly = self.report_text("weekly")
        self.assertIn("0 finished", weekly)
        self.assertIn("pending or unfinished: 1", weekly)
        self.assertNotIn("failed: 1", weekly)
        self.assertNotIn("Needs attention", weekly)
        self.clock = datetime(2026, 2, 1, 6, 5)
        sched.tick()
        monthly = self.report_text("monthly")
        self.assertIn("No finished classes", monthly)
        self.assertIn("pending or unfinished: 1", monthly)
        self.assertNotIn("failed: 1", monthly)


class WeeklyReportTests(ReportTestCase):
    def test_report_names_real_outcomes(self):
        sid = self.add_series(start="09:00", end="10:00")
        for date, status in (("2026-01-13", "completed"),
                             ("2026-01-14", "failed"),
                             (TEST_DATE, "missed")):
            self.db.schedule.add_occurrence(sid, date)
            occ = next(r["occurrence_id"] for r in
                       self.db.schedule.get_occurrences(date, date))
            self.db.schedule.update_occurrence_status(
                occ, status, ended_at=f"{date}T15:00:00+00:00")

        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)      # Friday, past 16:00
        sched.tick()

        report = self.report_text("weekly")
        self.assertIn("failed: 1", report)
        self.assertIn("missed: 1", report)
        self.assertIn("Needs attention", report)
        self.assertNotIn("All scheduled series were processed", report)

    def test_the_boundary_friday_is_not_counted_in_two_consecutive_reports(self):
        # F24: the window used to be local-7 to local, inclusive of both
        # ends — 8 days — so a class on the previous Friday appeared in
        # both that week's report and this one's.
        sid = self.add_series(start="09:00", end="10:00")
        for date, status in (("2026-01-09", "completed"),   # previous Friday
                             ("2026-01-16", "failed")):       # this Friday
            self.db.schedule.add_occurrence(sid, date)
            occ = next(r["occurrence_id"] for r in
                       self.db.schedule.get_occurrences(date, date))
            self.db.schedule.update_occurrence_status(
                occ, status, ended_at=f"{date}T15:00:00+00:00")

        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()

        report = self.report_text("weekly")
        self.assertIn("2026-01-10 to 2026-01-16", report)
        self.assertIn("failed: 1", report)
        self.assertNotIn("completed: 1", report)

    def test_report_fires_after_a_missed_minute(self):
        sched = self.maintenance()
        # An exact "== 16:00" match dropped the report entirely whenever no
        # tick landed inside that minute.
        self.clock = datetime(2026, 1, 16, 16, 37)
        sched.tick()
        self.assertEqual(self.report_writes("weekly"), 1)

    def test_report_sends_once_per_week(self):
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        self.clock = datetime(2026, 1, 16, 18, 0)
        sched.tick()
        self.assertEqual(self.report_writes("weekly"), 1)

    def test_report_marker_survives_a_restart(self):
        # F25: _reported_date used to be in-memory only, so a restart
        # between the report firing and the next tick forgot it already
        # went out today and sent it again.
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        self.assertEqual(self.report_writes("weekly"), 1)

        restarted = self.maintenance()   # a fresh MaintenanceThread, same DB
        self.clock = datetime(2026, 1, 16, 18, 0)
        restarted.tick()
        self.assertEqual(self.report_writes("weekly"), 1)

    def test_report_is_enriched_with_the_service_self_report(self):
        # Reporting spec §6.3: the existing weekly digest, enriched with the
        # service's own self-report.
        self.db.record_heartbeat("scheduler", ts="2026-01-16T09:00:00")
        self.db.fleet.record_event(SERVICE_EVENT_DEVICE, "2026-01-14T03:00:00",
                                   "service_downtime", detail="gap_sec=7200")
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        report = self.report_text("weekly")
        self.assertIn("Service self-report", report)
        self.assertIn("Downtime windows: 1", report)
        self.assertIn("scheduler: last heartbeat", report)

    def test_report_says_so_when_the_service_had_no_problems(self):
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        report = self.report_text("weekly")
        self.assertIn("No downtime or watchdog alerts this period.", report)

    def test_output_is_selfcontained_printable_html(self):
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        raw = self.report_files("weekly")[-1].read_text(encoding="utf-8")
        self.assertTrue(raw.startswith("<!DOCTYPE html>"))
        self.assertIn("<title>DL Sentinel weekly report", raw)
        # No external references — the file must print from a bare browser
        # on any machine it is copied to.
        self.assertNotIn("http://", raw)
        self.assertNotIn("https://", raw)

    def test_reports_are_pruned_to_the_newest_keep(self):
        for week in range(13):
            (self.reports_dir / f"weekly-2025-{week:02d}.html").write_text("old")
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()
        names = [p.name for p in self.report_files("weekly")]
        self.assertEqual(len(names), 12)                    # REPORT_KEEP
        self.assertIn("weekly-2026-01-16.html", names)      # newest kept
        self.assertNotIn("weekly-2025-00.html", names)      # oldest gone
        self.assertNotIn("weekly-2025-01.html", names)

    def test_failed_write_alerts_like_a_failed_backup(self):
        blocker = self.reports_dir / "blocker"
        blocker.write_text("a file where the reports dir should go")
        self.reports_dir = blocker / "reports"     # mkdir will fail
        sched = self.maintenance()
        self.clock = datetime(2026, 1, 16, 16, 5)
        sched.tick()                                # must not raise
        self.assertIn("Report Write Failed", self.alerter.titles())
        # The once-per-period marker still advanced — the alert is the
        # retry mechanism (a human), not a tick-storm of failed writes.
        self.assertEqual(
            self.alerter.titles().count("Report Write Failed"), 1)


class MonthlyReportTests(ReportTestCase):
    def maintenance(self, **kw):
        kw.setdefault("config", make_config(sip=True, auto_answer=True))
        return super().maintenance(**kw)

    def test_fires_on_the_first_of_the_month_covering_the_month_just_ended(self):
        sid = self.add_series(start="09:00", end="09:45",
                              start_date="2026-01-01", end_date="2026-01-31")
        for date, status in (("2026-01-05", "completed"), ("2026-01-06", "failed")):
            self.db.schedule.add_occurrence(sid, date)
            occ = next(r["occurrence_id"] for r in self.db.schedule.get_occurrences(date, date))
            self.db.schedule.update_occurrence_status(
                occ, status, ended_at=f"{date}T15:00:00+00:00")

        sched = self.maintenance()
        self.clock = datetime(2026, 2, 1, 6, 5)
        sched.tick()

        report = self.report_text("monthly")
        self.assertIn("2 scheduled class(es)", report)
        self.assertIn("failed: 1", report)
        self.assertIn("Usage minutes", report)

    def test_does_not_fire_before_its_hour_or_on_other_days(self):
        sched = self.maintenance()
        self.clock = datetime(2026, 2, 1, 5, 0)
        sched.tick()
        self.assertEqual(self.report_files("monthly"), [])

        self.clock = datetime(2026, 2, 15, 6, 5)
        sched.tick()
        self.assertEqual(self.report_files("monthly"), [])

    def test_fires_once_per_month(self):
        sched = self.maintenance()
        self.clock = datetime(2026, 2, 1, 6, 5)
        sched.tick()
        self.clock = datetime(2026, 2, 1, 20, 0)
        sched.tick()
        self.assertEqual(self.report_writes("monthly"), 1)

    def test_without_a_config_the_report_is_skipped_not_crashed(self):
        sched = super(MonthlyReportTests, self).maintenance(config=None)
        self.clock = datetime(2026, 2, 1, 6, 5)
        sched.tick()      # must not raise
        self.assertEqual(self.report_files("monthly"), [])

    def test_report_marker_survives_a_restart(self):
        # F25: _monthly_reported_month used to be in-memory only.
        sched = self.maintenance()
        self.clock = datetime(2026, 2, 1, 6, 5)
        sched.tick()
        self.assertEqual(self.report_writes("monthly"), 1)

        restarted = self.maintenance()
        self.clock = datetime(2026, 2, 1, 20, 0)
        restarted.tick()
        self.assertEqual(self.report_writes("monthly"), 1)


if __name__ == "__main__":
    unittest.main()
