"""The tutoring schedule CSV parser (#375).

The fixture is the owner's sample with the people and meeting IDs replaced
(tests/fixtures/tutoring_schedule_sample.csv): same header, same blocks,
same times, a BOM and CRLF line ends, the trailing empty cells.
"""

import unittest
from pathlib import Path

from sentinel.tutoring.schedule_csv import (RULE_24H, RULE_AM, RULE_EXPLICIT,
                                            RULE_PM, MeetingLinkError,
                                            TimeRangeError, parse_meeting_id,
                                            parse_schedule, parse_time_ranges,
                                            week_start_of)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tutoring_schedule_sample.csv"


def sample_text():
    """The fixture as text, line ends normalised to LF whatever git did to
    them on checkout; the tests that care add the CRLF and BOM back."""
    raw = FIXTURE.read_text(encoding="utf-8")
    return raw.lstrip("﻿").replace("\r\n", "\n")


def block(course, cells, tutor="Tutor X", email="x@example.org",
          link="https://zoom.us/j/1000000009", total="", district="Brookside"):
    """One 5-row course block; `cells` is the five weekday cells."""
    return [f"Course Title:,{course},," + ",".join(cells) + f",{total}",
            f"Virtual Tutor:,{tutor},,,,,,,",
            f"Virtual Tutor Email:,{email},,,,,,,",
            f"Zoom Link:,{link},,,,,,,",
            f"District:,{district},,,,,,,"]


HEADER = "10/5/2026,TO,pending,Monday,Tuesday,Wednesday,Thursday,Friday,Total"


def as_csv(*rows):
    return "\n".join(rows) + "\n"


class SampleShapeTests(unittest.TestCase):
    def setUp(self):
        self.result = parse_schedule(sample_text())

    def test_the_sample_parses_cleanly(self):
        self.assertTrue(self.result.valid, self.result.errors)
        self.assertEqual(self.result.errors, [])
        self.assertEqual(self.result.warnings, [])
        self.assertEqual(self.result.weeks, ["2026-10-05"])

    def test_every_session_and_its_resolved_time(self):
        got = [(s.date, s.start_time, s.end_time, s.course)
               for s in self.result.sessions]
        self.assertEqual(got, [
            ("2026-10-05", "14:05", "15:00", "English"),
            ("2026-10-05", "16:00", "17:05", "Social Studies"),
            ("2026-10-05", "18:00", "19:15", "Math"),       # 6:00 is PM
            ("2026-10-06", "08:45", "10:00", "Science"),
            ("2026-10-06", "14:05", "15:05", "English"),
            ("2026-10-06", "15:05", "15:30", "Social Studies"),
            ("2026-10-06", "16:00", "16:40", "Social Studies"),
            ("2026-10-07", "08:45", "10:00", "Math"),
            ("2026-10-07", "10:15", "11:30", "Science"),
            ("2026-10-07", "14:05", "15:00", "English"),
            ("2026-10-07", "16:00", "17:05", "Social Studies"),
            ("2026-10-08", "08:45", "10:00", "Math"),
            ("2026-10-08", "10:15", "11:30", "Science"),
            ("2026-10-08", "14:05", "15:00", "English"),
            ("2026-10-08", "15:00", "15:30", "Social Studies"),
        ])

    def test_the_ignored_columns_are_ignored(self):
        # "TO" and "pending" sit where a positional reader would look for
        # Monday; nothing about them reaches a session.
        self.assertTrue(all(s.day in ("Monday", "Tuesday", "Wednesday",
                                      "Thursday") for s in self.result.sessions))

    def test_tutor_metadata_and_meeting_id(self):
        math = next(s for s in self.result.sessions if s.course == "Math")
        self.assertEqual(math.tutor_name, "Tutor One")
        self.assertEqual(math.tutor_email, "tutor.one@example.org")
        self.assertEqual(math.meeting_id, "1000000001")
        self.assertEqual(math.week_start, "2026-10-05")
        self.assertEqual(math.row, 2)

    def test_two_courses_share_one_link(self):
        ids = {s.course: s.meeting_id for s in self.result.sessions}
        self.assertEqual(ids["Math"], ids["Science"])
        self.assertEqual(ids["English"], ids["Social Studies"])

    def test_every_total_matches(self):
        self.assertEqual([(c["course"], c["scheduled_hours"], c["total_hours"])
                          for c in self.result.courses],
                         [("Math", 3.75, 3.75), ("Science", 3.75, 3.75),
                          ("Social Studies", 3.75, 3.75),
                          ("English", 3.75, 3.75)])

    def test_bom_and_crlf_are_tolerated(self):
        text = "﻿" + sample_text().replace("\n", "\r\n")
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(len(result.sessions), 15)
        # The raw fixture file, exactly as it sits on disk, too.
        self.assertTrue(parse_schedule(FIXTURE.read_text(encoding="utf-8")).valid)

    def test_trailing_blank_rows_and_columns(self):
        text = sample_text().replace(",3.75\n", ",3.75,,,\n") + ",,,,,,,,\n\n,,\n"
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(len(result.sessions), 15)

    def test_the_session_key_is_the_reimport_identity(self):
        s = self.result.sessions[0]
        self.assertEqual(s.key(), (s.date, s.start_time, s.end_time, s.course,
                                   s.meeting_id))


class LayoutTests(unittest.TestCase):
    def test_day_columns_are_found_by_name_not_position(self):
        text = as_csv(
            "10/5/2026,TO,Friday,Monday,Total,notes",
            "Course Title:,Art,9:00-10:00,1:00-2:00,2",
            "Virtual Tutor:,T,,,",
            "Virtual Tutor Email:,t@example.org,,,",
            "Zoom Link:,1000000003,,,")
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual([(s.day, s.start_time) for s in result.sessions],
                         [("Monday", "13:00"), ("Friday", "09:00")])

    def test_a_day_in_the_course_column_is_an_error(self):
        # Column B is where every Course Title row keeps its course name, so
        # a day header there could only ever read course names as times.
        text = as_csv("10/5/2026,Monday,Tuesday,Total",
                      *block("Art", ["9:00-10:00"]))
        result = parse_schedule(text)
        self.assertFalse(result.valid)
        self.assertEqual(result.errors[0]["row"], 1)
        self.assertIn("column B", result.errors[0]["message"])

    def test_weekend_columns_are_tolerated(self):
        text = as_csv(
            "10/5/2026,TO,Monday,Saturday,Sunday,Total",
            "Course Title:,Art,,10:00-11:00,1:00-2:00,2",
            "Virtual Tutor:,T", "Virtual Tutor Email:,t@example.org",
            "Zoom Link:,1000000003")
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual([(s.date, s.day) for s in result.sessions],
                         [("2026-10-10", "Saturday"), ("2026-10-11", "Sunday")])

    def test_several_weeks_in_one_file(self):
        second = sample_text().replace("10/5/2026", "10/12/2026")
        result = parse_schedule(sample_text() + "\n" + second)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.weeks, ["2026-10-05", "2026-10-12"])
        self.assertEqual(len(result.sessions), 30)
        self.assertEqual(
            {s.week_start for s in result.sessions if s.date >= "2026-10-12"},
            {"2026-10-12"})

    def test_a_week_date_that_is_not_a_monday_is_an_error(self):
        text = sample_text().replace("10/5/2026", "10/4/2026")
        result = parse_schedule(text)
        self.assertFalse(result.valid)
        self.assertEqual(result.errors[0]["row"], 1)
        self.assertIn("Sunday, not a Monday", result.errors[0]["message"])

    def test_no_header_is_an_error(self):
        result = parse_schedule(as_csv(*block("Art", ["9:00-10:00", "", "", "", ""])))
        self.assertFalse(result.valid)
        self.assertTrue(any("before any week header" in e["message"]
                            for e in result.errors))

    def test_an_empty_file_is_an_error_not_a_crash(self):
        for text in ("", "﻿", "\n\n", None):
            result = parse_schedule(text)
            self.assertFalse(result.valid)
            self.assertTrue(result.errors)

    def test_rows_above_the_first_header_warn(self):
        text = "Tutoring schedule, fall\n" + sample_text()
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.warnings[0]["row"], 1)

    def test_an_unrecognised_label_warns_and_is_ignored(self):
        text = sample_text().replace("Virtual Tutor:,Tutor Two",
                                     "Room:,Library\nVirtual Tutor:,Tutor Two", 1)
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertIn("unrecognised row label 'Room:'",
                      result.warnings[0]["message"])

    def test_a_duplicated_block_imports_once(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""])
        result = parse_schedule(as_csv(HEADER, *rows, *rows))
        self.assertTrue(result.valid)
        self.assertEqual(len(result.sessions), 1)
        self.assertIn("imported once", result.warnings[0]["message"])

    def test_each_course_carries_its_district(self):
        result = parse_schedule(sample_text())
        got = {s.course: s.district for s in result.sessions}
        self.assertEqual(got, {"Math": "Westlake", "Science": "Creekside Valley",
                               "Social Studies": "Westlake", "English": "Brookside"})
        self.assertEqual({c["course"]: c["district"] for c in result.courses},
                         got)

    def test_the_district_row_may_sit_anywhere_in_the_block(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""], district="Maplecrest")
        rows.insert(1, rows.pop())               # straight after Course Title
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.sessions[0].district, "Maplecrest")

    def test_school_district_is_read_as_district(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""])[:4] + [
            "School District:,  Creekside Valley "]
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.sessions[0].district, "Creekside Valley")

    def test_a_block_without_a_district_imports_with_a_warning(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""])[:4]
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.sessions[0].district, "")
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("'Art' has no District", result.warnings[0]["message"])

    def test_a_district_twice_is_an_error(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""]) + ["District:,Maplecrest"]
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertFalse(result.valid)
        self.assertIn("appears twice", result.errors[0]["message"])

    def test_a_duplicate_in_another_district_says_which_was_kept(self):
        rows = (block("Art", ["9:00-10:00", "", "", "", ""], district="Brookside")
                + block("Art", ["9:00-10:00", "", "", "", ""], district="Maplecrest"))
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid, result.errors)
        self.assertEqual([s.district for s in result.sessions], ["Brookside"])
        self.assertIn("imported once as Brookside, not Maplecrest",
                      result.warnings[0]["message"])

    def test_labels_are_case_and_colon_insensitive(self):
        text = as_csv(HEADER, "COURSE TITLE,Art,,9:00-10:00,,,,,1",
                      "virtual tutor,T", "Virtual Tutor Email :,t@example.org",
                      "zoom link:,1000000003", "DISTRICT:,Brookside")
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.sessions[0].tutor_name, "T")


class BadRowTests(unittest.TestCase):
    def test_errors_name_the_row(self):
        rows = block("Art", ["9:00-", "", "", "", ""])
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertFalse(result.valid)
        self.assertEqual(result.errors[0]["row"], 2)
        self.assertTrue(result.errors[0]["message"].startswith("Row 2, ")
                        or result.errors[0]["message"].startswith("Row 2:"))
        self.assertIn("Monday", result.errors[0]["message"])

    def test_a_missing_zoom_link_is_an_error(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""])[:3]
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertFalse(result.valid)
        self.assertIn("no Zoom Link", result.errors[0]["message"])

    def test_a_bad_zoom_link_is_an_error_on_its_row(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""],
                     link="https://example.com/j/1000000003")
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertFalse(result.valid)
        self.assertEqual(result.errors[0]["row"], 5)

    def test_a_detail_row_outside_a_block_is_an_error(self):
        result = parse_schedule(as_csv(HEADER, "Virtual Tutor:,Nobody"))
        self.assertFalse(result.valid)
        self.assertIn("not inside a course block", result.errors[0]["message"])

    def test_a_detail_row_twice_is_an_error(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""])
        rows.insert(2, "Virtual Tutor:,Again")
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertFalse(result.valid)
        self.assertIn("appears twice", result.errors[0]["message"])

    def test_a_course_with_no_name_is_an_error(self):
        rows = block("", ["9:00-10:00", "", "", "", ""])
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertFalse(result.valid)

    def test_missing_tutor_details_only_warn(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""], tutor="", email="")
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(len(result.warnings), 2)

    def test_a_course_with_no_times_warns(self):
        rows = block("Art", ["", "", "", "", ""]) + block(
            "Music", ["9:00-10:00", "", "", "", ""])
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid, result.errors)
        self.assertIn("no session times", result.warnings[0]["message"])


class TotalCheckTests(unittest.TestCase):
    def test_a_total_mismatch_is_a_warning_not_an_error(self):
        text = sample_text().replace(",,3.75\nVirtual Tutor:,Tutor One",
                                     ",,4\nVirtual Tutor:,Tutor One", 1)
        result = parse_schedule(text)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(len(result.warnings), 1)
        self.assertEqual(result.warnings[0]["row"], 2)
        self.assertIn("3.75 h but Total says 4 h", result.warnings[0]["message"])

    def test_an_unreadable_total_warns(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""], total="lots")
        result = parse_schedule(as_csv(HEADER, *rows))
        self.assertTrue(result.valid)
        self.assertIn("not a number", result.warnings[0]["message"])

    def test_a_blank_total_is_not_checked(self):
        rows = block("Art", ["9:00-10:00", "", "", "", ""], total="")
        self.assertEqual(parse_schedule(as_csv(HEADER, *rows)).warnings, [])


class TimeRuleTests(unittest.TestCase):
    def one(self, cell):
        (start, end, rule, _text), = parse_time_ranges(cell)
        return f"{start // 60:02d}:{start % 60:02d}", \
            f"{end // 60:02d}:{end % 60:02d}", rule

    def test_seven_to_eleven_is_am(self):
        self.assertEqual(self.one("7:00-8:00"), ("07:00", "08:00", RULE_AM))
        self.assertEqual(self.one("8:45-10:00"), ("08:45", "10:00", RULE_AM))
        self.assertEqual(self.one("11:15-11:45"), ("11:15", "11:45", RULE_AM))

    def test_twelve_and_one_to_six_are_pm(self):
        self.assertEqual(self.one("12:00-12:45"), ("12:00", "12:45", RULE_PM))
        self.assertEqual(self.one("1:00-2:00"), ("13:00", "14:00", RULE_PM))
        self.assertEqual(self.one("6:00-7:15"), ("18:00", "19:15", RULE_PM))

    def test_the_end_takes_the_meridiem_that_puts_it_after_the_start(self):
        self.assertEqual(self.one("11:30-12:15"), ("11:30", "12:15", RULE_AM))
        self.assertEqual(self.one("11:00-1:00"), ("11:00", "13:00", RULE_AM))
        self.assertEqual(self.one("12-1"), ("12:00", "13:00", RULE_PM))

    def test_an_explicit_meridiem_overrides_the_rule(self):
        self.assertEqual(self.one("6:00am-7:15am"), ("06:00", "07:15",
                                                     RULE_EXPLICIT))
        self.assertEqual(self.one("8:00pm-9:00pm"), ("20:00", "21:00",
                                                     RULE_EXPLICIT))
        self.assertEqual(self.one("8:45 AM - 10:00 AM"), ("08:45", "10:00",
                                                          RULE_EXPLICIT))
        self.assertEqual(self.one("7p-8p"), ("19:00", "20:00", RULE_EXPLICIT))

    def test_a_marked_end_lends_its_meridiem_to_the_start(self):
        self.assertEqual(self.one("6:30-7:30am"), ("06:30", "07:30",
                                                   RULE_EXPLICIT))
        self.assertEqual(self.one("11-1pm"), ("11:00", "13:00", RULE_EXPLICIT))

    def test_twenty_four_hour_times(self):
        self.assertEqual(self.one("13:00-14:30"), ("13:00", "14:30", RULE_24H))

    def test_several_ranges_in_one_cell(self):
        got = parse_time_ranges("3:05-3:30 4:00-4:40")
        self.assertEqual([(s, e) for s, e, _r, _t in got],
                         [(15 * 60 + 5, 15 * 60 + 30), (16 * 60, 16 * 60 + 40)])
        self.assertEqual([t for *_x, t in got], ["3:05-3:30", "4:00-4:40"])
        self.assertEqual(len(parse_time_ranges("2:05-3:05, 4-5")), 2)
        self.assertEqual(len(parse_time_ranges("3:05-3:30 and 4:00-4:40")), 2)
        self.assertEqual(len(parse_time_ranges("3:05–3:30")), 1)

    def test_empty_cells_are_no_sessions(self):
        self.assertEqual(parse_time_ranges(""), [])
        self.assertEqual(parse_time_ranges("  "), [])
        self.assertEqual(parse_time_ranges(None), [])

    def test_unreadable_cells_are_errors(self):
        for cell in ("9:00", "9:00-", "noon-1", "9:00-10:00 lunch",
                     "9:75-10:00", "0:30-1:00", "25:00-26:00",
                     "13:00pm-14:00", "9:00-8:00am", "10:00-9:00am"):
            with self.subTest(cell=cell), self.assertRaises(TimeRangeError):
                parse_time_ranges(cell)


class MeetingLinkTests(unittest.TestCase):
    def test_link_variants(self):
        for text in ("https://zoom.us/j/2125550123",
                     "http://zoom.us/j/2125550123",
                     "zoom.us/j/2125550123",
                     "https://example.zoom.us/j/2125550123",
                     "https://us02web.zoom.us/j/2125550123?pwd=abcDEF123.1",
                     "https://zoom.us/j/2125550123#success",
                     "https://zoom.us/s/2125550123",
                     "https://zoom.us/wc/join/2125550123",
                     "https://zoom.us/wc/2125550123/join?pwd=x",
                     "zoommtg://zoom.us/join?confno=2125550123&pwd=x",
                     "2125550123", "212 555 0123", "212-555-0123",
                     "  2125550123  "):
            with self.subTest(text=text):
                self.assertEqual(parse_meeting_id(text), "2125550123")

    def test_nine_and_eleven_digit_ids(self):
        self.assertEqual(parse_meeting_id("https://zoom.us/j/912345678"),
                         "912345678")
        self.assertEqual(parse_meeting_id("https://zoom.us/j/81234567890"),
                         "81234567890")

    def test_the_passcode_never_comes_back(self):
        got = parse_meeting_id("https://zoom.us/j/2125550123?pwd=SECRET")
        self.assertNotIn("SECRET", got)
        result = parse_schedule(as_csv(HEADER, *block(
            "Art", ["9:00-10:00", "", "", "", ""],
            link="https://zoom.us/j/2125550123?pwd=SECRET")))
        self.assertNotIn("SECRET", repr(result.sessions))

    def test_refusals(self):
        for text in ("", "   ", None, "12345", "123456789012",
                     "https://example.com/j/2125550123",
                     "https://zoom.us.example.com/j/2125550123",
                     "https://zoom.us/my/someone",
                     "https://zoom.us/j/notanumber",
                     "https://zoom.us/meeting/register"):
            with self.subTest(text=text), self.assertRaises(MeetingLinkError):
                parse_meeting_id(text)


class DateRangeTests(unittest.TestCase):
    """A header whose TO is followed by a date repeats its blocks weekly."""

    def parse(self, header, *extra, today=None, cells=None):
        cells = cells or ["9:00-10:00", "", "1:00-2:00", "", "3:00-3:30"]
        return parse_schedule(as_csv(*extra, header, *block("Art", cells)),
                              today=today)

    def test_a_range_repeats_the_week_and_may_start_and_end_midweek(self):
        result = self.parse(
            "10/7/2026,TO,10/19/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total")
        self.assertTrue(result.valid, result.errors)
        self.assertEqual([s.date for s in result.sessions], [
            "2026-10-07", "2026-10-09",                    # from the Wednesday
            "2026-10-12", "2026-10-14", "2026-10-16",
            "2026-10-19"])                                 # to the Monday
        self.assertEqual(result.weeks,
                         ["2026-10-05", "2026-10-12", "2026-10-19"])
        self.assertEqual({s.week_start for s in result.sessions
                          if s.date == "2026-10-19"}, {"2026-10-19"})

    def test_the_sheets_dash_dates_are_read(self):
        result = self.parse(
            "09-28-2026,TO,10-09-2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total")
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.weeks, ["2026-09-28", "2026-10-05"])

    def test_to_pending_is_still_one_week(self):
        result = self.parse(HEADER)
        self.assertEqual(result.weeks, ["2026-10-05"])
        self.assertEqual(len(result.sessions), 3)

    def test_a_range_reaches_back_no_further_than_todays_week(self):
        from datetime import date
        result = self.parse(
            "9/10/2026,TO,10/23/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total",
            today=date(2026, 10, 15))
        self.assertEqual(result.weeks, ["2026-10-12", "2026-10-19"])
        self.assertEqual(result.sessions[0].date, "2026-10-12")
        # A single week is what the file says, whatever today is.
        old = self.parse(HEADER, today=date(2026, 10, 15))
        self.assertEqual(old.weeks, ["2026-10-05"])

    def test_a_range_wholly_in_the_past_warns_and_imports_nothing(self):
        from datetime import date
        result = parse_schedule(as_csv(
            "9/10/2026,TO,9/30/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total",
            *block("Art", ["9:00-10:00", "", "", "", ""]),
            "10/12/2026,TO,10/16/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total",
            *block("Music", ["9:00-10:00", "", "", "", ""])),
            today=date(2026, 10, 15))
        self.assertTrue(result.valid, result.errors)
        self.assertEqual([s.course for s in result.sessions], ["Music"])
        self.assertIn("'Art' ends 09/30/2026, before this week",
                      result.warnings[0]["message"])

    def test_a_range_that_ends_before_it_starts_is_an_error(self):
        result = self.parse(
            "10/9/2026,TO,10/1/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total")
        self.assertFalse(result.valid)
        self.assertIn("ends before it starts", result.errors[0]["message"])

    def test_days_off_drop_sessions_but_keep_the_week_in_the_file(self):
        result = self.parse(
            "10/5/2026,TO,10/30/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total",
            "Days Off:,10/7/2026,10/12/2026-10/16/2026,10/23/2026 to 10/23/2026")
        self.assertTrue(result.valid, result.errors)
        self.assertEqual([s.date for s in result.sessions], [
            "2026-10-05", "2026-10-09", "2026-10-19", "2026-10-21",
            "2026-10-26", "2026-10-28", "2026-10-30"])
        self.assertIn("2026-10-12", result.weeks)   # emptied, not skipped

    def test_days_off_apply_to_a_single_week_too_and_may_follow_it(self):
        result = parse_schedule(as_csv(
            HEADER, *block("Art", ["9:00-10:00", "9:00-10:00", "", "", ""]),
            "Days Off:,2026-10-06"))
        self.assertEqual([s.date for s in result.sessions], ["2026-10-05"])
        self.assertEqual(result.warnings, [])

    def test_an_unreadable_day_off_is_an_error(self):
        result = self.parse(HEADER, "Days Off:,Thanksgiving,10/9/2026-10/1/2026")
        self.assertFalse(result.valid)
        self.assertEqual([e["row"] for e in result.errors], [1, 1])

    def test_each_course_carries_its_range_and_resolved_week(self):
        result = self.parse(
            "10/7/2026,TO,10/19/2026,Monday,Tuesday,Wednesday,Thursday,Friday,Total")
        course = result.courses[0]
        self.assertEqual((course["from"], course["to"], course["sessions"],
                          course["first_date"], course["last_date"],
                          course["week_start"]),
                         ("2026-10-07", "2026-10-19", 6, "2026-10-07",
                          "2026-10-19", "2026-10-05"))
        self.assertEqual(course["pattern"][1], {
            "day": "Wednesday", "start_time": "13:00", "end_time": "14:00",
            "source": "1:00-2:00", "rule": "pm_rule"})
        self.assertNotIn("from", parse_schedule(sample_text()).courses[0])


class WeekStartTests(unittest.TestCase):
    def test_any_date_maps_to_its_monday(self):
        self.assertEqual(week_start_of("2026-10-05"), "2026-10-05")
        self.assertEqual(week_start_of("2026-10-08"), "2026-10-05")
        self.assertEqual(week_start_of("2026-10-11"), "2026-10-05")


if __name__ == "__main__":
    unittest.main()
