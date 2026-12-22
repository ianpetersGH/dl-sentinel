"""CSV import of bookings.

The data arrives hand-typed, so the tests lean on realistic mistakes — a
typo'd room name, an inverted window, a conflict with something already
scheduled and with another row in the same file — over exhaustively
enumerating every valid combination.
"""

import csv
import io
import json
import unittest
from pathlib import Path

from sentinel import csv_import
from sentinel.constants import IMPORT_VMR_ALIAS_BASE
from sentinel.db import DB
from sentinel.destinations import DestinationError

from fixtures import TIMEZONE, make_config
from helpers import FakePexipConfig as FakePexip


HEADER = "name,vmr_alias,start_time,end_time,days_of_week,date,start_date,end_date,participants"


def row(name="Algebra 2", vmr="12345", start="09:00", end="09:45",
       days="0,1,2,3,4", date="", start_date="2026-09-01",
       end_date="2027-06-01", participants="Room A;Room B"):
    return [name, vmr, start, end, days, date, start_date, end_date, participants]


def csv_text(*rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HEADER.split(","))
    for r in rows:
        writer.writerow(r)
    return buf.getvalue()


class CsvImportTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(switch=True, timezone=TIMEZONE)

    def tearDown(self):
        self.db.close()


class TemplateTests(CsvImportTestCase):
    def test_header_example_row_and_room_list(self):
        text = csv_import.build_template(self.config)
        lines = text.splitlines()
        # The template carries the optional columns that HEADER (a file
        # written before they existed) deliberately omits: auto_reconnect,
        # and #291's destination pair beside the vmr_alias they replace.
        self.assertEqual(
            lines[0],
            "name,vmr_alias,destination,external_mode,start_time,end_time,"
            "days_of_week,date,start_date,end_date,participants,"
            "auto_reconnect,outside_participant_expected")
        self.assertIn("Spanish II", lines[1])
        self.assertIn("Room A", text)
        self.assertIn("Room B", text)
        self.assertNotIn("Switch", text)   # not a codec, not a valid room

    def test_the_example_row_itself_is_valid_data(self):
        text = csv_import.build_template(self.config)
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertTrue(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "would_create")


class DataRowParsingTests(CsvImportTestCase):
    def test_the_reference_section_is_not_parsed_as_data(self):
        text = (csv_text(row()) + "\n"
               + "Available rooms\nRoom A\nRoom B\n")
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(len(result["rows"]), 1)

    def test_missing_required_columns_is_a_file_error(self):
        result = csv_import.dry_run(self.db, self.config, "name,vmr_alias\nx,y\n")
        self.assertFalse(result["valid"])
        self.assertIn("Missing required column", result["file_error"])

    def test_no_data_rows_is_a_file_error(self):
        result = csv_import.dry_run(self.db, self.config, HEADER + "\n")
        self.assertFalse(result["valid"])
        self.assertIn("no data rows", result["file_error"])


class RowValidationTests(CsvImportTestCase):
    def test_a_clean_row_would_create(self):
        result = csv_import.dry_run(self.db, self.config, csv_text(row()))
        self.assertTrue(result["valid"])
        self.assertEqual(result["rows"], [{"row": 1, "status": "would_create",
                                          "name": "Algebra 2", "errors": []}])

    def test_missing_required_field_names_it(self):
        text = csv_text(row(name=""))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("missing required field: name", result["rows"][0]["errors"][0])

    def test_bad_time_format_is_invalid(self):
        result = csv_import.dry_run(self.db, self.config, csv_text(row(start="9am")))
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("start_time must be a time", result["rows"][0]["errors"][0])

    def test_inverted_window_is_invalid(self):
        result = csv_import.dry_run(self.db, self.config,
                                    csv_text(row(start="10:00", end="09:00")))
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("end_time must be after start_time",
                     result["rows"][0]["errors"][0])

    def test_date_and_recurring_fields_together_is_invalid(self):
        text = csv_text(row(date="2026-09-05"))   # start_date/end_date/days also set
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("either date", result["rows"][0]["errors"][0])

    def test_a_one_off_row_via_date_is_valid(self):
        text = csv_text(row(date="2026-09-07", days="", start_date="", end_date=""))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertTrue(result["valid"])

    def test_end_date_before_start_date_is_invalid(self):
        text = csv_text(row(start_date="2027-06-01", end_date="2026-09-01"))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("end_date must not be before", result["rows"][0]["errors"][0])

    def test_bad_days_of_week_is_invalid(self):
        result = csv_import.dry_run(self.db, self.config, csv_text(row(days="9")))
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("days_of_week", result["rows"][0]["errors"][0])

    def test_unknown_room_names_the_nearest_match(self):
        text = csv_text(row(participants="Room A;Rooom B"))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(result["rows"][0]["status"], "invalid")
        error = result["rows"][0]["errors"][0]
        self.assertIn("unknown room: 'Rooom B'", error)
        self.assertIn("Did you mean 'Room B'", error)

    def test_a_non_codec_device_is_not_a_valid_room(self):
        text = csv_text(row(participants="Switch"))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("unknown room: 'Switch'", result["rows"][0]["errors"][0])

    def test_duplicate_participants_are_deduped_not_an_error(self):
        text = csv_text(row(participants="Room A;Room A;Room B"))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertTrue(result["valid"])

    def test_field_over_the_length_limit_is_invalid(self):
        text = csv_text(row(name="x" * 200))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("too long", result["rows"][0]["errors"][0])


class ConflictTests(CsvImportTestCase):
    def test_conflicts_with_an_existing_series(self):
        self.db.schedule.insert_series("Existing", "12345", "09:00", "09:45", "0,1,2,3,4",
                                       "2026-01-01", "2026-12-31", json.dumps(["Room A"]))
        result = csv_import.dry_run(self.db, self.config, csv_text(row()))
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "would_conflict")

    def test_two_rows_in_the_same_file_conflict_with_each_other(self):
        text = csv_text(row(name="First", vmr="11111"),
                        row(name="Second", vmr="22222"))   # same rooms/time
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "would_create")
        self.assertEqual(result["rows"][1]["status"], "would_conflict")

    def test_non_overlapping_rows_both_create(self):
        text = csv_text(row(name="First", vmr="11111", start="09:00", end="09:45"),
                        row(name="Second", vmr="22222", start="10:00", end="10:45"))
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertTrue(result["valid"])


class DryRunDoesNotWriteTests(CsvImportTestCase):
    def test_a_valid_file_writes_nothing(self):
        csv_import.dry_run(self.db, self.config, csv_text(row()))
        self.assertEqual(self.db.schedule.list_series(), [])

    def test_an_invalid_file_writes_nothing(self):
        csv_import.dry_run(self.db, self.config, csv_text(row(name="")))
        self.assertEqual(self.db.schedule.list_series(), [])


class AutoReconnectColumnTests(CsvImportTestCase):
    """The optional auto_reconnect column (#114)."""

    @staticmethod
    def _text(value):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(HEADER.split(",") + ["auto_reconnect"])
        writer.writerow(row() + [value])
        return buf.getvalue()

    def _import(self, value):
        result = csv_import.commit_import(self.db, self.config,
                                          self._text(value))
        self.assertTrue(result["valid"], result.get("rows"))
        return self.db.schedule.get_series(result["created_series_ids"][0])

    def test_a_file_without_the_column_imports_as_enabled(self):
        # HEADER is a spreadsheet written before the column existed.
        result = csv_import.commit_import(self.db, self.config, csv_text(row()))
        series = self.db.schedule.get_series(result["created_series_ids"][0])
        self.assertEqual(series["auto_reconnect"], 1)

    def test_a_blank_cell_means_enabled(self):
        self.assertEqual(self._import("")["auto_reconnect"], 1)

    def test_yes_and_no_are_honoured(self):
        for value in ("yes", "Yes", "true", "1", "on"):
            with self.subTest(value=value):
                self.assertEqual(self._import(value)["auto_reconnect"], 1)
                self.db.conn.execute("DELETE FROM series")
                self.db.conn.commit()
        for value in ("no", "No", "false", "0", "off"):
            with self.subTest(value=value):
                self.assertEqual(self._import(value)["auto_reconnect"], 0)
                self.db.conn.execute("DELETE FROM series")
                self.db.conn.commit()

    def test_an_unreadable_value_is_a_row_error(self):
        result = csv_import.dry_run(self.db, self.config, self._text("maybe"))
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "invalid")
        self.assertIn("auto_reconnect", result["rows"][0]["errors"][0])


class ExternalColumnTestCase(CsvImportTestCase):
    """A registered room and a file that carries both new columns."""

    def setUp(self):
        super().setUp()
        self.dest_id = self.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901.6789..123456@zoomcrc.com")

    @staticmethod
    def _text(*rows):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(HEADER.split(",") + ["destination", "external_mode"])
        for r in rows:
            writer.writerow(r)
        return buf.getvalue()

    @staticmethod
    def _row(destination="OAKMERE SOC 150A", mode="", vmr="", **kwargs):
        return row(vmr=vmr, **kwargs) + [destination, mode]

    def _commit(self, *rows):
        result = csv_import.commit_import(self.db, self.config,
                                          self._text(*rows),
                                          trigger_materialize=lambda: None)
        self.assertTrue(result["valid"], result.get("rows"))
        return [self.db.schedule.get_series(i) for i in result["created_series_ids"]]


class ExternalDestinationColumnTests(ExternalColumnTestCase):
    """A class held on somebody else's bridge, booked from a spreadsheet
    (#291, spec §7): a `destination` column naming a registered room and an
    `external_mode` column, exactly one of destination / vmr_alias per row.

    Every file here carries both new columns, because the pin that matters
    most — a spreadsheet that has never heard of them importing exactly as
    it does today — is every other test in this module, which uses HEADER.
    """

    def test_a_row_naming_a_registered_room_creates_an_external_class(self):
        series = self._commit(self._row())[0]
        self.assertEqual(series["destination_kind"], "external")
        self.assertEqual(series["external_destination_id"], self.dest_id)
        self.assertEqual(series["external_mode"], "direct")
        # '' is what makes the materializer skip provisioning (spec §2).
        self.assertEqual(series["vmr_alias"], "")

    def test_the_room_is_named_case_insensitively(self):
        series = self._commit(self._row(destination="oakmere soc 150a"))[0]
        self.assertEqual(series["external_destination_id"], self.dest_id)

    def test_blank_new_columns_import_as_a_vmr_class(self):
        series = self._commit(self._row(destination="", vmr="12345"))[0]
        self.assertEqual(series["destination_kind"], "vmr")
        self.assertEqual(series["vmr_alias"], "12345")
        self.assertIsNone(series["external_mode"])

    def test_an_unknown_room_names_the_nearest_match(self):
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row("OAKMERE SOC 150B")))
        self.assertFalse(result["valid"])
        error = result["rows"][0]["errors"][0]
        self.assertIn("unknown external room: 'OAKMERE SOC 150B'", error)
        self.assertIn("Did you mean 'OAKMERE SOC 150A'", error)

    def test_an_unknown_room_with_nothing_close_just_says_so(self):
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row("Nowhere")))
        error = result["rows"][0]["errors"][0]
        self.assertIn("unknown external room: 'Nowhere'.", error)
        self.assertNotIn("Did you mean", error)

    def test_both_a_room_and_an_alias_is_refused(self):
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row(vmr="12345")))
        self.assertFalse(result["valid"])
        self.assertIn("not both", result["rows"][0]["errors"][0])

    def test_neither_is_the_missing_field_it_has_always_been(self):
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row(destination="")))
        self.assertEqual(result["rows"][0]["errors"],
                         ["row 1: missing required field: vmr_alias"])

    def test_a_file_of_external_rows_need_not_carry_a_vmr_alias_column(self):
        buf = io.StringIO()
        writer = csv.writer(buf)
        columns = [c for c in HEADER.split(",") if c != "vmr_alias"]
        writer.writerow(columns + ["destination"])
        writer.writerow([c for i, c in enumerate(row())
                         if HEADER.split(",")[i] != "vmr_alias"]
                        + ["OAKMERE SOC 150A"])
        result = csv_import.dry_run(self.db, self.config, buf.getvalue())
        self.assertTrue(result["valid"], result)

    def test_a_file_with_neither_column_still_names_vmr_alias(self):
        text = ("name,start_time,end_time,participants\n"
                "Algebra 2,09:00,09:45,Room A\n")
        result = csv_import.dry_run(self.db, self.config, text)
        self.assertEqual(result["file_error"],
                         "Missing required column(s): vmr_alias")

    def test_an_unreadable_mode_is_a_row_error(self):
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row(mode="maybe")))
        self.assertFalse(result["valid"])
        self.assertIn("external_mode must be direct or bridged",
                      result["rows"][0]["errors"][0])

    def test_a_mode_on_a_vmr_row_is_a_row_error(self):
        # Ignoring it would import a plain VMR class for somebody who
        # believes they have just booked one on a bridge.
        result = csv_import.dry_run(self.db, self.config, self._text(
            self._row(destination="", vmr="12345", mode="bridged")))
        self.assertFalse(result["valid"])
        self.assertIn("external_mode only applies",
                      result["rows"][0]["errors"][0])

    def test_a_bridged_row_is_allocated_and_claims_an_alias(self):
        series = self._commit(self._row(mode="bridged"))[0]
        self.assertEqual(series["external_mode"], "bridged")
        self.assertEqual(series["vmr_alias"], str(IMPORT_VMR_ALIAS_BASE))
        # The claim, not just the series column: without it the number goes
        # back into the pool the moment the class is edited, and the next
        # bridged class lands in this one's conference.
        claimed = self.db.schedule.get_vmr_by_alias(str(IMPORT_VMR_ALIAS_BASE))
        self.assertEqual(claimed["name"], "Algebra 2")
        self.assertNotEqual(self.db.schedule.next_free_vmr_alias(IMPORT_VMR_ALIAS_BASE),
                            str(IMPORT_VMR_ALIAS_BASE))

    def test_two_bridged_rows_in_one_file_get_different_aliases(self):
        created = self._commit(
            self._row(name="First", mode="bridged", start="09:00", end="09:45"),
            self._row(name="Second", mode="bridged", start="10:00", end="10:45"))
        self.assertEqual([s["vmr_alias"] for s in created],
                         [str(IMPORT_VMR_ALIAS_BASE),
                          str(IMPORT_VMR_ALIAS_BASE + 1)])

    def test_an_allocated_alias_skips_one_a_vmr_already_holds(self):
        self.db.schedule.insert_vmr("Somebody else's room", str(IMPORT_VMR_ALIAS_BASE))
        series = self._commit(self._row(mode="bridged"))[0]
        self.assertEqual(series["vmr_alias"], str(IMPORT_VMR_ALIAS_BASE + 1))

    def test_an_allocated_alias_skips_one_this_file_types_by_hand(self):
        created = self._commit(
            self._row(destination="", vmr=str(IMPORT_VMR_ALIAS_BASE),
                      name="Typed", start="09:00", end="09:45"),
            self._row(name="Bridged", mode="bridged",
                      start="10:00", end="10:45"))
        self.assertEqual(created[1]["vmr_alias"],
                         str(IMPORT_VMR_ALIAS_BASE + 1))

    def test_a_bridged_class_provisions_its_vmr(self):
        # The other half of spec §4: a bridged class really does hold a
        # conference of ours, so the immediate sync creates it.
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        fake = FakePexip()
        result = csv_import.commit_import(
            self.db, self.config,
            self._text(self._row(mode="bridged", start_date=today)),
            pexip_client=fake)
        self.assertTrue(result["valid"], result.get("rows"))
        self.assertEqual(fake.created,
                         [("Algebra 2", [str(IMPORT_VMR_ALIAS_BASE)])])

    def test_a_direct_class_provisions_nothing(self):
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        fake = FakePexip()
        csv_import.commit_import(self.db, self.config,
                                 self._text(self._row(start_date=today)),
                                 pexip_client=fake)
        self.assertEqual(fake.created, [])

    def test_a_claim_raced_between_the_read_and_the_insert_writes_nothing(self):
        """The narrow window — one statement wide, inside the claim."""
        real_insert = self.db.schedule.insert_vmr

        def steal(name, alias, **kwargs):
            real_insert("Racer", alias)
            return real_insert(name, alias, **kwargs)

        self.db.schedule.insert_vmr = steal
        try:
            result = csv_import.commit_import(
                self.db, self.config, self._text(self._row(mode="bridged")),
                trigger_materialize=lambda: None)
        finally:
            self.db.schedule.insert_vmr = real_insert
        self.assertFalse(result["valid"])
        self.assertIn("claimed by something else", result["file_error"])
        self.assertEqual(self.db.schedule.list_series(), [])

    def test_an_alias_claimed_since_validation_is_refused_not_adopted(self):
        """The wide window, and the one that matters: the allocator's read
        is a whole validation pass old by the time the claim runs. Adopting
        the row it finds would put this course in somebody else's
        conference — two operators committing bridged files at once, or one
        double-submitting, against a threaded server."""
        real_taken = self.db.schedule.taken_vmr_aliases

        def stale():
            taken = real_taken()
            # Somebody else's commit claims the number after this read.
            self.db.schedule.insert_vmr("Someone else's course",
                                        str(IMPORT_VMR_ALIAS_BASE))
            self.db.schedule.taken_vmr_aliases = real_taken
            return taken

        self.db.schedule.taken_vmr_aliases = stale
        try:
            result = csv_import.commit_import(
                self.db, self.config, self._text(self._row(mode="bridged")),
                trigger_materialize=lambda: None)
        finally:
            self.db.schedule.taken_vmr_aliases = real_taken
        self.assertFalse(result["valid"])
        self.assertIn("chosen as free", result["file_error"])
        self.assertIn("Nothing was imported", result["file_error"])
        self.assertEqual(self.db.schedule.list_series(), [])
        # This injection is inside the transaction, so it rolls back too.
        # A real concurrent writer waits until validation and commit finish.
        self.assertEqual(self.db.schedule.list_vmrs(), [])

    def test_a_refusal_rolls_back_all_prior_claims(self):
        """A refusal partway down the file leaves neither rows nor aliases."""
        real_claim = self.db.schedule.claim_bridged_alias

        def refuse_the_second(name, alias, **kwargs):
            if alias == str(IMPORT_VMR_ALIAS_BASE + 1):
                raise DestinationError(f"VMR alias {alias} was taken.")
            return real_claim(name, alias, **kwargs)

        self.db.schedule.claim_bridged_alias = refuse_the_second
        try:
            result = csv_import.commit_import(
                self.db, self.config,
                self._text(self._row(name="First", mode="bridged",
                                     start="09:00", end="09:45"),
                           self._row(name="Second", mode="bridged",
                                     start="10:00", end="10:45")),
                trigger_materialize=lambda: None)
        finally:
            self.db.schedule.claim_bridged_alias = real_claim
        self.assertFalse(result["valid"])
        self.assertIn("all claims were rolled back", result["file_error"])
        self.assertEqual(self.db.schedule.list_series(), [])
        self.assertEqual(self.db.schedule.list_vmrs(), [])

    def test_an_allocated_alias_is_reported_so_it_can_be_found(self):
        # The operator never typed this number and it is on no other
        # screen, so a conflict naming it would otherwise name nothing
        # they could look up.
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row(mode="bridged")))
        self.assertEqual(result["rows"][0]["vmr_alias"],
                         str(IMPORT_VMR_ALIAS_BASE))

    def test_a_hand_typed_row_reports_no_alias(self):
        # Only a number the server chose is reported: adding one to every
        # row would change the report every file predating #291 produces.
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row()))
        self.assertNotIn("vmr_alias", result["rows"][0])
        old = csv_import.dry_run(self.db, self.config, csv_text(row()))
        self.assertEqual(old["rows"], [{"row": 1, "status": "would_create",
                                        "name": "Algebra 2", "errors": []}])


class ExternalDestinationConflictTests(ExternalColumnTestCase):
    """Spec §6 at the surface most likely to create the collision: a term's
    worth of rows pasted in at once. Both rows carry `vmr_alias` of `''`,
    so nothing but the destination key can tell them apart."""

    def setUp(self):
        super().setUp()
        self.other_id = self.db.schedule.create_external_destination(
            "OAKMERE SOC 202B", "10987654321@zoomcrc.com")

    def test_two_rows_on_one_room_at_once_collide(self):
        result = csv_import.dry_run(self.db, self.config, self._text(
            self._row(name="First", participants="Room A"),
            self._row(name="Second", participants="Room B")))
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][1]["status"], "would_conflict")
        # Named by the name the operator picked, not by the row id.
        self.assertIn("External room OAKMERE SOC 150A",
                      result["rows"][1]["errors"][0])

    def test_two_rows_on_different_rooms_at_once_both_create(self):
        # The other direction of the same fix: a blank alias must not make
        # every external row collide with every other one (spec §8 trap 1).
        result = csv_import.dry_run(self.db, self.config, self._text(
            self._row(name="First", participants="Room A"),
            self._row(name="Second", destination="OAKMERE SOC 202B",
                      participants="Room B")))
        self.assertTrue(result["valid"], result)

    def test_a_row_collides_with_an_external_series_already_scheduled(self):
        self.db.schedule.insert_series(
            "Already booked", "", "09:00", "09:45", "0,1,2,3,4",
            "2026-01-01", "2026-12-31", json.dumps(["Room A"]),
            destination_kind="external",
            external_destination_id=self.dest_id, external_mode="direct")
        result = csv_import.dry_run(self.db, self.config,
                                    self._text(self._row(participants="Room B")))
        self.assertFalse(result["valid"])
        self.assertEqual(result["rows"][0]["status"], "would_conflict")

    def test_a_vmr_row_still_conflicts_in_the_words_it_always_has(self):
        self.db.schedule.insert_series("Existing", "12345", "09:00", "09:45",
                                       "0,1,2,3,4", "2026-01-01", "2026-12-31",
                                       json.dumps(["Room A"]))
        result = csv_import.dry_run(self.db, self.config, self._text(
            self._row(destination="", vmr="12345", participants="Room B")))
        self.assertIn("VMR alias 12345", result["rows"][0]["errors"][0])


class CommitTests(CsvImportTestCase):
    def test_a_clean_file_commits_and_materializes(self):
        # A start_date inside the materialization horizon, so this also
        # proves commit_import materializes immediately rather than waiting
        # for the nightly pass — same as the JSON create endpoint does.
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        text = csv_text(row(start_date=today, end_date="2027-06-01"))
        result = csv_import.commit_import(self.db, self.config, text)
        self.assertTrue(result["valid"])
        self.assertEqual(len(result["created_series_ids"]), 1)
        self.assertEqual(len(self.db.schedule.list_series()), 1)
        occurrences = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertTrue(occurrences)

    def test_all_or_nothing_one_bad_row_commits_none(self):
        text = csv_text(row(name="Good one"), row(name=""))
        result = csv_import.commit_import(self.db, self.config, text)
        self.assertFalse(result["valid"])
        self.assertEqual(self.db.schedule.list_series(), [])

    def test_re_validates_rather_than_trusting_a_stale_dry_run(self):
        text = csv_text(row())
        first = csv_import.dry_run(self.db, self.config, text)
        self.assertTrue(first["valid"])

        # Something else claims the slot between the dry-run and the commit.
        self.db.schedule.insert_series("Snuck In", "99999", "09:00", "09:45",
                                       "0,1,2,3,4", "2026-09-01", "2027-06-01",
                                       json.dumps(["Room A"]))

        result = csv_import.commit_import(self.db, self.config, text)
        self.assertFalse(result["valid"])
        # Only the row inserted directly above exists — the import committed
        # nothing despite an earlier dry-run saying it would.
        self.assertEqual(len(self.db.schedule.list_series()), 1)
        self.assertEqual(self.db.schedule.list_series()[0]["name"], "Snuck In")

    def test_provisions_a_missing_vmr_for_a_new_alias_immediately(self):
        # Issue #31: without this, a freshly-imported series' VMR would sit
        # unprovisioned until the scheduler's next once-a-day sync_vmrs pass.
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        text = csv_text(row(start_date=today, end_date="2027-06-01"))
        fake = FakePexip()
        csv_import.commit_import(self.db, self.config, text, pexip_client=fake)
        self.assertEqual(fake.created, [("Algebra 2", ["12345"])])

    def test_an_alias_that_already_exists_on_pexip_is_not_recreated(self):
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        text = csv_text(row(start_date=today, end_date="2027-06-01"))
        fake = FakePexip(conferences=[{"aliases": ["12345"]}])
        csv_import.commit_import(self.db, self.config, text, pexip_client=fake)
        self.assertEqual(fake.created, [])

    def test_imported_series_are_ordinary_series(self):
        # No import-provenance column, nothing that behaves differently
        # later (spec §8.2).
        result = csv_import.commit_import(self.db, self.config, csv_text(row()))
        series = self.db.schedule.get_series(result["created_series_ids"][0])
        self.assertEqual(set(series) - {"id"}, {
            "name", "vmr_alias", "start_time", "end_time", "days_of_week",
            "start_date", "end_date", "participants", "active",
            "deactivated_at", "auto_reconnect", "host_view",
            "external_sites",
            # #291: the importer does not set these, so an imported class
            # is a VMR class by default exactly as it was before — which is
            # the claim this test is making.
            "destination_kind", "external_destination_id", "external_mode",
            # #307: paused flag defaults to 0 (active).
            "paused",
            # #312: the golden schedule's class identity, NULL until an
            # export mints one -- so an imported class still carries no
            # provenance of its own, which is what this test is claiming.
            "source_key", "outside_participant_expected",
        })
        self.assertEqual(series["destination_kind"], "vmr")
        self.assertEqual(series["paused"], 0)


if __name__ == "__main__":
    unittest.main()
