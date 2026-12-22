"""The tutoring monitor's state machine (#375), driven with a fake Zoom.

The fake returns raw participant records full of personal fields and runs
them through the real minimising step (`zoom._segments`), so the
data-minimisation assertions test the boundary itself, not a fake of it.

All times are the fixture's week (Mon 5 Oct 2026), America/New_York, EDT
(UTC-4): Math Monday is 18:00-19:15 local, 22:00-23:15 UTC.
"""

import re
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sentinel.config import DeviceConfig, TutoringConfig, ZoomConfig
from sentinel.db import DB
from sentinel.tutoring import TutoringMonitor, TutoringStore
from sentinel.tutoring.monitor import (ALREADY_OPEN, AWAITING_REPORT,
                                       NOT_CONFIGURED, NOT_ON_ACCOUNT,
                                       clip_segments, peak_concurrent,
                                       together_seconds)
from sentinel.tutoring.schedule_csv import parse_schedule
from sentinel.tutoring.store import SCHEMA
from sentinel.tutoring.variances import evaluate
from sentinel.tutoring.zoom import _segments
from sentinel.zoom import ZoomError, ZoomNotFound, ZoomRateLimited

from fixtures import make_config

NY = ZoneInfo("America/New_York")
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tutoring_schedule_sample.csv"
TUTOR_ONE = "1000000001"      # Math + Science
TUTOR_TWO = "1000000002"      # Social Studies + English


def local(day, hhmm):
    """2026-10-<day> HH:MM New York, as aware UTC."""
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(2026, 10, day, h, m, tzinfo=NY).astimezone(timezone.utc)


def z(day, hhmm):
    """The same instant as Zoom writes it."""
    return local(day, hhmm).strftime("%Y-%m-%dT%H:%M:%SZ")


# Fields Zoom sends that must never reach the database.
PII = {"name": "Pat Student", "user_name": "Pat Student",
       "email": "pat.student@example.org", "user_email": "pat.student@example.org",
       "ip_address": "198.51.100.23", "location": "Forestview (US)",
       "device": "iPad", "network_type": "Cellular", "pc_name": "PATS-IPAD",
       "leave_reason": "Pat Student left the meeting",
       "registrant_id": "reg-77", "customer_key": "ck-77"}


def person(who, join, leave=None, **extra):
    """A raw Zoom participant record for person `who`."""
    record = dict(PII)
    record.update({"participant_user_id": f"zoom-user-{who}",
                   "id": f"zoom-id-{who}", "user_id": f"join-{who}",
                   "name": f"Person {who}", "email": f"{who}@example.org",
                   "join_time": join})
    if leave:
        record["leave_time"] = leave
    record.update(extra)
    return record


class FakeZoomClient:
    """What the monitor calls, scripted per meeting and per instance."""

    def __init__(self):
        self.calls = []
        self.live = {}              # meeting id -> {"start","end","participants"}
        self.live_records = {}      # meeting id -> [raw records]
        self.instances = {}         # meeting id -> [{"uuid","start"}]
        self.reports = {}           # uuid -> {"start","end","participants"}
        self.report_records = {}    # uuid -> [raw records]
        self.not_ours = set()
        self.fail = None            # an exception every call raises

    def _call(self, name, *args):
        self.calls.append((name,) + args)
        if self.fail is not None:
            raise self.fail

    def live_meeting(self, meeting_id):
        self._call("live", meeting_id)
        return self.live.get(meeting_id)

    def on_account(self, meeting_id):
        self._call("on_account", meeting_id)
        if meeting_id in self.not_ours:
            raise ZoomNotFound("GET -> HTTP 404 (code 3001)", 404, 3001)
        return True

    def live_participants(self, meeting_id, keys):
        self._call("live_participants", meeting_id)
        return _segments(self.live_records.get(meeting_id, []), keys)

    def past_instances(self, meeting_id):
        self._call("instances", meeting_id)
        if meeting_id in self.not_ours:
            raise ZoomNotFound("GET -> HTTP 404 (code 3001)", 404, 3001)
        return list(self.instances.get(meeting_id, []))

    def report_meeting(self, uuid):
        self._call("report", uuid)
        return self.reports.get(uuid)

    def report_participants(self, uuid, keys):
        self._call("report_participants", uuid)
        return _segments(self.report_records.get(uuid, []), keys)

    def start_live(self, meeting_id, start, records=()):
        self.live[meeting_id] = {"start": start, "end": None,
                                 "participants": len(records)}
        self.live_records[meeting_id] = list(records)

    def end_live(self, meeting_id):
        self.live.pop(meeting_id, None)
        self.live_records.pop(meeting_id, None)

    def add_instance(self, meeting_id, uuid, start, end, records):
        self.instances.setdefault(meeting_id, []).append(
            {"uuid": uuid, "start": start})
        self.reports[uuid] = {"start": start, "end": end,
                              "participants": len(records)}
        self.report_records[uuid] = list(records)


def configured(zoom=True):
    return make_config(devices=[DeviceConfig(name="R", school="S",
                                             ip="10.0.0.1")],
                       zoom=(ZoomConfig("acct", "client", "secret") if zoom
                             else ZoomConfig()))


class MonitorTestCase(unittest.TestCase):
    zoom = True

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.store = TutoringStore(self.db)
        self.config = configured(self.zoom)
        self.fake = FakeZoomClient()
        self.built = []
        self.logs = []

        def factory(zoom_config):
            self.built.append(zoom_config)
            return self.fake

        self.monitor = TutoringMonitor(self.store, self.config,
                                       self.logs.append,
                                       client_factory=factory)
        parsed = parse_schedule(FIXTURE.read_text(encoding="utf-8"))
        self.store.replace_weeks(parsed.sessions, self.config.timezone)

    def tearDown(self):
        self.db.close()

    def session(self, date, start, course):
        row = next(r for r in self.store.sessions_between(date, date)
                   if r["start_time"] == start and r["course"] == course)
        return self.store.get_session(row["id"])

    def math(self):
        return self.session("2026-10-05", "18:00", "Math")

    def tick(self, day, hhmm):
        self.monitor.tick(now=local(day, hhmm))


class NotConfiguredTests(MonitorTestCase):
    zoom = False

    def test_no_client_is_built_and_no_call_is_made(self):
        for hhmm in ("08:00", "17:55", "18:30", "20:00"):
            self.tick(5, hhmm)
        self.assertEqual(self.built, [])
        self.assertEqual(self.fake.calls, [])

    def test_sessions_in_or_past_their_window_read_unknown(self):
        self.tick(5, "18:30")
        math = self.math()
        self.assertEqual(math["state"], "unknown")
        self.assertEqual(math["state_detail"], NOT_CONFIGURED)
        self.assertIsNone(math["finalized_at"])
        later = self.session("2026-10-06", "08:45", "Science")
        self.assertEqual(later["state"], "scheduled")
        status = self.monitor.status()
        self.assertFalse(status["zoom_configured"])
        self.assertEqual(status["reason"], NOT_CONFIGURED)

    def test_credentials_supplied_later_fill_in_the_past_session(self):
        self.tick(5, "18:30")
        self.config.zoom = ZoomConfig("acct", "client", "secret")
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:01"),
                               local(5, "19:14"),
                               [person("t", z(5, "18:01"), z(5, "19:14"))])
        self.tick(5, "20:00")
        math = self.math()
        self.assertEqual(math["state"], "completed")
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(len(self.built), 1)


class LiveThenReportTests(MonitorTestCase):
    def test_a_session_from_scheduled_to_completed(self):
        # Before the lead window: nothing is asked about this meeting.
        # (Tutor Two's afternoon sessions are already in their report phase.)
        self.tick(5, "17:45")
        self.assertEqual(self.math()["state"], "scheduled")
        self.assertEqual([c for c in self.fake.calls if TUTOR_ONE in c], [])

        # Lead window, not started.
        self.tick(5, "17:52")
        self.assertEqual(self.math()["state"], "waiting")
        self.assertIn(("live", TUTOR_ONE), self.fake.calls)

        # Past start + grace, still nothing.
        self.tick(5, "18:06")
        math = self.math()
        self.assertEqual(math["state"], "not_started")
        self.assertIsNone(math["finalized_at"])

        # The tutor starts at 18:07 (late); two people in.
        self.fake.start_live(TUTOR_ONE, local(5, "18:07"), [
            person("tutor", z(5, "18:07")),
            person("s1", z(5, "18:08"))])
        self.tick(5, "18:10")
        math = self.math()
        self.assertEqual(math["state"], "live")
        self.assertEqual(math["participants_now"], 2)
        self.assertEqual(math["peak_participants"], 2)
        self.assertEqual(math["start_delay_sec"], 7 * 60)
        self.assertIsNone(math["actual_end_utc"])
        self.assertEqual(len(self.store.segments(math["id"])), 2)

        # One leaves.
        self.fake.live_records[TUTOR_ONE][1]["leave_time"] = z(5, "18:40")
        self.tick(5, "18:45")
        math = self.math()
        self.assertEqual(math["participants_now"], 1)
        self.assertEqual(math["peak_participants"], 2)

        # Ended; between the end and the first report read it is provisional.
        self.fake.end_live(TUTOR_ONE)
        self.tick(5, "19:20")
        math = self.math()
        self.assertEqual(math["state"], "late_start")
        self.assertEqual(math["state_detail"], AWAITING_REPORT)
        self.assertIsNone(math["finalized_at"])
        self.assertEqual(math["participants_now"], 0)

        # The report: the durable record wins and the session is final.
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:07"),
                               local(5, "19:16"), [
            person("tutor", z(5, "18:07"), z(5, "19:16")),
            person("s1", z(5, "18:08"), z(5, "18:40")),
            person("s1", z(5, "18:42"), z(5, "19:10")),
            person("s2", z(5, "18:30"), z(5, "19:00"))])
        self.tick(5, "19:31")
        math = self.math()
        self.assertEqual(math["state"], "late_start")
        self.assertIsNone(math["state_detail"])
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(math["distinct_participants"], 3)
        self.assertEqual(math["peak_participants"], 3)
        self.assertEqual(math["actual_end_utc"], local(5, "19:16").isoformat())
        # Clipped to the window: the tutor's segment ends at 19:15.
        ends = [s["left_at_utc"] for s in self.store.segments(math["id"])]
        self.assertEqual(max(ends), local(5, "19:15").isoformat())

        # Final means final: no more calls about it.
        before = len(self.fake.calls)
        self.tick(5, "20:30")
        self.assertFalse(any(c[1:] == (TUTOR_ONE,) for c in
                             self.fake.calls[before:]))

    def test_an_on_time_start_completes(self):
        self.fake.start_live(TUTOR_ONE, local(5, "17:58"),
                             [person("tutor", z(5, "17:58"))])
        self.tick(5, "18:01")
        self.assertEqual(self.math()["state"], "live")
        self.assertEqual(self.math()["start_delay_sec"], -120)
        self.fake.end_live(TUTOR_ONE)
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "17:58"),
                               local(5, "19:15"),
                               [person("tutor", z(5, "17:58"), z(5, "19:15"))])
        self.tick(5, "19:31")
        math = self.math()
        self.assertEqual(math["state"], "completed")
        self.assertEqual(math["distinct_participants"], 1)

    def test_lateness_within_the_grace_is_on_time(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:05"),
                             [person("tutor", z(5, "18:05"))])
        self.tick(5, "18:06")
        self.fake.end_live(TUTOR_ONE)
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:05"),
                               local(5, "19:15"), [])
        self.tick(5, "19:31")
        self.assertEqual(self.math()["state"], "completed")

    def test_a_meeting_open_before_the_bell_is_not_this_sessions_start(self):
        # Something else on the link runs until 17:58; this session's own
        # meeting starts at 18:20.
        self.fake.start_live(TUTOR_ONE, local(5, "17:00"),
                             [person("other", z(5, "17:00"))])
        self.tick(5, "17:55")
        math = self.math()
        self.assertEqual(math["state"], "waiting")
        self.assertEqual(math["state_detail"], ALREADY_OPEN)
        self.assertEqual(math["participants_now"], 1)
        self.assertIsNone(math["actual_start_utc"])
        self.fake.end_live(TUTOR_ONE)
        self.fake.start_live(TUTOR_ONE, local(5, "18:20"))
        self.tick(5, "18:21")
        self.assertEqual(self.math()["start_delay_sec"], 20 * 60)

    def test_no_meeting_at_all_is_not_started_at_the_cutoff(self):
        self.tick(5, "18:30")
        self.tick(5, "19:31")
        math = self.math()
        self.assertEqual(math["state"], "not_started")
        self.assertEqual(math["state_detail"], AWAITING_REPORT)
        self.assertIsNone(math["finalized_at"])
        # Retried on the report cadence, not every tick.
        asked = self.fake.calls.count(("instances", TUTOR_ONE))
        self.tick(5, "19:35")
        self.assertEqual(self.fake.calls.count(("instances", TUTOR_ONE)), asked)
        self.tick(5, "22:16")            # 19:15 + 180 min
        math = self.math()
        self.assertEqual(math["state"], "not_started")
        self.assertIsNotNone(math["finalized_at"])

    def test_a_report_that_never_arrives_settles_on_live_data(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"),
                             [person("tutor", z(5, "18:00"))])
        self.tick(5, "18:30")
        self.fake.end_live(TUTOR_ONE)
        self.tick(5, "22:16")
        math = self.math()
        self.assertEqual(math["state"], "completed")
        self.assertIn("live polling", math["state_detail"])
        self.assertIsNotNone(math["finalized_at"])

    def test_a_lagging_report_is_waited_for(self):
        self.fake.instances[TUTOR_ONE] = [{"uuid": "m1",
                                           "start": local(5, "18:00")}]
        self.tick(5, "19:31")             # listed, but no report yet
        self.assertIsNone(self.math()["finalized_at"])
        self.fake.reports["m1"] = {"start": local(5, "18:00"),
                                   "end": local(5, "19:15"), "participants": 1}
        self.fake.report_records["m1"] = [
            person("tutor", z(5, "18:00"), z(5, "19:15"))]
        self.tick(5, "19:42")
        self.assertEqual(self.math()["state"], "completed")
        self.assertIsNotNone(self.math()["finalized_at"])

    def test_a_still_running_meeting_holds_the_report(self):
        # The tutor restarted at 19:00 and is still going at 19:31; the
        # 18:00 instance alone is not the whole session.
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:00"),
                               local(5, "18:55"), [])
        self.fake.start_live(TUTOR_ONE, local(5, "19:00"))
        self.tick(5, "19:31")
        self.assertIsNone(self.math()["finalized_at"])
        self.fake.end_live(TUTOR_ONE)
        self.fake.add_instance(TUTOR_ONE, "m2", local(5, "19:00"),
                               local(5, "19:40"), [])
        self.tick(5, "19:45")
        math = self.math()
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(math["actual_end_utc"], local(5, "19:40").isoformat())


class VarianceMeasurementTests(MonitorTestCase):
    """#454: the time with two people in at once, and an early end, as the
    monitor measures them live and then from the report."""

    def codes(self, row, day, hhmm):
        return [f["code"] for f in evaluate(row, self.config.tutoring,
                                            local(day, hhmm))]

    def test_together_is_measured_live_and_replaced_by_the_report(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"), [
            person("tutor", z(5, "18:00")),
            person("s1", z(5, "18:05"))])
        self.tick(5, "18:20")
        self.assertEqual(self.math()["together_sec"], 15 * 60)
        self.tick(5, "18:30")
        self.assertEqual(self.math()["together_sec"], 25 * 60)
        # A read that has lost the student's segment does not lower it.
        self.fake.live_records[TUTOR_ONE] = [person("tutor", z(5, "18:00"))]
        self.tick(5, "18:40")
        self.assertEqual(self.math()["together_sec"], 25 * 60)

        # The report says the student left at 18:15 and came back for
        # 18:50-19:00 on two devices at once: 10 + 10 minutes, fewer than
        # live polling believed, and the report is the authority.
        self.fake.end_live(TUTOR_ONE)
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:00"),
                               local(5, "19:15"), [
            person("tutor", z(5, "18:00"), z(5, "19:15")),
            person("s1", z(5, "18:05"), z(5, "18:15")),
            person("s1", z(5, "18:50"), z(5, "19:00")),
            person("s1", z(5, "18:52"), z(5, "18:58"))])
        self.tick(5, "19:31")
        math = self.math()
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(math["together_sec"], 20 * 60)
        self.assertIsInstance(math["together_sec"], int)
        # 20 of 75 minutes is under 75%.
        self.assertEqual(self.codes(math, 5, "19:31"), ["short_together"])

    def test_a_restarted_meeting_under_counts_until_the_report(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"), [
            person("tutor", z(5, "18:00")), person("s1", z(5, "18:00"))])
        self.tick(5, "18:25")
        self.assertEqual(self.math()["together_sec"], 25 * 60)
        # The meeting drops at 18:30; the next poll finds it gone.
        self.fake.end_live(TUTOR_ONE)
        self.tick(5, "18:31")
        math = self.math()
        self.assertEqual(math["state"], "completed")
        self.assertEqual(math["actual_end_utc"], local(5, "18:31").isoformat())

        # The tutor starts it again: a new instance, a new read's keys.
        self.fake.start_live(TUTOR_ONE, local(5, "18:35"), [
            person("tutor", z(5, "18:35")), person("s1", z(5, "18:36"))])
        self.tick(5, "18:46")
        math = self.math()
        self.assertEqual(math["state"], "live")
        self.assertIsNone(math["actual_end_utc"])     # live again: no end
        self.assertEqual(math["start_delay_sec"], 0)  # the first start holds
        # 10 minutes in this instance and 25 seen in the last: the larger
        # stands, not the sum — the documented under-count.
        self.assertEqual(math["together_sec"], 25 * 60)
        self.tick(5, "19:10")
        self.assertEqual(self.math()["together_sec"], 34 * 60)

        # The report sees both instances under one key map: 30 + 39.
        self.fake.end_live(TUTOR_ONE)
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:00"),
                               local(5, "18:30"), [
            person("tutor", z(5, "18:00"), z(5, "18:30")),
            person("s1", z(5, "18:00"), z(5, "18:30"))])
        self.fake.add_instance(TUTOR_ONE, "m2", local(5, "18:35"),
                               local(5, "19:15"), [
            person("tutor", z(5, "18:35"), z(5, "19:15")),
            person("s1", z(5, "18:36"), z(5, "19:15"))])
        self.tick(5, "19:31")
        math = self.math()
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(math["together_sec"], 69 * 60)
        self.assertEqual(math["actual_end_utc"], local(5, "19:15").isoformat())
        self.assertEqual(self.codes(math, 5, "19:31"), [])

    def test_an_early_end_is_recorded_from_live_polling(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"), [
            person("tutor", z(5, "18:00")), person("s1", z(5, "18:00"))])
        self.tick(5, "18:30")
        self.assertIsNone(self.math()["actual_end_utc"])
        # It ended at 18:49; the 18:50 poll is the first to see it gone.
        self.fake.end_live(TUTOR_ONE)
        self.tick(5, "18:50")
        math = self.math()
        self.assertEqual(math["state"], "completed")
        self.assertEqual(math["actual_end_utc"], local(5, "18:50").isoformat())
        self.assertEqual(math["participants_now"], 0)
        self.assertEqual(self.codes(math, 5, "18:50"), ["early_end"])
        self.assertEqual(evaluate(math, self.config.tutoring,
                                  local(5, "18:50"))[0]["minutes"], 25)
        # Later polls keep the first sighting, and so does the wait for
        # the report.
        self.tick(5, "18:52")
        self.tick(5, "19:20")
        math = self.math()
        self.assertEqual(math["state_detail"], AWAITING_REPORT)
        self.assertEqual(math["actual_end_utc"], local(5, "18:50").isoformat())

        # Zoom's own end replaces the poll's.
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:00"),
                               local(5, "18:49"), [
            person("tutor", z(5, "18:00"), z(5, "18:49")),
            person("s1", z(5, "18:00"), z(5, "18:49"))])
        self.tick(5, "19:31")
        math = self.math()
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(math["actual_end_utc"], local(5, "18:49").isoformat())
        # 49 minutes together of 75 is under 75% too: an early end usually
        # carries both flags.
        flags = evaluate(math, self.config.tutoring, local(5, "19:31"))
        self.assertEqual([(f["code"], f["minutes"]) for f in flags],
                         [("early_end", 26), ("short_together", 49)])

    def test_a_meeting_running_at_the_end_has_no_end_until_the_report(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"), [
            person("tutor", z(5, "18:00")), person("s1", z(5, "18:00"))])
        self.tick(5, "19:14")
        self.tick(5, "19:20")                 # past the end, before the report
        math = self.math()
        self.assertEqual(math["state"], "completed")
        self.assertEqual(math["state_detail"], AWAITING_REPORT)
        self.assertIsNone(math["actual_end_utc"])
        # Ran to the end, not ended early; 74 of 75 minutes together.
        self.assertEqual(math["together_sec"], 74 * 60)
        self.assertEqual(self.codes(math, 5, "19:20"), [])

    def test_status_carries_the_variance_thresholds(self):
        self.config.tutoring = TutoringConfig(
            early_end_grace_min=3, min_together_pct=60)
        status = self.monitor.status()
        self.assertEqual((status["late_start_grace_min"],
                          status["early_end_grace_min"],
                          status["min_together_pct"]), (5, 3, 60))


class MigrationTests(unittest.TestCase):
    def test_an_existing_table_gains_together_sec(self):
        # The table as it was before #454: everything but the new column.
        old = re.sub(r"\n\s*together_sec INTEGER,[^\n]*", "", SCHEMA)
        self.assertNotIn("together_sec", old)
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        with db.locked():
            db.conn.executescript(old)
            db.conn.execute(
                "INSERT INTO tutoring_sessions (week_start, date, start_time,"
                " end_time, starts_at_utc, ends_at_utc, course, meeting_id,"
                " state, peak_participants) VALUES ('2026-10-05',"
                " '2026-10-05', '18:00', '19:15', '2026-10-05T22:00:00+00:00',"
                " '2026-10-05T23:15:00+00:00', 'Math', '1000000001',"
                " 'completed', 3)")
            db.conn.commit()

        store = TutoringStore(db)
        with db.locked():
            columns = [r[1] for r in db.conn.execute(
                "PRAGMA table_info(tutoring_sessions)")]
        self.assertIn("together_sec", columns)
        row = store.get_session(1)
        self.assertIsNone(row["together_sec"])        # not measured
        self.assertEqual((row["state"], row["peak_participants"]),
                         ("completed", 3))
        store.update_observation(1, together_sec=600)
        TutoringStore(db)                             # again: a no-op
        self.assertEqual(store.get_session(1)["together_sec"], 600)


class SharedMeetingTests(MonitorTestCase):
    """Tuesday: English 14:05-15:05 then Social Studies 15:05-15:30, both on
    Tutor Two's personal meeting ID, run as one Zoom instance."""

    def setUp(self):
        super().setUp()
        self.fake.add_instance(TUTOR_TWO, "pmi-1", local(6, "14:03"),
                               local(6, "15:31"), [
            person("tutor", z(6, "14:03"), z(6, "15:31")),
            person("a", z(6, "14:06"), z(6, "15:04")),
            person("b", z(6, "15:06"), z(6, "15:29")),
        ])
        # An earlier instance the same morning overlaps neither session.
        self.fake.add_instance(TUTOR_TWO, "pmi-0", local(6, "09:00"),
                               local(6, "09:30"),
                               [person("x", z(6, "09:00"), z(6, "09:30"))])

    def test_one_instance_two_sessions_clipped_apart(self):
        self.tick(6, "15:50")
        english = self.session("2026-10-06", "14:05", "English")
        social = self.session("2026-10-06", "15:05", "Social Studies")
        self.assertEqual(english["state"], "completed")
        self.assertEqual(english["distinct_participants"], 2)   # tutor + a
        self.assertEqual(english["peak_participants"], 2)
        self.assertEqual(social["state"], "completed")
        self.assertEqual(social["distinct_participants"], 2)    # tutor + b
        # Running before the bell is on time, not "early".
        self.assertLess(social["start_delay_sec"], 0)
        seg = self.store.segments(social["id"])
        self.assertTrue(all(s["joined_at_utc"] >= local(6, "15:05").isoformat()
                            for s in seg))
        self.assertTrue(all(s["left_at_utc"] <= local(6, "15:30").isoformat()
                            for s in seg))
        # The morning instance was looked at and left out.
        self.assertIn(("report", "pmi-0"), self.fake.calls)
        self.assertNotIn(("report_participants", "pmi-0"), self.fake.calls)

    def test_one_read_per_meeting_per_tick(self):
        self.tick(6, "15:50")
        self.assertEqual(self.fake.calls.count(("instances", TUTOR_TWO)), 1)
        self.assertEqual(self.fake.calls.count(("report", "pmi-1")), 1)

    def test_live_reads_are_shared_too(self):
        self.fake.start_live(TUTOR_TWO, local(6, "14:03"),
                             [person("tutor", z(6, "14:03"))])
        self.tick(6, "15:00")        # English live, Social Studies in lead
        self.assertEqual(self.fake.calls.count(("live", TUTOR_TWO)), 1)
        english = self.session("2026-10-06", "14:05", "English")
        social = self.session("2026-10-06", "15:05", "Social Studies")
        self.assertEqual(english["state"], "live")
        self.assertEqual(social["state"], "waiting")
        self.assertEqual(social["state_detail"], ALREADY_OPEN)


class NotOurMeetingTests(MonitorTestCase):
    def test_a_meeting_not_on_our_account_is_quietly_unknown(self):
        self.fake.not_ours.add(TUTOR_ONE)
        self.tick(5, "18:10")
        math = self.math()
        self.assertEqual(math["state"], "unknown")
        self.assertEqual(math["state_detail"], NOT_ON_ACCOUNT)
        # Membership is cached: no Heavy live read is spent on it.
        self.assertNotIn(("live", TUTOR_ONE), self.fake.calls)
        self.tick(5, "18:20")
        self.assertEqual(self.fake.calls.count(("on_account", TUTOR_ONE)), 1)
        # Still unknown after the session, and final at the cutoff.
        self.tick(5, "19:31")
        self.assertEqual(self.math()["state"], "unknown")
        self.assertIsNone(self.math()["finalized_at"])
        self.tick(5, "22:16")
        self.assertEqual(self.math()["state"], "unknown")
        self.assertIsNotNone(self.math()["finalized_at"])
        self.assertEqual(self.monitor.status()["last_error"], None)

    def test_not_ours_is_rechecked_sooner_than_ours(self):
        self.fake.not_ours.add(TUTOR_ONE)
        self.tick(5, "18:10")
        self.fake.not_ours.discard(TUTOR_ONE)          # the link was fixed
        self.tick(5, "18:30")
        self.assertEqual(self.fake.calls.count(("on_account", TUTOR_ONE)), 1)
        self.tick(5, "18:41")
        self.assertEqual(self.fake.calls.count(("on_account", TUTOR_ONE)), 2)
        self.assertEqual(self.math()["state"], "not_started")

    def test_a_meeting_seen_live_is_ours_whatever_the_list_says(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"))
        self.tick(5, "18:01")
        self.fake.end_live(TUTOR_ONE)
        self.fake.not_ours.add(TUTOR_ONE)
        self.tick(5, "22:16")
        self.assertEqual(self.math()["state"], "completed")


class ErrorAndBackoffTests(MonitorTestCase):
    def test_rate_limit_halts_every_call_until_retry_after(self):
        self.fake.fail = ZoomRateLimited("429", 300)
        self.tick(5, "18:10")
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIsNotNone(self.monitor.status()["backoff_until"])
        self.fake.fail = None
        self.tick(5, "18:12")
        self.assertEqual(len(self.fake.calls), 1)          # still backing off
        self.tick(5, "18:16")
        self.assertGreater(len(self.fake.calls), 1)

    def test_a_zoom_failure_reads_unknown_with_the_reason(self):
        self.fake.fail = ZoomError("GET -> HTTP 500")
        self.tick(5, "18:10")
        math = self.math()
        self.assertEqual(math["state"], "unknown")
        self.assertIn("HTTP 500", math["state_detail"])
        self.assertIn("HTTP 500", self.monitor.status()["last_error"])

    def test_the_last_error_clears_once_zoom_answers_again(self):
        self.fake.fail = ZoomError("GET -> HTTP 500")
        self.tick(5, "18:10")
        self.assertIsNotNone(self.monitor.status()["last_error"])
        self.fake.fail = None
        self.tick(5, "18:12")
        self.assertIsNone(self.monitor.status()["last_error"])

    def test_a_failure_does_not_unmake_a_live_session(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"))
        self.tick(5, "18:01")
        self.fake.fail = ZoomError("GET -> HTTP 502")
        self.tick(5, "18:03")
        math = self.math()
        self.assertEqual(math["state"], "live")
        self.assertIn("HTTP 502", math["state_detail"])

    def test_a_report_failure_retries_then_settles_at_the_cutoff(self):
        self.fake.start_live(TUTOR_ONE, local(5, "18:00"))
        self.tick(5, "18:01")
        self.fake.end_live(TUTOR_ONE)
        self.fake.fail = ZoomError("GET -> HTTP 503")
        self.tick(5, "19:31")
        self.assertIsNone(self.math()["finalized_at"])
        self.tick(5, "22:16")
        math = self.math()
        self.assertIsNotNone(math["finalized_at"])
        self.assertEqual(math["state"], "completed")
        self.assertIn("HTTP 503", math["state_detail"])

    def test_new_credentials_rebuild_the_client(self):
        self.tick(5, "18:10")
        self.config.zoom = ZoomConfig("acct", "client", "rotated")
        self.tick(5, "18:12")
        self.assertEqual(len(self.built), 2)


class DataMinimisationTests(MonitorTestCase):
    def test_no_participant_identity_reaches_the_database(self):
        records = [person("alpha", z(5, "18:01"), z(5, "19:00")),
                   person("beta", z(5, "18:02"))]
        self.fake.start_live(TUTOR_ONE, local(5, "18:01"), records)
        self.tick(5, "18:30")
        self.fake.end_live(TUTOR_ONE)
        self.fake.add_instance(TUTOR_ONE, "m1", local(5, "18:01"),
                               local(5, "19:15"), [
            person("alpha", z(5, "18:01"), z(5, "19:00")),
            person("beta", z(5, "18:02"), z(5, "19:15"))])
        self.tick(5, "19:31")
        self.assertIsNotNone(self.math()["finalized_at"])

        dump = []
        with self.db.locked():
            for table in ("tutoring_sessions", "tutoring_segments"):
                dump += [repr(row) for row in self.db.conn.execute(
                    f"SELECT * FROM {table}")]
            columns = {table: [r[1] for r in self.db.conn.execute(
                f"PRAGMA table_info({table})")]
                for table in ("tutoring_sessions", "tutoring_segments")}
        text = "\n".join(dump)
        forbidden = set(PII.values()) | {
            "Person alpha", "Person beta", "alpha@example.org",
            "beta@example.org", "zoom-user-alpha", "zoom-id-alpha",
            "join-alpha", "zoom-user-beta", "p0", "p1"}
        for value in forbidden:
            self.assertNotIn(value, text)
        self.assertEqual(columns["tutoring_segments"],
                         ["id", "session_id", "joined_at_utc", "left_at_utc"])
        for column in columns["tutoring_sessions"]:
            for word in ("name", "email"):
                if word in column:
                    # Only the tutor's, from the CSV.
                    self.assertTrue(column.startswith("tutor_"), column)

    def test_the_store_refuses_anything_but_observation_fields(self):
        with self.assertRaises(ValueError):
            self.store.update_observation(self.math()["id"],
                                          participant_name="Pat")


class HelperTests(unittest.TestCase):
    def t(self, minute):
        return datetime(2026, 10, 5, 22, minute, tzinfo=timezone.utc)

    def test_clip(self):
        start, end = self.t(10), self.t(50)
        got = clip_segments([("a", self.t(0), self.t(20)),
                             ("b", self.t(0), self.t(5)),
                             ("c", self.t(45), None),
                             ("d", self.t(55), self.t(59)),
                             ("e", self.t(30), None)],
                            start, end, default_leave=self.t(59))
        self.assertEqual(got, [("a", self.t(10), self.t(20)),
                               ("c", self.t(45), self.t(50)),
                               ("e", self.t(30), self.t(50))])
        open_ = clip_segments([("c", self.t(45), None)], start, end)
        self.assertEqual(open_, [("c", self.t(45), None)])

    def test_peak_counts_people_not_connections(self):
        segs = [("a", self.t(0), self.t(30)), ("a", self.t(10), self.t(20)),
                ("b", self.t(5), self.t(15)), ("c", self.t(15), self.t(25))]
        # At 10-15 a and b are in (a twice); c joins as b leaves.
        self.assertEqual(peak_concurrent(segs, self.t(59)), 2)
        self.assertEqual(peak_concurrent([], self.t(59)), 0)
        self.assertEqual(peak_concurrent([("a", self.t(0), None),
                                          ("b", self.t(1), None)],
                                         self.t(5)), 2)

    def test_together_counts_people_not_connections(self):
        t = self.t
        # One person on two overlapping devices is never two people.
        self.assertEqual(together_seconds([("a", t(0), t(30)),
                                           ("a", t(10), t(20))], t(59)), 0)
        # A leave and a join at the same instant are not together.
        self.assertEqual(together_seconds([("a", t(0), t(10)),
                                           ("b", t(10), t(20))], t(59)), 0)
        # a 0-30 (twice over 10-20), b 5-15, c joins 15-25 as b leaves:
        # two people from 5 to 25, never three.
        segs = [("a", t(0), t(30)), ("a", t(10), t(20)),
                ("b", t(5), t(15)), ("c", t(15), t(25))]
        self.assertEqual(together_seconds(segs, t(59)), 20 * 60)
        self.assertEqual(together_seconds(segs, t(59), at_least=3), 0)
        self.assertEqual(together_seconds(segs, t(59), at_least=1), 30 * 60)
        self.assertEqual(together_seconds([], t(59)), 0)

    def test_together_open_segments_run_to_until(self):
        t = self.t
        self.assertEqual(together_seconds([("a", t(0), None),
                                           ("b", t(1), None)], t(5)), 4 * 60)

    def test_together_after_clipping(self):
        t = self.t
        # The window is 10-50. From the report: b's open segment ends when
        # the instance did (59), then both are clipped to the window.
        clipped = clip_segments([("a", t(0), t(59)), ("b", t(40), None)],
                                t(10), t(50), default_leave=t(59))
        self.assertEqual(together_seconds(clipped, t(50)), 10 * 60)
        # Live at 45: b is still in, and counts up to now.
        clipped = clip_segments([("a", t(0), None), ("b", t(40), None)],
                                t(10), t(50))
        self.assertEqual(together_seconds(clipped, t(45)), 5 * 60)
        # Time before the window does not count.
        clipped = clip_segments([("a", t(0), t(20)), ("b", t(0), t(20))],
                                t(10), t(50))
        self.assertEqual(together_seconds(clipped, t(50)), 10 * 60)


class LifecycleTests(MonitorTestCase):
    zoom = False

    def test_start_ticks_and_stop_joins(self):
        ticked = threading.Event()
        real = self.monitor.tick

        def tick(now=None):
            real(now)
            ticked.set()

        self.monitor.tick = tick
        self.assertTrue(self.monitor.start())
        self.assertFalse(self.monitor.start())           # idempotent
        self.assertTrue(ticked.wait(5))
        self.assertTrue(self.monitor.is_alive())
        self.assertTrue(self.monitor.stop())
        self.assertFalse(self.monitor.is_alive())
        self.assertTrue(self.monitor.stop())             # already stopped

    def test_wake_ticks_without_waiting_out_the_interval(self):
        ticks = []
        second = threading.Event()

        def tick(now=None):
            ticks.append(1)
            if len(ticks) >= 2:
                second.set()

        self.monitor.tick = tick
        self.monitor.start()
        try:
            deadline = datetime.now() + timedelta(seconds=5)
            while not ticks and datetime.now() < deadline:
                pass
            self.monitor.wake()           # the interval is 90 s
            self.assertTrue(second.wait(5))
        finally:
            self.monitor.stop()

    def test_a_tick_that_raises_does_not_kill_the_loop(self):
        calls = []

        def tick(now=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")

        self.monitor.tick = tick
        self.monitor.config.tutoring = TutoringConfig(poll_interval_sec=30)
        self.monitor._wake_event.wait = lambda timeout: (
            self.monitor._stop_event.is_set() or len(calls) >= 2)
        self.monitor.start()
        deadline = datetime.now() + timedelta(seconds=5)
        while len(calls) < 2 and datetime.now() < deadline:
            pass
        self.monitor.stop()
        self.assertGreaterEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
