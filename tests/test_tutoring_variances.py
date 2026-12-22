"""The schedule-vs-Zoom variance evaluator (#454), at its boundaries.

Pure: a stored row, the settings and a clock in, flags out. The session here
is 22:00-22:30 UTC (30 minutes) unless a test says otherwise; `now` defaults
to well after it.
"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from sentinel.config import TutoringConfig
from sentinel.tutoring.states import (STATES, VARIANCE_ANY, VARIANCES)
from sentinel.tutoring.variances import LABELS, evaluate, measures

START = datetime(2026, 10, 5, 22, 0, tzinfo=timezone.utc)
END = START + timedelta(minutes=30)
AFTER = END + timedelta(hours=1)


def at(minutes=0, seconds=0, base=START):
    return base + timedelta(minutes=minutes, seconds=seconds)


def iso(when):
    return when.isoformat() if when is not None else None


def row(state="completed", start=START, end=END, actual_start=START,
        actual_end=None, delay=None, together=None, final=True):
    """A stored session row with only the fields the evaluator reads."""
    if delay is None and actual_start is not None:
        delay = int((actual_start - start).total_seconds())
    return {"state": state, "starts_at_utc": iso(start),
            "ends_at_utc": iso(end), "actual_start_utc": iso(actual_start),
            "actual_end_utc": iso(actual_end), "start_delay_sec": delay,
            "together_sec": together,
            "finalized_at": iso(AFTER) if final else None}


def codes(flags):
    return [f["code"] for f in flags]


class EvaluatorTestCase(unittest.TestCase):
    def setUp(self):
        self.settings = TutoringConfig()      # late 5, early 5, together 75%

    def flags(self, r, now=AFTER, **settings):
        return evaluate(r, replace(self.settings, **settings), now)


class ShapeTests(EvaluatorTestCase):
    def test_codes_and_labels(self):
        self.assertEqual(VARIANCES, ("no_meeting", "late_start", "early_end",
                                     "short_together"))
        self.assertEqual(VARIANCE_ANY, "any")
        self.assertNotIn(VARIANCE_ANY, STATES)
        self.assertEqual(LABELS, {"no_meeting": "No meeting",
                                  "late_start": "Late start",
                                  "early_end": "Ended early",
                                  "short_together": "Limited time together"})

    def test_a_flag_is_code_label_minutes_text_and_pct_only_when_short(self):
        flags = self.flags(row(actual_start=at(7), actual_end=at(-9, base=END),
                               together=720))
        self.assertEqual(flags, [
            {"code": "late_start", "label": "Late start", "minutes": 7,
             "text": "Started 7 min late"},
            {"code": "early_end", "label": "Ended early", "minutes": 9,
             "text": "Ended 9 min early"},
            {"code": "short_together", "label": "Limited time together",
             "minutes": 12, "pct": 40,
             "text": "2+ people together 12 of 30 min (40%)"}])

    def test_a_clean_session_has_no_flags(self):
        self.assertEqual(self.flags(row(actual_end=END, together=1800)), [])


class NoEvidenceTests(EvaluatorTestCase):
    def test_scheduled_waiting_and_unknown_carry_nothing(self):
        # Every figure here would flag on a session with evidence.
        for state in ("scheduled", "waiting", "unknown"):
            with self.subTest(state=state):
                self.assertEqual(self.flags(row(
                    state=state, actual_start=at(20),
                    actual_end=at(1), together=0)), [])

    def test_a_window_that_cannot_be_read_carries_nothing(self):
        broken = row(actual_start=at(20), together=0)
        broken["ends_at_utc"] = "soon"
        self.assertEqual(self.flags(broken), [])
        backwards = row(start=END, end=START, actual_start=at(20))
        self.assertEqual(self.flags(backwards), [])
        self.assertIsNone(measures(broken)["scheduled_min"])
        self.assertIsNone(measures(broken)["together_pct"])


class NoMeetingTests(EvaluatorTestCase):
    def test_not_started_is_no_meeting_and_nothing_else(self):
        r = row(state="not_started", actual_start=None, delay=20 * 60,
                actual_end=at(1), together=0)
        self.assertEqual(self.flags(r), [
            {"code": "no_meeting", "label": "No meeting", "minutes": None,
             "text": "No Zoom meeting during the session"}])

    def test_while_the_session_runs_it_is_no_meeting_yet(self):
        r = row(state="not_started", actual_start=None, final=False)
        self.assertEqual(self.flags(r, now=at(10))[0]["text"],
                         "No meeting yet")
        # Past the end, before the report: the window is over.
        self.assertEqual(self.flags(r, now=END)[0]["text"],
                         "No Zoom meeting during the session")
        # Final is over whatever the clock says.
        r["finalized_at"] = iso(AFTER)
        self.assertEqual(self.flags(r, now=at(10))[0]["text"],
                         "No Zoom meeting during the session")


class LateStartTests(EvaluatorTestCase):
    def test_exactly_at_the_grace_is_on_time(self):
        self.assertEqual(self.flags(row(delay=5 * 60)), [])
        self.assertEqual(codes(self.flags(row(delay=5 * 60 + 1))),
                         ["late_start"])

    def test_minutes_round_towards_zero(self):
        flag = self.flags(row(delay=7 * 60 + 50))[0]
        self.assertEqual((flag["minutes"], flag["text"]),
                         (7, "Started 7 min late"))
        flag = self.flags(row(delay=5 * 60 + 1))[0]
        self.assertEqual(flag["minutes"], 5)

    def test_early_or_unknown_starts_are_not_late(self):
        self.assertEqual(self.flags(row(delay=-120)), [])
        self.assertEqual(self.flags(row(actual_start=None, delay=None)), [])

    def test_a_live_late_start_is_flagged_while_it_runs(self):
        r = row(state="live", actual_start=at(8), final=False)
        self.assertEqual(codes(self.flags(r, now=at(10))), ["late_start"])

    def test_the_grace_is_the_setting(self):
        self.assertEqual(codes(self.flags(row(delay=61),
                                          late_start_grace_min=1)),
                         ["late_start"])
        self.assertEqual(self.flags(row(delay=61), late_start_grace_min=2),
                         [])
        flag = self.flags(row(delay=1), late_start_grace_min=0)[0]
        self.assertEqual(flag["text"], "Started 0 min late")


class EarlyEndTests(EvaluatorTestCase):
    def test_exactly_at_the_grace_is_not_early(self):
        self.assertEqual(self.flags(row(actual_end=at(-5, base=END))), [])
        flag = self.flags(row(actual_end=at(-5, -1, base=END)))[0]
        self.assertEqual((flag["code"], flag["minutes"], flag["text"]),
                         ("early_end", 5, "Ended 5 min early"))

    def test_a_live_session_has_no_end_to_judge(self):
        r = row(state="live", actual_end=at(5), final=False)
        self.assertEqual(self.flags(r, now=at(10)), [])
        self.assertIsNone(measures(r)["end_early_min"])

    def test_an_unknown_end_is_not_early(self):
        # A meeting still running at the scheduled end has no end until the
        # report: that is "ran to the end".
        r = row(actual_end=None, final=False)
        self.assertEqual(self.flags(r, now=at(5, base=END)), [])
        self.assertIsNone(measures(r)["end_early_min"])

    def test_running_past_the_end_is_not_early(self):
        r = row(actual_end=at(3, base=END))
        self.assertEqual(self.flags(r), [])
        self.assertEqual(measures(r)["end_early_min"], -3)

    def test_an_early_end_seen_live_is_flagged_before_the_report(self):
        # Ended at 22:10 (seen by the poll), session still in its window.
        r = row(actual_end=at(10), final=False)
        self.assertEqual(codes(self.flags(r, now=at(12))), ["early_end"])

    def test_the_grace_is_the_setting(self):
        r = row(actual_end=at(-2, base=END))
        self.assertEqual(self.flags(r), [])
        self.assertEqual(codes(self.flags(r, early_end_grace_min=1)),
                         ["early_end"])
        self.assertEqual(codes(self.flags(row(actual_end=at(-1, base=END)),
                                          early_end_grace_min=0)),
                         ["early_end"])


class ShortTogetherTests(EvaluatorTestCase):
    # 75% of 30 minutes is 1350 seconds.

    def test_exactly_at_the_percentage_is_not_short(self):
        self.assertEqual(self.flags(row(together=1350)), [])
        flag = self.flags(row(together=1349))[0]
        self.assertEqual(flag["code"], "short_together")
        self.assertEqual(flag["minutes"], 22)
        # Rounded towards zero, so a session a second under the line never
        # reads as the line itself.
        self.assertEqual(flag["pct"], 74)
        self.assertIn("(74%)", flag["text"])

    def test_never_two_people_at_once(self):
        flag = self.flags(row(together=0))[0]
        self.assertEqual(flag, {"code": "short_together",
                                "label": "Limited time together",
                                "minutes": 0, "pct": 0,
                                "text": "Never two people in the meeting "
                                        "at once"})

    def test_under_a_minute_is_not_never(self):
        flag = self.flags(row(together=30))[0]
        self.assertEqual(flag["text"], "2+ people together 0 of 30 min (1%)")

    def test_not_judged_until_the_session_is_over(self):
        r = row(state="live", together=0, final=False)
        self.assertEqual(self.flags(r, now=at(29, 59)), [])
        # At the end, before the report: judged on the live figure.
        r["state"] = "completed"
        self.assertEqual(codes(self.flags(r, now=END)), ["short_together"])
        # Final, judged whatever the clock says.
        r["finalized_at"] = iso(AFTER)
        self.assertEqual(codes(self.flags(r, now=at(10))), ["short_together"])

    def test_needs_a_meeting_and_a_figure(self):
        self.assertEqual(self.flags(row(actual_start=None, delay=None,
                                        together=0)), [])
        self.assertEqual(self.flags(row(together=None)), [])

    def test_zero_turns_it_off_and_one_hundred_wants_the_whole_session(self):
        self.assertEqual(self.flags(row(together=0), min_together_pct=0), [])
        self.assertEqual(codes(self.flags(row(together=1799),
                                          min_together_pct=100)),
                         ["short_together"])
        self.assertEqual(self.flags(row(together=1800),
                                    min_together_pct=100), [])


class CombinationTests(EvaluatorTestCase):
    def test_several_flags_in_table_order(self):
        flags = self.flags(row(actual_start=at(10), actual_end=at(20),
                               together=300))
        self.assertEqual(codes(flags),
                         ["late_start", "early_end", "short_together"])

    def test_a_shared_link_meeting_already_running_at_the_bell(self):
        # English 14:05-15:05 and Social Studies 15:05-15:30 on one personal
        # meeting ID, one instance 14:03-15:31. For Social Studies the
        # meeting started an hour early and ended after its end: on time,
        # not early.
        start = datetime(2026, 10, 6, 19, 5, tzinfo=timezone.utc)
        end = start + timedelta(minutes=25)
        began = datetime(2026, 10, 6, 18, 3, tzinfo=timezone.utc)
        ended = datetime(2026, 10, 6, 19, 31, tzinfo=timezone.utc)
        r = row(start=start, end=end, actual_start=began, actual_end=ended,
                together=23 * 60)
        self.assertEqual(self.flags(r), [])
        m = measures(r)
        self.assertEqual((m["scheduled_min"], m["end_early_min"],
                          m["together_min"], m["together_pct"]),
                         (25, -1, 23, 92))
        # The same meeting ended at 15:20 instead: early, not late.
        r = row(start=start, end=end, actual_start=began,
                actual_end=end - timedelta(minutes=10), together=13 * 60)
        self.assertEqual(codes(self.flags(r)), ["early_end", "short_together"])


class MeasuresTests(unittest.TestCase):
    def test_the_figures(self):
        m = measures(row(actual_end=at(-9, base=END), together=720))
        self.assertEqual(m, {"scheduled_min": 30, "end_early_min": 9,
                             "together_sec": 720, "together_min": 12,
                             "together_pct": 40})

    def test_nothing_measured_is_null(self):
        m = measures(row(state="scheduled", actual_start=None))
        self.assertEqual(m, {"scheduled_min": 30, "end_early_min": None,
                             "together_sec": None, "together_min": None,
                             "together_pct": None})

    def test_end_early_rounds_towards_zero_both_ways(self):
        self.assertEqual(measures(row(actual_end=at(-1, -30, base=END)))
                         ["end_early_min"], 1)
        self.assertEqual(measures(row(actual_end=at(1, 30, base=END)))
                         ["end_early_min"], -1)

    def test_the_percentage_rounds_towards_zero_and_is_clamped(self):
        self.assertEqual(measures(row(together=1799))["together_pct"], 99)
        self.assertEqual(measures(row(together=1800))["together_pct"], 100)
        self.assertEqual(measures(row(together=9999))["together_pct"], 100)
        self.assertEqual(measures(row(together=0))["together_pct"], 0)
        self.assertEqual(measures(row(together=9))["together_pct"], 0)
        self.assertEqual(measures(row(together=27))["together_pct"], 1)


if __name__ == "__main__":
    unittest.main()
