"""RollupJob — nightly per-room daily stats (reporting spec §4.1).

Poll/event history is written directly rather than through StatusEngine, so
each test controls exactly what a day looked like.
"""

import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sentinel.constants import STATUS_DOWN, STATUS_IN_CALL, STATUS_OK, STATUS_WARN
from sentinel.db import DB
from sentinel.rollup import LAST_ROLLUP_SETTING, ROLLUP_START_SETTING, RollupJob
from sentinel.status import PollResult, StatusEngine

from fixtures import IP_A, IP_B, ROOM_A, ROOM_B, make_config, room

DATE = "2026-07-20"    # a Monday


class RollupTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config([
            room(ROOM_A, IP_A, "Northview"), room(ROOM_B, IP_B, "Woodview")])
        self.job = RollupJob(self.db, self.config)

    def tearDown(self):
        self.db.close()

    def poll(self, device, hh_mm, status, date=DATE):
        self.db.fleet.record_poll(device, f"{date}T{hh_mm}:00", status, 20)

    def event(self, device, hh_mm, kind, from_status=None, to_status=None,
             detail=None, date=DATE):
        self.db.fleet.record_event(device, f"{date}T{hh_mm}:00", kind,
                                   from_status, to_status, detail)

    def stats(self, device=None, date=DATE):
        rows = self.db.fleet.daily_room_stats_range(date, date, device)
        if device is not None:
            return rows[0] if rows else None
        return rows


class AvailabilityTests(RollupTestCase):
    def test_all_ok_polls_are_fully_up(self):
        for hh in ("06:00", "08:00", "12:00", "16:00"):
            self.poll("Room A", hh, STATUS_OK)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["polls"], 4)
        self.assertEqual(row["up_polls"], 4)

    def test_school_hours_are_split_from_24h(self):
        # 06:00 and 16:00 fall outside the default 07:30-15:30 window.
        for hh in ("06:00", "08:00", "12:00", "16:00"):
            self.poll("Room A", hh, STATUS_OK)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["polls"], 4)
        self.assertEqual(row["hours_polls"], 2)
        self.assertEqual(row["hours_up_polls"], 2)

    def test_down_polls_are_not_up(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.poll("Room A", "09:00", STATUS_DOWN)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["polls"], 2)
        self.assertEqual(row["up_polls"], 1)

    def test_in_call_and_warn_count_as_up(self):
        self.poll("Room A", "08:00", STATUS_IN_CALL)
        self.poll("Room A", "08:01", STATUS_WARN)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["up_polls"], 2)

    def test_a_device_never_polled_that_day_gets_no_row(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.job.run_for_date(DATE)
        self.assertIsNone(self.stats("Room B"))

    def test_school_is_frozen_from_current_config(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.poll("Room B", "08:00", STATUS_OK)
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["school"], "Northview")
        self.assertEqual(self.stats("Room B")["school"], "Woodview")


class PausedRoomTests(RollupTestCase):
    """#50: a room with "monitor": false is excluded from monitoring on
    purpose. Recording its PAUSED polls makes it read 0 % available — the
    same number a room that was dead all day gets, in the report an
    administrator uses to decide which rooms need attention."""

    def test_a_paused_day_leaves_no_row_rather_than_a_zero_one(self):
        # Driven through StatusEngine rather than record_poll: the fix is
        # that a PAUSED classification writes no `polls` row, and rollup's
        # existing "no polls, no row" rule then does the rest. Writing the
        # rows by hand here would test a path the fix does not touch.
        engine = StatusEngine(self.config, self.db)
        device = self.config.devices[0]
        device.monitor = False
        for _ in range(20):
            engine.apply(device, PollResult(device=device, reachable=True))

        self.job.run_for_date(datetime.now().strftime("%Y-%m-%d"))
        self.assertIsNone(self.stats(device.name,
                                     datetime.now().strftime("%Y-%m-%d")))


class OutageTests(RollupTestCase):
    def test_a_single_outage_is_counted(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.poll("Room A", "09:00", STATUS_DOWN)
        self.poll("Room A", "09:05", STATUS_DOWN)
        self.poll("Room A", "09:10", STATUS_DOWN)
        self.poll("Room A", "09:15", STATUS_OK)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["outages"], 1)
        self.assertEqual(row["longest_outage_sec"], 10 * 60)   # 09:00-09:10

    def test_two_outages_separated_by_recovery_are_counted_separately(self):
        self.poll("Room A", "08:00", STATUS_DOWN)
        self.poll("Room A", "08:05", STATUS_OK)
        self.poll("Room A", "09:00", STATUS_DOWN)
        self.poll("Room A", "09:20", STATUS_DOWN)
        self.poll("Room A", "09:30", STATUS_OK)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["outages"], 2)
        self.assertEqual(row["longest_outage_sec"], 20 * 60)   # 09:00-09:20

    def test_an_outage_still_open_at_days_end_is_counted(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.poll("Room A", "23:00", STATUS_DOWN)
        self.poll("Room A", "23:30", STATUS_DOWN)
        self.job.run_for_date(DATE)
        row = self.stats("Room A")
        self.assertEqual(row["outages"], 1)
        self.assertEqual(row["longest_outage_sec"], 30 * 60)


class TransitionTests(RollupTestCase):
    def test_transitions_on_the_day_are_counted(self):
        self.event("Room A", "08:00", "transition", STATUS_OK, STATUS_DOWN)
        self.event("Room A", "08:05", "transition", STATUS_DOWN, STATUS_OK)
        self.poll("Room A", "08:00", STATUS_OK)     # needs a poll to get a row
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["transitions"], 2)

    def test_transitions_outside_the_day_are_not_counted(self):
        self.event("Room A", "08:00", "transition", STATUS_OK, STATUS_DOWN,
                  date="2026-07-19")
        self.poll("Room A", "08:00", STATUS_OK)
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["transitions"], 0)


class UnregisteredTests(RollupTestCase):
    def test_polls_while_unregistered_are_counted(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.event("Room A", "09:00", "transition", STATUS_OK, STATUS_WARN,
                  detail="unregistered")
        self.poll("Room A", "09:30", STATUS_WARN)
        self.poll("Room A", "10:00", STATUS_WARN)
        self.event("Room A", "10:30", "transition", STATUS_WARN, STATUS_OK)
        self.poll("Room A", "11:00", STATUS_OK)
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["unregistered_polls"], 2)

    def test_a_warn_for_a_different_reason_is_not_unregistered(self):
        self.event("Room A", "08:00", "transition", STATUS_OK, STATUS_WARN,
                  detail="slow response")
        self.poll("Room A", "08:30", STATUS_WARN)
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["unregistered_polls"], 0)

    def test_state_carried_over_from_before_the_day_started(self):
        self.event("Room A", "23:00", "transition", STATUS_OK, STATUS_WARN,
                  detail="unregistered", date="2026-07-19")
        self.poll("Room A", "00:30", STATUS_WARN)
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["unregistered_polls"], 1)


class InCallMinutesTests(RollupTestCase):
    def test_a_call_fully_inside_the_day_is_measured(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.event("Room A", "09:00", "call_start")
        self.event("Room A", "09:30", "call_end")
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["in_call_minutes"], 30.0)

    def test_a_call_still_running_at_days_end_is_clipped(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.event("Room A", "23:50", "call_start")
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["in_call_minutes"], 10.0)

    def test_a_call_already_running_when_the_day_started_is_clipped(self):
        self.event("Room A", "23:50", "call_start", date="2026-07-19")
        self.event("Room A", "00:20", "call_end")
        self.poll("Room A", "08:00", STATUS_OK)
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["in_call_minutes"], 20.0)

    def test_two_calls_sum(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.event("Room A", "09:00", "call_start")
        self.event("Room A", "09:15", "call_end")
        self.event("Room A", "10:00", "call_start")
        self.event("Room A", "10:45", "call_end")
        self.job.run_for_date(DATE)
        self.assertEqual(self.stats("Room A")["in_call_minutes"], 60.0)


class IdempotencyTests(RollupTestCase):
    def test_rerunning_a_date_overwrites_rather_than_duplicates(self):
        self.poll("Room A", "08:00", STATUS_OK)
        self.job.run_for_date(DATE)
        self.poll("Room A", "09:00", STATUS_DOWN)
        self.job.run_for_date(DATE)
        rows = self.db.fleet.daily_room_stats_range(DATE, DATE, "Room A")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["polls"], 2)


class CatchUpTests(RollupTestCase):
    def test_first_day_failure_does_not_move_the_floor_after_restart(self):
        self.poll("Room A", "08:00", STATUS_OK, date="2026-06-21")
        with patch.object(self.job, "run_for_date", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.job.catch_up("2026-07-20")
        self.assertIsNone(self.db.get_setting(LAST_ROLLUP_SETTING))
        self.assertEqual(self.db.get_setting(ROLLUP_START_SETTING), "2026-06-21")

        # Tomorrow's initial retention floor is June 22. June 21 still
        # needs aggregation, even though no day completed before restart.
        resumed = RollupJob(self.db, self.config)
        self.assertEqual(resumed.catch_up("2026-07-21"), "2026-07-21")
        self.assertEqual(self.stats("Room A", date="2026-06-21")["polls"], 1)
        self.assertEqual(self.db.get_setting(LAST_ROLLUP_SETTING), "2026-07-21")

    def test_first_run_backfills_from_the_earliest_poll(self):
        self.poll("Room A", "08:00", STATUS_OK, date="2026-07-18")
        self.poll("Room A", "08:00", STATUS_OK, date="2026-07-19")
        self.poll("Room A", "08:00", STATUS_OK, date="2026-07-20")
        self.job.catch_up("2026-07-20")
        rows = self.db.fleet.daily_room_stats_range("2026-07-18", "2026-07-20", "Room A")
        self.assertEqual([r["date"] for r in rows],
                        ["2026-07-18", "2026-07-19", "2026-07-20"])
        self.assertEqual(self.db.get_setting(LAST_ROLLUP_SETTING), "2026-07-20")

    def test_a_later_call_only_rolls_up_new_days(self):
        self.poll("Room A", "08:00", STATUS_OK, date="2026-07-18")
        self.job.catch_up("2026-07-18")
        self.poll("Room A", "08:00", STATUS_DOWN, date="2026-07-19")
        self.job.catch_up("2026-07-19")
        rows = self.db.fleet.daily_room_stats_range("2026-07-18", "2026-07-19", "Room A")
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.db.get_setting(LAST_ROLLUP_SETTING), "2026-07-19")

    def test_a_first_run_walks_back_no_further_than_the_retention_window(self):
        # The floor is counted back from the day after through_date, so it
        # does not drift with the wall clock: before, these fixed dates
        # stopped rolling up once today passed mid-October 2026.
        for date in ("2026-06-20", "2026-06-21", "2026-07-20"):
            self.poll("Room A", "08:00", STATUS_OK, date=date)
        self.job.catch_up("2026-07-20")
        rows = self.db.fleet.daily_room_stats_range("2026-06-01", "2026-07-20", "Room A")
        # 07-21 minus 30 days is 06-21: the day before it is left alone.
        self.assertEqual([r["date"] for r in rows], ["2026-06-21", "2026-07-20"])

    def test_nothing_to_do_before_any_poll_exists(self):
        self.job.catch_up("2026-07-20")
        self.assertIsNone(self.db.get_setting(LAST_ROLLUP_SETTING))


if __name__ == "__main__":
    unittest.main()
