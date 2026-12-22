"""Report query layer (reporting spec §5) — each report is a pure function
of (db, config, range, scope), so fixtures are built directly against the DB
rather than through the API or the orchestrator.
"""

import json
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from sentinel import reports
from sentinel.timeutil import get_zone
from sentinel.config import PexipConfig
from sentinel.constants import NOTE_DROPPED, NOTE_PEXIP_DIALOUT, NOTE_RECOVERED
from sentinel.db import DB
from sentinel.orchestrator import LEG_CONNECTED, LEG_FAILED, Orchestrator

from fixtures import (IP_A, IP_B, ROOM_A, ROOM_B, SIP_A, TIMEZONE,
                      add_occurrence, make_config, room, seed_session)
from helpers import FakeCodec, FakePexip, fast_clock


class ReportsTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(
            [room(ROOM_A, IP_A, "Applegate"), room(ROOM_B, IP_B, "Cedarwood")],
            timezone=TIMEZONE)

    def tearDown(self):
        self.db.close()

    def make_series(self, name="Algebra", vmr="111@x", start="09:00",
                    end="09:45", days="0,1,2,3,4", start_date="2026-01-01",
                    end_date="2026-06-01", participants=("Room A", "Room B")):
        return self.db.schedule.insert_series(name, vmr, start, end, days, start_date,
                                              end_date, json.dumps(list(participants)))

    def make_occurrence(self, series_id, date, status="completed", ended=None):
        add_occurrence(self.db, series_id, date)
        row = next(o for o in self.db.schedule.get_occurrences(date, date)
                  if o["series_id"] == series_id)
        if status != "pending" or ended:
            if ended is None:
                ended = status in ("completed", "degraded", "failed", "missed")
            self.db.schedule.update_occurrence_status(
                row["occurrence_id"], status,
                ended_at=f"{date}T15:00:00Z" if ended else None)
        return row["occurrence_id"]

    def make_session(self, session_id, occurrence_id=None, destination="111@x",
                     created_at="2026-01-05T08:57:00", ended_at=None):
        created_at = self.observed(created_at)
        ended_at = self.observed(ended_at) if ended_at else None
        seed_session(self.db, session_id, destination, created_at, "active",
                     occurrence_id)
        if ended_at:
            self.db.calls.update_session_state(session_id, "disconnected",
                                               ended_at=ended_at)

    def make_leg(self, session_id, device_name, school=None, **fields):
        self.db.calls.record_leg(session_id, device_name, "pending", school=school)
        for key in ("connected_at", "disconnected_at"):
            if fields.get(key):
                fields[key] = self.observed(fields[key])
        if fields:
            self.db.calls.update_leg(session_id, device_name, **fields)

    def observed(self, value):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=get_zone(self.config.timezone))
        return parsed.astimezone(timezone.utc).isoformat()


class ClassDeliveryTests(ReportsTestCase):
    def test_dual_use_statuses_need_end_evidence_in_every_outcome_report(self):
        sid = self.make_series()
        statuses = ("pending", "paused", "starting", "active", "degraded",
                    "failed", "completed", "cancelled", "missed")
        expected = set()
        for day, (status, ended) in enumerate(
                ((status, ended) for status in statuses for ended in (False, True)), 1):
            oid = self.make_occurrence(sid, f"2026-01-{day:02d}", status, ended=ended)
            if status in ("completed", "missed") or status in ("degraded", "failed") and ended:
                expected.add(oid)
        delivery = reports.class_delivery(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(delivery["totals"]["scheduled"], 6)
        self.assertEqual(delivery["totals"]["still_to_run"], 5)
        self.assertEqual(delivery["totals"]["success_rate"], 50.0)
        series = reports.series_reliability(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(series["rows"][0]["scheduled"], 6)
        timing = reports.time_to_connect(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual({row["occurrence_id"] for row in timing["rows"]}, expected)

    def test_totals_count_each_outcome(self):
        sid = self.make_series()
        for date, status in [("2026-01-05", "completed"), ("2026-01-06", "completed"),
                             ("2026-01-07", "degraded"), ("2026-01-08", "failed"),
                             ("2026-01-09", "missed")]:
            self.make_occurrence(sid, date, status)
        result = reports.class_delivery(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["totals"]["scheduled"], 5)
        self.assertEqual(result["totals"]["clean"], 2)
        self.assertEqual(result["totals"]["degraded"], 1)
        self.assertEqual(result["totals"]["failed"], 1)
        self.assertEqual(result["totals"]["missed"], 1)
        self.assertEqual(result["totals"]["success_rate"], 60.0)   # (2+1)/5
        self.assertEqual(result["totals"]["clean_rate"], 40.0)     # 2/5

    def test_still_to_run_is_excluded_from_the_rate(self):
        sid = self.make_series()
        self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_occurrence(sid, "2026-01-06", "pending")
        self.make_occurrence(sid, "2026-01-07", "active")
        result = reports.class_delivery(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["totals"]["scheduled"], 1)
        self.assertEqual(result["totals"]["still_to_run"], 2)
        self.assertEqual(result["totals"]["success_rate"], 100.0)

    def test_grouping_by_series(self):
        s1 = self.make_series(name="Algebra", vmr="1@x")
        s2 = self.make_series(name="Ecology", vmr="2@x")
        self.make_occurrence(s1, "2026-01-05", "completed")
        self.make_occurrence(s2, "2026-01-05", "failed")
        result = reports.class_delivery(self.db, self.config, "2026-01-01",
                                       "2026-01-31", group="series")
        by_name = {r["group"]: r for r in result["rows"]}
        self.assertEqual(by_name["Algebra"]["clean"], 1)
        self.assertEqual(by_name["Ecology"]["failed"], 1)

    def test_grouping_by_school_counts_a_shared_class_for_both_schools(self):
        # Room A is Applegate, Room B is Cedarwood — one class touches both.
        sid = self.make_series(participants=("Room A", "Room B"))
        self.make_occurrence(sid, "2026-01-05", "completed")
        result = reports.class_delivery(self.db, self.config, "2026-01-01",
                                       "2026-01-31", group="school")
        by_school = {r["group"]: r for r in result["rows"]}
        self.assertEqual(by_school["Applegate"]["clean"], 1)
        self.assertEqual(by_school["Cedarwood"]["clean"], 1)

    def test_scoped_by_room_excludes_other_series(self):
        s1 = self.make_series(name="Algebra", vmr="1@x", participants=("Room A",))
        s2 = self.make_series(name="Ecology", vmr="2@x", participants=("Room B",))
        self.make_occurrence(s1, "2026-01-05", "completed")
        self.make_occurrence(s2, "2026-01-05", "failed")
        scope = reports.parse_scope("room", "Room A")
        result = reports.class_delivery(self.db, self.config, "2026-01-01",
                                       "2026-01-31", scope=scope)
        self.assertEqual(result["totals"]["scheduled"], 1)
        self.assertEqual(result["totals"]["clean"], 1)

    def test_scoped_by_series(self):
        s1 = self.make_series(name="Algebra", vmr="1@x")
        s2 = self.make_series(name="Ecology", vmr="2@x")
        self.make_occurrence(s1, "2026-01-05", "completed")
        self.make_occurrence(s2, "2026-01-05", "failed")
        scope = reports.parse_scope("series", str(s2))
        result = reports.class_delivery(self.db, self.config, "2026-01-01",
                                       "2026-01-31", scope=scope)
        self.assertEqual(result["totals"]["scheduled"], 1)
        self.assertEqual(result["totals"]["failed"], 1)

    def test_cancelled_by_an_exception_day_is_reconstructed(self):
        self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        # 2026-01-05 is a Monday matching days_of_week "0,1,2,3,4"; add it as
        # an exception before materializing, so no occurrence row ever exists.
        self.db.schedule.add_exception_day("2026-01-05", "snow day")
        result = reports.class_delivery(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["totals"]["cancelled"], 1)

    def test_bad_scope_kind_raises(self):
        with self.assertRaises(ValueError):
            reports.parse_scope("bogus", "x")


class SeriesReliabilityTests(ReportsTestCase):
    def test_a_live_failed_leg_does_not_change_a_finished_series_worst_room(self):
        sid = self.make_series()
        finished = self.make_occurrence(sid, "2026-01-05", "completed")
        live = self.make_occurrence(sid, "2026-01-06", "failed", ended=False)
        self.make_session(100, occurrence_id=finished)
        self.make_leg(100, "Room A", state=LEG_CONNECTED, connected_at="2026-01-05T09:00:00")
        self.make_session(101, occurrence_id=live, created_at="2026-01-06T09:00:00")
        self.make_leg(101, "Room B", state=LEG_FAILED)
        [row] = reports.series_reliability(self.db, self.config, "2026-01-01", "2026-01-31")["rows"]
        self.assertEqual(row["scheduled"], 1)
        self.assertIsNone(row["worst_room"])

    def test_worst_room_and_median_timing(self):
        sid = self.make_series(start="09:00", end="09:45")
        occ1 = self.make_occurrence(sid, "2026-01-05", "completed")
        occ2 = self.make_occurrence(sid, "2026-01-06", "failed")

        self.make_session(101, occurrence_id=occ1)
        self.make_leg(101, "Room A", school="Applegate", state=LEG_CONNECTED,
                     attempts=1, connected_at="2026-01-05T09:01:00")
        self.make_leg(101, "Room B", school="Cedarwood", state=LEG_CONNECTED,
                     attempts=1, connected_at="2026-01-05T09:02:00")

        self.make_session(102, occurrence_id=occ2)
        self.make_leg(102, "Room A", school="Applegate", state=LEG_FAILED,
                     attempts=2, last_error="unreachable: timeout")

        result = reports.series_reliability(self.db, self.config, "2026-01-01", "2026-01-31")
        row = result["rows"][0]
        self.assertEqual(row["worst_room"], "Room A")
        self.assertEqual(row["scheduled"], 2)
        # Only occ1 completed the set; 2 minutes after the 09:00 bell.
        self.assertEqual(row["median_seconds_to_all_connected"], 120.0)

    def test_retired_series_still_appears_for_historical_range(self):
        sid = self.make_series()
        self.make_occurrence(sid, "2026-01-05", "completed")
        self.db.schedule.deactivate_series(sid, today="2026-01-31")
        result = reports.series_reliability(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(len(result["rows"]), 1)


class TimeToConnectTests(ReportsTestCase):
    def test_seconds_to_all_connected(self):
        # Rooms dial at the bell (spec §5.3), so a healthy class comes up
        # shortly after the scheduled start — inside the 60s on-time grace.
        sid = self.make_series(start="09:00", end="09:45")
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(201, occurrence_id=occ)
        self.make_leg(201, "Room A", connected_at="2026-01-05T09:00:20")
        self.make_leg(201, "Room B", connected_at="2026-01-05T09:00:45")
        result = reports.time_to_connect(self.db, self.config, "2026-01-01", "2026-01-31")
        row = result["rows"][0]
        self.assertEqual(row["seconds_to_all_connected"], 45.0)
        self.assertTrue(row["on_time"])

    def test_mixed_legacy_timing_counts_connections_without_invented_percentiles(self):
        sid = self.make_series(start="09:00", end="09:45")
        for session_id, day, legacy in [(211, "2026-01-05", True), (212, "2026-01-06", False)]:
            occ = self.make_occurrence(sid, day, "completed")
            self.make_session(session_id, occurrence_id=occ, created_at=f"{day}T09:00:00")
            self.make_leg(session_id, "Room A", connected_at=f"{day}T09:00:30")
            if legacy:
                self.db.calls.update_leg(session_id, "Room A", connected_at=f"{day}T09:00:30")
        result = reports.time_to_connect(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["never_completed_the_set"], 0)
        self.assertEqual(result["summary"]["timing_unknown"], 1)
        self.assertEqual(result["summary"]["median_seconds"], 30)
        self.assertEqual(result["summary"]["pct_on_time"], 100)
        series = reports.series_reliability(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(series["rows"][0]["median_seconds_to_all_connected"], 30)

    def test_midnight_class_keeps_connection_evidence_from_previous_date(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                series_id = self.make_series(name=f"Midnight {legacy}", start="00:01", end="00:45")
                occ = self.make_occurrence(series_id, "2026-01-06", "completed")
                session_id = 221 + int(legacy)
                self.make_session(session_id, occurrence_id=occ, created_at="2026-01-05T23:59:00")
                for room in ("Room A", "Room B"):
                    self.make_leg(session_id, room, connected_at="2026-01-06T00:01:30")
                    if legacy:
                        self.db.calls.update_leg(session_id, room, connected_at="2026-01-06T00:01:30")
                if legacy:
                    self.db.conn.execute("UPDATE call_sessions SET created_at=? WHERE id=?",
                                         ("2026-01-05T23:59:00", session_id))
                    self.db.commit()
                result = reports.time_to_connect(self.db, self.config, "2026-01-06", "2026-01-06")
                row = next(row for row in result["rows"] if row["occurrence_id"] == occ)
                self.assertEqual(row["room_count"], 2)
                self.assertFalse(row["never_completed_the_set"])
                self.assertEqual(row["timing_unknown"], legacy)
                self.assertEqual(row["seconds_to_all_connected"], None if legacy else 30)
                series = reports.series_reliability(self.db, self.config, "2026-01-06", "2026-01-06")
                row = next(row for row in series["rows"] if row["series_id"] == series_id)
                self.assertEqual(row["median_seconds_to_all_connected"], None if legacy else 30)
                # Room history still places this dial on the previous local date.
                self.assertEqual(self.db.calls.legs_in_range("2026-01-06", "2026-01-06"), [])

    def test_a_room_that_never_connected_is_excluded_from_the_timing_but_counted(self):
        sid = self.make_series(start="09:00", end="09:45")
        occ = self.make_occurrence(sid, "2026-01-05", "degraded")
        self.make_session(202, occurrence_id=occ)
        self.make_leg(202, "Room A", connected_at="2026-01-05T09:00:30")
        self.make_leg(202, "Room B", state=LEG_FAILED)
        result = reports.time_to_connect(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["never_completed_the_set"], 1)
        self.assertIsNone(result["summary"]["median_seconds"])

    def test_exactly_at_the_grace_boundary_is_on_time(self):
        sid = self.make_series(start="09:00", end="09:45")
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(203, occurrence_id=occ)
        self.make_leg(203, "Room A", connected_at="2026-01-05T09:01:00")
        result = reports.time_to_connect(self.db, self.config, "2026-01-01", "2026-01-31")
        row = result["rows"][0]
        self.assertEqual(row["seconds_to_all_connected"], 60.0)
        self.assertTrue(row["on_time"])

    def test_past_the_grace_window_is_not_on_time(self):
        sid = self.make_series(start="09:00", end="09:45")
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(204, occurrence_id=occ)
        self.make_leg(204, "Room A", connected_at="2026-01-05T09:05:00")
        result = reports.time_to_connect(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertFalse(result["rows"][0]["on_time"])
        self.assertEqual(result["summary"]["pct_on_time"], 0.0)


class RoomReliabilityTests(ReportsTestCase):
    def test_counts_by_room(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "degraded")
        self.make_session(301, occurrence_id=occ)
        self.make_leg(301, "Room A", school="Applegate", state=LEG_CONNECTED,
                     attempts=2, connected_at="2026-01-05T09:01:00")
        self.make_leg(301, "Room B", school="Cedarwood", state=LEG_FAILED,
                     attempts=2, last_error="unreachable: timeout")
        result = reports.room_reliability(self.db, self.config, "2026-01-01", "2026-01-31")
        by_room = {r["device_name"]: r for r in result["rows"]}
        self.assertEqual(by_room["Room A"]["connected_after_retry"], 1)
        self.assertEqual(by_room["Room A"]["connected_first_try"], 0)
        self.assertEqual(by_room["Room B"]["failed"], 1)
        self.assertEqual(by_room["Room B"]["most_common_error"], "unreachable: timeout")

    def test_fallback_and_mid_class_drops_are_flagged(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(302, occurrence_id=occ)
        self.make_leg(302, "Room A", school="Applegate", state=LEG_CONNECTED,
                     attempts=1, connected_at="2026-01-05T09:01:00",
                     note="connected via Pexip dial-out")
        self.make_leg(302, "Room B", school="Cedarwood", state=LEG_CONNECTED,
                     attempts=1, connected_at="2026-01-05T09:01:00",
                     note="recovered mid-class (re-dial 1)", redials=1)
        result = reports.room_reliability(self.db, self.config, "2026-01-01", "2026-01-31")
        by_room = {r["device_name"]: r for r in result["rows"]}
        self.assertEqual(by_room["Room A"]["connected_via_fallback"], 1)
        self.assertEqual(by_room["Room B"]["redials"], 1)

    def test_scoped_by_school_uses_the_frozen_leg_school(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(303, occurrence_id=occ)
        self.make_leg(303, "Room A", school="Applegate", state=LEG_CONNECTED,
                     connected_at="2026-01-05T09:01:00")
        self.make_leg(303, "Room B", school="Cedarwood", state=LEG_CONNECTED,
                     connected_at="2026-01-05T09:01:00")
        scope = reports.parse_scope("school", "Applegate")
        result = reports.room_reliability(self.db, self.config, "2026-01-01",
                                         "2026-01-31", scope=scope)
        self.assertEqual([r["device_name"] for r in result["rows"]], ["Room A"])


class EndpointUptimeTests(ReportsTestCase):
    def test_aggregates_across_days(self):
        self.db.fleet.upsert_daily_room_stats("2026-01-05", "Room A", "Applegate",
                                              100, 90, 40, 38, 0.0, 1, 300, 2, 0)
        self.db.fleet.upsert_daily_room_stats("2026-01-06", "Room A", "Applegate",
                                              100, 95, 40, 39, 0.0, 0, 0, 1, 0)
        result = reports.endpoint_uptime(self.db, self.config, "2026-01-05", "2026-01-06")
        row = result["rows"][0]
        self.assertEqual(row["uptime_pct_24h"], 92.5)
        self.assertEqual(row["outages"], 1)
        self.assertEqual(row["longest_outage_sec"], 300)

    def test_series_scope_is_a_documented_no_op(self):
        self.db.fleet.upsert_daily_room_stats("2026-01-05", "Room A", "Applegate",
                                              100, 90, 40, 38, 0.0, 1, 300, 2, 0)
        scope = reports.parse_scope("series", "1")
        result = reports.endpoint_uptime(self.db, self.config, "2026-01-05",
                                        "2026-01-05", scope=scope)
        self.assertEqual(len(result["rows"]), 1)


class UsageMinutesTests(ReportsTestCase):
    def test_delivered_minutes_from_connected_and_disconnected(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(401, occurrence_id=occ)
        self.make_leg(401, "Room A", connected_at="2026-01-05T09:00:00",
                     disconnected_at="2026-01-05T09:30:00")
        result = reports.usage_minutes(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["delivered_total_minutes"], 30.0)
        self.assertEqual(result["summary"]["delivered_legs_estimated"], "0 of 1")

    def test_falls_back_to_session_ended_at_and_flags_estimated(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(402, occurrence_id=occ, ended_at="2026-01-05T09:20:00")
        self.make_leg(402, "Room A", connected_at="2026-01-05T09:00:00")
        result = reports.usage_minutes(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["delivered_total_minutes"], 20.0)
        self.assertEqual(result["summary"]["delivered_legs_estimated"], "1 of 1")

    def test_falls_back_to_the_occurrences_scheduled_end(self):
        sid = self.make_series(start="09:00", end="09:45")
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(403, occurrence_id=occ)      # no ended_at
        self.make_leg(403, "Room A", connected_at="2026-01-05T09:00:00")
        result = reports.usage_minutes(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["delivered_total_minutes"], 45.0)
        self.assertEqual(result["summary"]["delivered_legs_estimated"], "1 of 1")

    def test_a_leg_that_never_connected_has_no_usage(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "failed")
        self.make_session(404, occurrence_id=occ)
        self.make_leg(404, "Room A", state=LEG_FAILED, last_error="unreachable: x")
        result = reports.usage_minutes(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["delivered_total_minutes"], 0.0)
        self.assertEqual(result["summary"]["delivered_legs_estimated"], "0 of 0")

    def test_observed_minutes_come_from_the_rollup_not_the_call_log(self):
        self.db.fleet.upsert_daily_room_stats("2026-01-05", "Room A", "Applegate",
                                              100, 90, 40, 38, 75.0, 0, 0, 0, 0)
        result = reports.usage_minutes(self.db, self.config, "2026-01-05", "2026-01-05")
        self.assertEqual(result["summary"]["observed_total_minutes"], 75.0)


class ErrorsAndFailuresTests(ReportsTestCase):
    def test_categorizes_dial_errors(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "failed")
        self.make_session(501, occurrence_id=occ)
        self.make_leg(501, "Room A", state=LEG_FAILED, last_error="rejected: 404")
        self.make_leg(501, "Room B", state=LEG_FAILED,
                     last_error="unreachable: timeout")
        result = reports.errors_and_failures(self.db, self.config, "2026-01-01", "2026-01-31")
        causes = {r["cause"]: r["count"] for r in result["rows"]}
        self.assertEqual(causes["dial_rejected"], 1)
        self.assertEqual(causes["codec_unreachable"], 1)

    def test_missed_occurrences_are_named(self):
        sid = self.make_series()
        self.make_occurrence(sid, "2026-01-05", "missed")
        result = reports.errors_and_failures(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(len(result["missed_occurrences"]), 1)
        causes = {r["cause"]: r["count"] for r in result["rows"]}
        self.assertEqual(causes["occurrences_missed"], 1)

    def test_durable_events_are_counted_with_a_previous_period_trend(self):
        self.db.fleet.record_event("__service__", "2026-01-05T09:00:00",
                                   "clock_jump", detail="x")
        self.db.fleet.record_event("__service__", "2025-12-05T09:00:00",
                                   "clock_jump", detail="x")
        result = reports.errors_and_failures(self.db, self.config,
                                            "2026-01-01", "2026-01-31")
        row = next(r for r in result["rows"] if r["cause"] == "clock_jump")
        self.assertEqual(row["count"], 1)

    def test_top_errors_are_verbatim(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "failed")
        self.make_session(502, occurrence_id=occ)
        self.make_leg(502, "Room A", state=LEG_FAILED,
                     last_error="unreachable: connection refused")
        result = reports.errors_and_failures(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertIn(("unreachable: connection refused", 1), result["top_errors"])


class LegNoteClassificationTests(ReportsTestCase):
    """The reports classify legs by the notes the orchestrator writes; both
    sides read the same constants, and the text stays as the board shows it."""

    def test_the_note_text_is_what_the_board_shows(self):
        self.assertEqual(NOTE_PEXIP_DIALOUT, "connected via Pexip dial-out")
        self.assertEqual(NOTE_DROPPED, "dropped mid-class")
        self.assertEqual(NOTE_RECOVERED, "recovered mid-class")

    def test_a_fallback_rescue_the_orchestrator_records_is_counted(self):
        config = make_config(
            [room(ROOM_A, IP_A, "Applegate", sip_uri=SIP_A, auto_answer=True)],
            timezone=TIMEZONE, dial_direction="codec")
        codec = FakeCodec()
        codec.set(ROOM_A, dial_ok=False, connects=False)
        sleep_fn, monotonic_fn = fast_clock()
        orch = Orchestrator(config, codec, self.db, lambda m: None,
                            pexip_client=FakePexip(), sleep_fn=sleep_fn,
                            monotonic_fn=monotonic_fn)
        orch.connect_now([ROOM_A], "111@x", occurrence_id=None,
                         background=False)
        [leg] = orch.sessions_snapshot()[0]["legs"]
        self.assertEqual(leg["note"], NOTE_PEXIP_DIALOUT)

        # The report's days are the config's local dates, not the machine's.
        today = datetime.now(ZoneInfo(TIMEZONE)).strftime("%Y-%m-%d")
        rooms = reports.room_reliability(self.db, config, today, today)
        self.assertEqual(rooms["rows"][0]["connected_via_fallback"], 1)
        causes = {r["cause"]: r["count"] for r in reports.errors_and_failures(
            self.db, config, today, today)["rows"]}
        self.assertEqual(causes["fallback_rescued"], 1)

    def test_drop_and_recovery_notes_as_written_are_counted(self):
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(601, occurrence_id=occ)
        # The forms the orchestrator writes: a room given up on, one back
        # after a re-dial, one found still in the conference.
        self.make_leg(601, "Room A", state=LEG_FAILED, note=NOTE_DROPPED,
                      drop_count=None)
        self.make_leg(601, "Room B", state=LEG_CONNECTED,
                      connected_at="2026-01-05T09:01:00",
                      note=f"{NOTE_RECOVERED} (re-dial 1)")
        self.make_leg(601, "College", state=LEG_CONNECTED,
                      connected_at="2026-01-05T09:01:00",
                      note=f"{NOTE_RECOVERED} (already in the conference)")
        result = reports.errors_and_failures(self.db, self.config,
                                             "2026-01-01", "2026-01-31")
        causes = {r["cause"]: r["count"] for r in result["rows"]}
        self.assertEqual(causes["mid_class_drops"], 1)
        self.assertEqual(causes["mid_class_recovered"], 2)


class ServiceSelfReportTests(ReportsTestCase):
    def test_counts_durable_self_report_events(self):
        self.db.fleet.record_event("__service__", "2026-01-05T09:00:00",
                                   "service_downtime", detail="gap_sec=7200")
        self.db.fleet.record_event("__service__", "2026-01-06T09:00:00",
                                   "watchdog_alert", detail="x")
        self.db.record_heartbeat("scheduler", ts="2026-01-06T09:00:00")
        result = reports.service_self_report(self.db, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["downtime_windows"], 1)
        self.assertEqual(result["summary"]["watchdog_alerts_fired"], 1)
        self.assertEqual(result["rows"][0]["component"], "scheduler")


class MediaQualityTests(ReportsTestCase):
    def test_degraded_legs_are_reported_with_worst_and_median_loss(self):
        config = make_config(
            [room(ROOM_A, IP_A, "Applegate"), room(ROOM_B, IP_B, "Cedarwood")],
            timezone=TIMEZONE,
            pexip=PexipConfig(address="https://pexip.example"))
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "degraded")
        self.make_session(601, occurrence_id=occ)
        self.make_leg(601, "Room A", state=LEG_CONNECTED,
                     connected_at="2026-01-05T09:00:00",
                     quality_flag="degraded", max_packet_loss_pct=8.0)
        result = reports.media_quality(self.db, config, "2026-01-01", "2026-01-31")
        self.assertFalse(result["no_data"])
        self.assertEqual(result["rows"][0]["worst_loss_pct"], 8.0)

    def test_nothing_measured_reads_as_no_data_not_fine(self):
        result = reports.media_quality(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertTrue(result["no_data"])
        self.assertEqual(result["rows"], [])

    def test_a_clean_sampled_leg_with_no_pexip_is_data(self):
        # #569: the codec's counters count; a clean class is "no problems".
        sid = self.make_series()
        occ = self.make_occurrence(sid, "2026-01-05", "completed")
        self.make_session(602, occurrence_id=occ)
        self.make_leg(602, "Room A", state=LEG_CONNECTED,
                      connected_at="2026-01-05T09:00:00",
                      quality_flag="ok", max_packet_loss_pct=0.4)
        result = reports.media_quality(self.db, self.config, "2026-01-01",
                                       "2026-01-31")
        self.assertIsNone(self.config.pexip)
        self.assertFalse(result["no_data"])
        self.assertEqual(result["rows"], [])


class ScheduleInventoryTests(ReportsTestCase):
    def test_peak_concurrency_across_overlapping_classes(self):
        s1 = self.make_series(name="A", vmr="1@x", start="09:00", end="10:00")
        s2 = self.make_series(name="B", vmr="2@x", start="09:30", end="10:30")
        self.make_occurrence(s1, "2026-01-05", "completed")
        self.make_occurrence(s2, "2026-01-05", "completed")
        result = reports.schedule_inventory(self.db, self.config, "2026-01-01", "2026-01-31")
        # Each series has 2 rooms; both classes overlap 09:30-10:00, so peak
        # concurrent legs is 4.
        self.assertEqual(result["summary"]["peak_concurrent_legs"], 4)

    def test_non_overlapping_classes_do_not_stack(self):
        s1 = self.make_series(name="A", vmr="1@x", start="09:00", end="09:45")
        s2 = self.make_series(name="B", vmr="2@x", start="10:00", end="10:45")
        self.make_occurrence(s1, "2026-01-05", "completed")
        self.make_occurrence(s2, "2026-01-05", "completed")
        result = reports.schedule_inventory(self.db, self.config, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["peak_concurrent_legs"], 2)


class ExceptionDayImpactTests(ReportsTestCase):
    def test_reports_cancelled_count_per_day(self):
        self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.db.schedule.add_exception_day("2026-01-05", "snow day")
        result = reports.exception_day_impact(self.db, "2026-01-01", "2026-01-31")
        self.assertEqual(result["rows"], [{"date": "2026-01-05",
                                          "district": "All",
                                          "reason": "snow day", "cancelled": 1,
                                          "trimmed": 0}])
        self.assertEqual(result["summary"]["total_cancelled"], 1)

    def test_a_series_deactivated_before_the_exception_day_is_not_counted(self):
        # F26: a series retired long before an exception day used to still
        # count as "expected" on it, for as long as the date fell inside
        # the series' original start/end range — nothing recorded *when*
        # it was actually retired.
        sid = self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.db.schedule.deactivate_series(sid, today="2026-01-02")  # before the snow day
        self.db.schedule.add_exception_day("2026-01-05", "snow day")
        result = reports.exception_day_impact(self.db, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["total_cancelled"], 0)

    def test_a_series_deactivated_after_the_exception_day_is_still_counted(self):
        sid = self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.db.schedule.add_exception_day("2026-01-05", "snow day")
        self.db.schedule.deactivate_series(sid, today="2026-01-10")  # after the snow day
        result = reports.exception_day_impact(self.db, "2026-01-01", "2026-01-31")
        self.assertEqual(result["summary"]["total_cancelled"], 1)


class CancelledByRuleTests(ReportsTestCase):
    """A single class called off on a single date (#312).

    The trap this guards is double counting: reports reconstruct
    exception-day cancellations by *absence* of an occurrence, and a
    cancelled row is the first row that exists but did not run.
    """

    def test_a_rule_on_a_plain_day_counts_once(self):
        sid = self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.make_occurrence(sid, "2026-01-05", "pending")
        self.db.schedule.add_cancellation(sid, "2026-01-05", "field trip")
        result = reports.class_delivery(self.db, self.config, "2026-01-01",
                                        "2026-01-31")
        self.assertEqual(result["totals"]["cancelled"], 1)
        # And it is not counted as a class that ran, or one still to run.
        self.assertEqual(result["totals"]["scheduled"], 0)
        self.assertEqual(result["totals"]["still_to_run"], 0)

    def test_a_rule_on_an_exception_day_counts_once(self):
        # Called off by hand, then the snow day closed the district anyway.
        # One class was cancelled, not two.
        sid = self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.db.schedule.add_cancellation(sid, "2026-01-05", "field trip")
        self.db.schedule.add_exception_day("2026-01-05", "snow day")
        self.assertEqual(
            reports.cancelled_by_rule(self.db, "2026-01-01", "2026-01-31"), 0)
        result = reports.class_delivery(self.db, self.config, "2026-01-01",
                                        "2026-01-31")
        self.assertEqual(result["totals"]["cancelled"], 1)

    def test_an_exception_day_still_counts_a_class_cancelled_by_hand(self):
        # The occurrence row exists (status 'cancelled'), so counting by
        # absence had to learn to treat it as absent.
        sid = self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.make_occurrence(sid, "2026-01-05", "cancelled")
        self.db.schedule.add_exception_day("2026-01-05", "snow day")
        by_date = reports.cancelled_by_exceptions(self.db, "2026-01-01",
                                                  "2026-01-31")
        self.assertEqual(by_date["2026-01-05"]["cancelled"], 1)

    def test_rules_outside_the_range_are_not_counted(self):
        sid = self.make_series(start_date="2026-01-01", end_date="2026-06-01")
        self.db.schedule.add_cancellation(sid, "2026-03-10", "field trip")
        self.assertEqual(
            reports.cancelled_by_rule(self.db, "2026-01-01", "2026-01-31"), 0)

    def test_a_rule_on_a_day_the_class_does_not_run_is_not_counted(self):
        # 2026-01-03 is a Saturday; the series runs Monday to Friday.
        sid = self.make_series(start_date="2026-01-01", end_date="2026-01-31")
        self.db.schedule.add_cancellation(sid, "2026-01-03", "typo")
        self.assertEqual(
            reports.cancelled_by_rule(self.db, "2026-01-01", "2026-01-31"), 0)

    def test_scope_filters_which_rules_count(self):
        s1 = self.make_series(name="Algebra", vmr="1@x", participants=("Room A",),
                              start_date="2026-01-01", end_date="2026-01-31")
        s2 = self.make_series(name="Ecology", vmr="2@x", participants=("Room B",),
                              start_date="2026-01-01", end_date="2026-01-31")
        self.db.schedule.add_cancellation(s1, "2026-01-05", "field trip")
        self.db.schedule.add_cancellation(s2, "2026-01-05", "field trip")
        scope = reports.parse_scope("room", "Room A")
        self.assertEqual(
            reports.cancelled_by_rule(self.db, "2026-01-01", "2026-01-31",
                                      self.config, scope), 1)
        self.assertEqual(
            reports.cancelled_by_rule(self.db, "2026-01-01", "2026-01-31"), 2)


class CsvTests(ReportsTestCase):
    def test_to_csv_uses_declared_columns(self):
        sid = self.make_series()
        self.make_occurrence(sid, "2026-01-05", "completed")
        result = reports.class_delivery(self.db, self.config, "2026-01-01", "2026-01-31")
        text = reports.to_csv(result)
        self.assertIn("group,scheduled,clean,degraded,failed,missed,success_rate,clean_rate",
                     text.splitlines()[0])

    def test_to_csv_handles_empty_rows(self):
        result = {"rows": [], "columns": ["a", "b"]}
        text = reports.to_csv(result)
        self.assertEqual(text.strip(), "a,b")


class RunReportTests(ReportsTestCase):
    def test_unknown_report_raises_keyerror(self):
        with self.assertRaises(KeyError):
            reports.run_report("no_such_report", self.db, self.config,
                              "2026-01-01", "2026-01-31")

class RoomScorecardTests(ReportsTestCase):
    def test_room_scorecard_computes_30d_summary_and_trend(self):
        sid = self.make_series()
        occ1 = self.make_occurrence(sid, "2026-01-05", "failed")
        self.make_session(101, occurrence_id=occ1, created_at="2026-01-05T09:00:00")
        self.make_leg(101, "Room A", school="Applegate", state=LEG_FAILED, attempts=2,
                      note="failed to join")

        occ2 = self.make_occurrence(sid, "2026-01-20", "failed")
        self.make_session(102, occurrence_id=occ2, created_at="2026-01-20T09:00:00")
        self.make_leg(102, "Room A", school="Applegate", state=LEG_FAILED, attempts=2,
                      note="dropped mid-class", drop_count=1)

        occ3 = self.make_occurrence(sid, "2026-01-25", "completed")
        self.make_session(103, occurrence_id=occ3, created_at="2026-01-25T09:00:00")
        self.make_leg(103, "Room A", school="Applegate", state=LEG_CONNECTED,
                      connected_at="2026-01-25T09:00:05", attempts=1)

        scorecard = reports.room_scorecard(self.db, self.config, days=30, to_date="2026-01-26")
        self.assertIn("Room A", scorecard)
        card_a = scorecard["Room A"]
        self.assertEqual(card_a["attempts"], 3)
        self.assertEqual(card_a["failed"], 2)
        self.assertEqual(card_a["mid_class_drops"], 1)
        self.assertEqual(card_a["last_failure"], "2026-01-20")
        self.assertEqual(card_a["last_ok"], "2026-01-25T14:00:05+00:00")
        self.assertAlmostEqual(card_a["first_try_pct"], 33.3, places=1)

    def test_worst_decile_rooms(self):
        scorecard = {
            "Room A": {"attempts": 10, "failed": 5, "first_try_pct": 50.0},
            "Room B": {"attempts": 10, "failed": 1, "first_try_pct": 90.0},
            "Room C": {"attempts": 10, "failed": 0, "first_try_pct": 100.0},
        }
        worst = reports.worst_decile_rooms(scorecard)
        self.assertEqual(worst, ["Room A"])


if __name__ == "__main__":
    unittest.main()

