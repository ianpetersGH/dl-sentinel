"""Local wall clock <-> UTC, including the two DST transition days.

The transitions are the whole point: a class authored as "09:00" has to mean
09:00 local on both sides of them, which is a different UTC instant either
side. Comparing local "HH:MM" strings hid that.
"""

import unittest
from datetime import datetime, timezone

from sentinel.timeutil import (
    AMBIGUOUS,
    DEFAULT_TIMEZONE,
    NONEXISTENT,
    get_zone,
    hhmm_to_minutes,
    local_minutes,
    local_to_utc,
    parse_local,
    parse_stored_utc,
    store_utc,
    to_utc_aware,
)

NY = get_zone("America/New_York")


class ZoneTests(unittest.TestCase):
    def test_unknown_zone_falls_back_rather_than_raising(self):
        # A typo in config must not stop the service scheduling anything.
        self.assertEqual(str(get_zone("Not/AZone")), DEFAULT_TIMEZONE)

    def test_known_zone_resolves(self):
        self.assertEqual(str(get_zone("Europe/London")), "Europe/London")


class ConversionTests(unittest.TestCase):
    def test_standard_time_offset(self):
        utc, anomaly = parse_local("2026-01-15", "09:00", NY)
        self.assertIsNone(anomaly)
        self.assertEqual(utc, datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc))

    def test_daylight_time_offset(self):
        utc, anomaly = parse_local("2026-07-15", "09:00", NY)
        self.assertIsNone(anomaly)
        self.assertEqual(utc, datetime(2026, 7, 15, 13, 0, tzinfo=timezone.utc))

    def test_same_bell_time_is_a_different_instant_across_the_year(self):
        winter, _ = parse_local("2026-01-15", "09:00", NY)
        summer, _ = parse_local("2026-07-15", "09:00", NY)
        self.assertEqual(winter.hour - summer.hour, 1)

    def test_round_trip_through_storage(self):
        utc, _ = parse_local("2026-03-20", "13:45", NY)
        self.assertEqual(parse_stored_utc(store_utc(utc)), utc)

    def test_naive_values_are_read_as_utc(self):
        naive = datetime(2026, 1, 15, 14, 0)
        self.assertEqual(to_utc_aware(naive),
                         datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc))

    def test_unparseable_stored_value_is_none(self):
        self.assertIsNone(parse_stored_utc("not a timestamp"))
        self.assertIsNone(parse_stored_utc(None))
        self.assertIsNone(parse_stored_utc(""))


class DstTransitionTests(unittest.TestCase):
    """US DST 2026: forward 08 March, back 01 November."""

    def test_normal_school_hour_is_unaffected_by_the_transition_day(self):
        # 09:00 on the spring-forward day is a perfectly real time; the gap
        # is 02:00-03:00. This is the case that actually happens.
        utc, anomaly = parse_local("2026-03-08", "09:00", NY)
        self.assertIsNone(anomaly)
        self.assertEqual(utc, datetime(2026, 3, 8, 13, 0, tzinfo=timezone.utc))

    def test_nonexistent_local_time_is_flagged(self):
        # 02:30 never happens on the spring-forward day.
        _, anomaly = parse_local("2026-03-08", "02:30", NY)
        self.assertEqual(anomaly, NONEXISTENT)

    def test_ambiguous_local_time_is_flagged(self):
        # 01:30 happens twice on the fall-back day.
        _, anomaly = parse_local("2026-11-01", "01:30", NY)
        self.assertEqual(anomaly, AMBIGUOUS)

    def test_ambiguous_time_resolves_to_the_first_pass(self):
        utc, _ = parse_local("2026-11-01", "01:30", NY)
        # First pass is still EDT (UTC-4) -> 05:30Z, not 06:30Z.
        self.assertEqual(utc, datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc))

    def test_the_day_after_a_transition_uses_the_new_offset(self):
        before, _ = parse_local("2026-03-07", "09:00", NY)
        after, _ = parse_local("2026-03-09", "09:00", NY)
        self.assertEqual(before, datetime(2026, 3, 7, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(after, datetime(2026, 3, 9, 13, 0, tzinfo=timezone.utc))

    def test_local_to_utc_accepts_a_naive_datetime(self):
        utc, anomaly = local_to_utc(datetime(2026, 1, 15, 9, 0), NY)
        self.assertIsNone(anomaly)
        self.assertEqual(utc.hour, 14)


class HhmmTests(unittest.TestCase):
    def test_ordinary_times(self):
        self.assertEqual(hhmm_to_minutes("00:00"), 0)
        self.assertEqual(hhmm_to_minutes("07:00"), 420)
        self.assertEqual(hhmm_to_minutes("17:00"), 1020)
        self.assertEqual(hhmm_to_minutes("23:59"), 1439)

    def test_tolerates_whitespace_and_single_digit_hours(self):
        self.assertEqual(hhmm_to_minutes(" 9:05 "), 545)

    def test_rubbish_is_none_not_an_exception(self):
        # These strings come from a config file and from a DB column that
        # predates any validation, so they must never raise.
        for value in ("", "nope", "9", "9:00:00", "25:00", "09:60", None, 900):
            self.assertIsNone(hhmm_to_minutes(value), value)


class LocalMinutesTests(unittest.TestCase):
    """Grid position for a stored occurrence — the calendar's only piece of
    time arithmetic, kept server-side so DST stays next to the code that
    resolved it."""

    def test_uses_the_stored_instant(self):
        utc, _ = parse_local("2026-09-16", "09:55", NY)
        self.assertEqual(local_minutes(store_utc(utc), NY), 9 * 60 + 55)

    def test_bell_time_holds_across_the_spring_transition(self):
        # 09:00 local is a different UTC instant either side of the change;
        # both must land on the same place in the grid.
        before, _ = parse_local("2026-03-07", "09:00", NY)
        after, _ = parse_local("2026-03-09", "09:00", NY)
        self.assertNotEqual(before, after)
        self.assertEqual(local_minutes(store_utc(before), NY), 540)
        self.assertEqual(local_minutes(store_utc(after), NY), 540)

    def test_bell_time_holds_across_the_autumn_transition(self):
        before, _ = parse_local("2026-10-30", "09:00", NY)
        after, _ = parse_local("2026-11-02", "09:00", NY)
        self.assertEqual(local_minutes(store_utc(before), NY), 540)
        self.assertEqual(local_minutes(store_utc(after), NY), 540)

    def test_none_when_the_instant_is_unusable(self):
        # An occurrence that cannot be placed is reported as such, never
        # drawn at midnight.
        self.assertIsNone(local_minutes(None, NY))
        self.assertIsNone(local_minutes("not-a-timestamp", NY))

    def test_the_zone_is_the_configured_one_not_the_hosts(self):
        utc, _ = parse_local("2026-09-16", "09:55", NY)
        london = local_minutes(store_utc(utc), get_zone("Europe/London"))
        self.assertEqual(london, 14 * 60 + 55)


if __name__ == "__main__":
    unittest.main()
