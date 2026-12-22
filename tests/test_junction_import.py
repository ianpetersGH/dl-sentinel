"""DL Junction course-export import (#122).

The export is a course catalog, not a schedule, so the tests lean on the
places where the two shapes disagree: a variable number of trailing receive
sites, 12-hour times, days that are only in the course name, sites with no
codec, and a second import of a term that is already in.
"""

import csv
import io
import json
import unittest
from pathlib import Path

from sentinel import junction_import
from sentinel.constants import IMPORT_VMR_ALIAS_BASE
from sentinel.db import DB

from fixtures import IP_A, IP_B, IP_C, TIMEZONE, make_config, room, switch_device

BASE_COLUMNS = [
    "Course Name", "BOCES", "Active", "Semester", "Start Time", "End Time",
    "Time Status", "Course Type", "Department", "Teacher",
    "Max Student Enrollment", "Credits HS", "Credits College", "Start Date",
    "End Date", "Comments", "Student Grade Level", "Textbook",
    "Textbook Edition", "textbook_publisher", "Prerequisites",
    "Additional Equipment", "Course Year", "Host Site", "Host Site Enrollment",
]


class JunctionTestCase(unittest.TestCase):
    """An in-memory database and a fleet holding the rooms the export
    rows below name."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config([
            room("Brookside DL Room", IP_A, "Brookside"),
            room("Hillcrest DL Room #2", IP_B, "Hillcrest"),
            room("Westlake CART", IP_C, "Westlake"),
            switch_device(school="Central"),
        ], timezone=TIMEZONE)

    def tearDown(self):
        self.db.close()


def course(name="Algebra 2", active="Active", start="8:03 am", end="8:48 am",
           time_status="proposed", course_type="Interactive Video",
           department="Math", teacher="J. Rivera", start_date="2026-09-08",
           end_date="2027-06-04", comments="", year="2026-2027",
           host="Brookside DL ROOM", receive=("WESTLAKE CART",)):
    row = [name, "Local", active, "Full Year", start, end, time_status,
           course_type, department, teacher, "20", "1", "", start_date,
           end_date, comments, "9-12", "", "", "", "", "", year, host, "12"]
    for site in receive:
        row += [site, "8"]
    return row


def export_text(*rows, receive_pairs=1):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(BASE_COLUMNS
                    + ["Receive Site", "Enrollment Number"] * receive_pairs)
    for r in rows:
        writer.writerow(r)
    return buf.getvalue()


class ParsingTestCase(unittest.TestCase):
    def test_times_are_twelve_hour(self):
        self.assertEqual(junction_import.parse_time("12:18 pm"), "12:18")
        self.assertEqual(junction_import.parse_time("8:03 am"), "08:03")
        self.assertEqual(junction_import.parse_time("12:05 am"), "00:05")
        with self.assertRaises(ValueError):
            junction_import.parse_time("half past eight")

    def test_days_come_from_the_course_name_when_it_says_so(self):
        cases = {
            "Criminal Law (OAKMERE CRJS110) M/W CRN#38833": "0,2",
            "Spanish IV T/TH": "1,3",
            "Band MWF": "0,2,4",
            "Physics M-F": "0,1,2,3,4",
            "Seminar M-TH": "0,1,2,3",
            "Algebra 2": "0,1,2,3,4",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(junction_import.parse_days(name)[0], expected)

    def test_a_name_without_days_is_flagged_as_a_default(self):
        self.assertFalse(junction_import.parse_days("Algebra 2")[1])
        self.assertTrue(junction_import.parse_days("Algebra 2 M/W")[1])

    def test_course_codes_are_not_read_as_days(self):
        # Digits and non-day letters keep 'CRJS110' and 'History' out of it.
        self.assertEqual(junction_import.parse_days("History 101")[0],
                         junction_import.DEFAULT_DAYS)

    def test_every_trailing_receive_pair_is_read(self):
        text = export_text(
            course(receive=("WESTLAKE CART", "Hillcrest DL ROOM #2",
                            "University of Brightview")),
            receive_pairs=3)
        _header, rows = junction_import.read_export(text)
        self.assertEqual(rows[0]["receive_sites"],
                         ["WESTLAKE CART", "Hillcrest DL ROOM #2",
                          "University of Brightview"])

    def test_rows_may_carry_fewer_pairs_than_the_header(self):
        text = export_text(course(receive=("WESTLAKE CART",)), receive_pairs=3)
        _header, rows = junction_import.read_export(text)
        self.assertEqual(rows[0]["receive_sites"], ["WESTLAKE CART"])


class DryRunTestCase(JunctionTestCase):
    def dry_run(self, text, **kw):
        return junction_import.dry_run(self.db, self.config, text, **kw)

    def test_a_clean_course_would_be_created_with_an_allocated_vmr(self):
        result = self.dry_run(export_text(course()))
        self.assertTrue(result["valid"], result)
        row = result["rows"][0]
        self.assertEqual(row["status"], "would_create")
        self.assertEqual(row["vmr_alias"], str(IMPORT_VMR_ALIAS_BASE))
        self.assertEqual(row["start_time"], "08:03")
        self.assertEqual(sorted(row["participants"]),
                         ["Brookside DL Room", "Westlake CART"])

    def test_a_wrong_looking_file_is_rejected_whole(self):
        result = junction_import.dry_run(self.db, self.config,
                                         "name,vmr_alias\nX,1\n")
        self.assertFalse(result["valid"])
        self.assertIn("Course Name", result["file_error"])

    def test_inactive_and_non_video_rows_are_skipped_not_failed(self):
        text = export_text(course(),
                           course(name="Retired Latin", active="Inactive"),
                           course(name="Study Hall",
                                  course_type="Traditional"))
        result = self.dry_run(text)
        self.assertTrue(result["valid"], result)
        self.assertEqual([r["status"] for r in result["rows"]],
                         ["would_create", "skipped", "skipped"])

    def test_proposed_times_import_by_default_and_can_be_hidden(self):
        text = export_text(course(name="Algebra 2", time_status="proposed"),
                           course(name="Chemistry", time_status="actual",
                                  start="9:00 am", end="9:45 am",
                                  host="Hillcrest DL ROOM #2", receive=()))
        default = self.dry_run(text)
        self.assertEqual([r["status"] for r in default["rows"]],
                         ["would_create", "would_create"])

        hidden = self.dry_run(text, include_proposed=False)
        self.assertEqual([r["status"] for r in hidden["rows"]],
                         ["skipped", "would_create"])

    def test_an_export_with_nothing_to_import_is_not_valid(self):
        result = self.dry_run(export_text(course(active="Inactive")))
        self.assertFalse(result["valid"])

    def test_a_site_with_no_codec_asks_rather_than_dropping_it(self):
        text = export_text(course(receive=("University of Brightview",)))
        result = self.dry_run(text)
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "needs_site")
        self.assertEqual(result["unresolved_sites"], ["University of Brightview"])

    def test_a_saved_site_destination_resolves_the_row(self):
        junction_import.save_site_destination(
            self.db, "University of Brightview", "12345678901@zoomcrc.com")
        text = export_text(course(receive=("University of Brightview",)))
        result = self.dry_run(text)
        self.assertTrue(result["valid"], result)
        self.assertEqual(result["rows"][0]["external_sites"],
                         [{"site": "University of Brightview",
                           "destination": "12345678901@zoomcrc.com",
                           "kind": "external"}])

    def test_a_bad_window_is_a_row_error(self):
        result = self.dry_run(export_text(
            course(start="9:00 am", end="8:00 am")))
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "invalid")

    def test_two_rows_in_the_same_file_can_conflict(self):
        text = export_text(course(name="Algebra 2"),
                           course(name="Geometry"))
        result = self.dry_run(text)
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][1]["status"], "would_conflict")

    def test_dry_run_writes_nothing(self):
        self.dry_run(export_text(course()))
        self.assertEqual(self.db.schedule.list_series(), [])


class CommitTestCase(JunctionTestCase):
    def commit(self, text, **kw):
        kw.setdefault("trigger_materialize", lambda: None)
        return junction_import.commit_import(self.db, self.config, text, **kw)

    def test_commit_creates_the_series(self):
        result = self.commit(export_text(course()))
        self.assertTrue(result["valid"], result)
        series = self.db.schedule.list_series()
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["name"], "Algebra 2")
        self.assertEqual(series[0]["vmr_alias"], str(IMPORT_VMR_ALIAS_BASE))
        self.assertEqual(json.loads(series[0]["participants"]),
                         ["Brookside DL Room", "Westlake CART"])

    def test_commit_is_all_or_nothing(self):
        text = export_text(course(),
                           course(name="Broken", start="nonsense"))
        result = self.commit(text)
        self.assertFalse(result["valid"])
        self.assertEqual(self.db.schedule.list_series(), [])

    def test_reimport_updates_in_place_on_the_same_vmr(self):
        self.commit(export_text(course()))
        alias = self.db.schedule.list_series()[0]["vmr_alias"]

        again = self.commit(export_text(course(start="9:00 am", end="9:45 am")))
        self.assertTrue(again["valid"], again)
        self.assertEqual(again["created_series_ids"], [])
        self.assertEqual(len(again["updated_series_ids"]), 1)

        series = self.db.schedule.list_series()
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["start_time"], "09:00")
        self.assertEqual(series[0]["vmr_alias"], alias)

    def test_a_second_course_gets_the_next_free_alias(self):
        self.commit(export_text(
            course(name="Algebra 2"),
            course(name="Chemistry", start="9:00 am", end="9:45 am")))
        aliases = sorted(s["vmr_alias"] for s in self.db.schedule.list_series())
        self.assertEqual(aliases, [str(IMPORT_VMR_ALIAS_BASE),
                                   str(IMPORT_VMR_ALIAS_BASE + 1)])

    def test_an_external_site_is_recorded_on_the_series(self):
        junction_import.save_site_destination(
            self.db, "University of Brightview", "12345678901@zoomcrc.com")
        self.commit(export_text(course(receive=("University of Brightview",))))
        stored = json.loads(self.db.schedule.list_series()[0]["external_sites"])
        self.assertEqual(stored[0]["site"], "University of Brightview")

    def test_an_ordinary_edit_does_not_erase_the_external_sites(self):
        junction_import.save_site_destination(
            self.db, "University of Brightview", "12345678901@zoomcrc.com")
        self.commit(export_text(course(receive=("University of Brightview",))))
        s = self.db.schedule.list_series()[0]
        self.db.schedule.update_series(s["id"], s["name"], s["vmr_alias"], "10:00",
                                       "10:45", s["days_of_week"], s["start_date"],
                                       s["end_date"], s["participants"], "2026-09-01")
        self.assertTrue(self.db.schedule.list_series()[0]["external_sites"])


class SiteDestinationTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_a_codec_name_is_saved_as_one_of_ours(self):
        saved = junction_import.save_site_destination(
            self.db, "Northlake Valley CC DL Rm #3 (374)", "Brookside DL Room")
        self.assertEqual(saved["kind"], "vmr")
        self.assertIn("northlake valley cc dl rm #3 (374)",
                      self.db.schedule.get_site_destinations())

    def test_saving_is_idempotent_on_spelling(self):
        junction_import.save_site_destination(
            self.db, "University  of Brightview", "12345678901@zoomcrc.com")
        junction_import.save_site_destination(
            self.db, "UNIVERSITY OF BRIGHTVIEW", "10987654321@zoomcrc.com")
        sites = self.db.schedule.get_site_destinations()
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites["university of brightview"]["destination"],
                         "10987654321@zoomcrc.com")

    def test_a_blank_destination_is_refused(self):
        with self.assertRaises(junction_import.SiteResolutionError):
            junction_import.save_site_destination(self.db, "Somewhere", "")


class RegisteredRoomAsASiteAnswerTestCase(JunctionTestCase):
    """Spec §7: a course whose host site is an OAKMERE room is answered with a
    registered external destination instead of a Zoom meeting typed out
    again. Resolution happens as the site is answered, so the import goes
    on freezing a plain string into the series exactly as it does today —
    `site_destinations` stays the narrow table §10 leaves unmerged.
    """

    def setUp(self):
        super().setUp()
        self.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901.6789..123456@zoomcrc.com")

    def test_a_room_name_is_answered_with_what_that_room_dials(self):
        saved = junction_import.save_site_destination(
            self.db, "Northlake Valley CC DL Rm #3 (374)", "OAKMERE SOC 150A")
        self.assertEqual(saved["destination"],
                         "12345678901.6789..123456@zoomcrc.com")
        self.assertEqual(saved["kind"], "external")

    def test_a_registered_room_is_stored_as_somebody_elses_bridge(self):
        # classify() would call this SIP address ours, meaning "no reason
        # to think otherwise". A row in the registry is reason.
        self.db.schedule.create_external_destination("Partner SIP", "room@partner.edu")
        saved = junction_import.save_site_destination(
            self.db, "Partner College", "Partner SIP")
        self.assertEqual(saved["destination"], "room@partner.edu")
        self.assertEqual(saved["kind"], "external")

    def test_an_explicit_vmr_kind_means_one_of_our_rooms_and_wins(self):
        """The escape hatch for a registry room that shares a codec's name.
        Without it there would be no way to answer with the codec."""
        self.db.schedule.create_external_destination("Brookside DL Room",
                                                     "99999999999@zoomcrc.com")
        saved = junction_import.save_site_destination(
            self.db, "Brookside annexe", "Brookside DL Room", kind="vmr")
        self.assertEqual(saved["destination"], "Brookside DL Room")
        self.assertEqual(saved["kind"], "vmr")

    def test_the_room_is_named_case_insensitively(self):
        saved = junction_import.save_site_destination(
            self.db, "Northlake Valley CC", "oakmere soc 150a")
        self.assertEqual(saved["destination"],
                         "12345678901.6789..123456@zoomcrc.com")

    def test_an_answered_site_resolves_the_course_and_is_frozen_into_it(self):
        junction_import.save_site_destination(
            self.db, "Northlake Valley CC DL Rm #3 (374)", "OAKMERE SOC 150A")
        text = export_text(course(host="Northlake Valley CC DL Rm #3 (374)"))
        result = junction_import.commit_import(
            self.db, self.config, text, trigger_materialize=lambda: None)
        self.assertTrue(result["valid"], result)
        series = self.db.schedule.list_series()[0]
        self.assertEqual(json.loads(series["external_sites"]),
                         [{"site": "Northlake Valley CC DL Rm #3 (374)",
                           "destination": "12345678901.6789..123456@zoomcrc.com",
                           "kind": "external"}])
        # The course itself is an ordinary VMR class with our rooms in it:
        # Pexip dials the bridge into the class VMR at the bell, which is
        # the #127 machinery spec §7 points this at.
        self.assertEqual(series["destination_kind"], "vmr")
        self.assertIsNone(series["external_destination_id"])

    def test_a_typed_destination_is_still_stored_exactly_as_typed(self):
        # Back-compatibility: an answer that is not a registered room name
        # goes through untouched, registry or no registry.
        saved = junction_import.save_site_destination(
            self.db, "University of Brightview", "10987654321@zoomcrc.com")
        self.assertEqual(saved["destination"], "10987654321@zoomcrc.com")


class AliasAllocationTestCase(JunctionTestCase):
    """The importer's allocator reads what ScheduleStore.next_free_vmr_alias reads
    (#291): a bridged class claims its conference in `vmrs`, so a local
    allocator that looked at `series` alone would hand a course a number
    another class's conference is already standing on.
    """

    def test_a_course_skips_an_alias_only_the_vmr_table_holds(self):
        self.db.schedule.insert_vmr("Somebody else's room", str(IMPORT_VMR_ALIAS_BASE))
        junction_import.commit_import(self.db, self.config,
                                      export_text(course()),
                                      trigger_materialize=lambda: None)
        self.assertEqual(self.db.schedule.list_series()[0]["vmr_alias"],
                         str(IMPORT_VMR_ALIAS_BASE + 1))

    def test_a_retired_class_alias_is_still_spent(self):
        # Unchanged by the switch: a retired class's conference may still
        # exist on the node, so its number is never recycled.
        self.db.schedule.insert_series("Retired", str(IMPORT_VMR_ALIAS_BASE), "09:00",
                                       "09:45", "0", "2026-01-01", "2026-06-01",
                                       json.dumps(["Brookside DL Room"]))
        self.db.schedule.deactivate_series(1, today="2026-06-02")
        junction_import.commit_import(self.db, self.config,
                                      export_text(course()),
                                      trigger_materialize=lambda: None)
        aliases = [s["vmr_alias"] for s in self.db.schedule.list_series()]
        self.assertEqual(aliases, [str(IMPORT_VMR_ALIAS_BASE + 1)])


if __name__ == "__main__":
    unittest.main()
