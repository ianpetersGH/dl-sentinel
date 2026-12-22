"""Exporting the schedule as the five golden CSVs (#312 P2).

The property under test throughout is byte-stability: the same database
must export the same bytes every time, because the whole feature's safety
check is a diff between an export and the committed files. So the fixture
builds one database holding every row kind the format can describe — a VMR
class, a direct external class, a bridged one, a paused one, a name full of
punctuation, no-school days, cancellations (including one on a retired
class), a retired room — and the first test simply exports it twice.
"""

import json
import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

from sentinel import schedule_export, schedule_files
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL, MODE_BRIDGED, MODE_DIRECT


def populate(db):
    """A database with one of everything, returned as a name -> id map."""
    oakmere = db.schedule.create_external_destination("OAKMERE SOC 150A",
                                                   "12345678901@zoomcrc.com")
    college = db.schedule.create_external_destination("Fieldstone ENG 110",
                                                   "98765432109@zoomcrc.com")

    db.schedule.insert_vmr("Spanish Room", "12345", pin="1234",
                           host_view="one_main_zero")
    db.schedule.insert_vmr("Adopted Room", "12300", managed_by_sentinel=False)
    retired = db.schedule.insert_vmr("Old Room", "12111")
    db.schedule.retire_vmr(retired)

    ids = {}
    ids["vmr"] = db.schedule.insert_series(
        "Spanish II", "12345", "09:00", "09:45", "0,2,4",
        "2026-09-01", "2027-06-01", json.dumps(["Room A", "Room B"]))
    ids["direct"] = db.schedule.insert_series(
        'Chem, "Honors"', "", "10:00", "10:50", "1,3",
        "2026-09-01", "2027-06-01", json.dumps(["Room B"]),
        auto_reconnect=False, destination_kind=KIND_EXTERNAL,
        external_destination_id=oakmere, external_mode=MODE_DIRECT)
    ids["bridged"] = db.schedule.insert_series(
        "Engineering 110", "12401", "11:00", "11:50", "4,0",
        "2026-09-01", "2027-06-01", json.dumps(["Room A"]),
        host_view="two_mains", destination_kind=KIND_EXTERNAL,
        external_destination_id=college, external_mode=MODE_BRIDGED)
    ids["paused"] = db.schedule.insert_series(
        "Study Hall", "12500", "13:00", "13:30", "0,1,2,3,4",
        "2026-09-01", "2027-06-01", json.dumps(["Room B", "Room A"]),
        paused=True)
    ids["retired"] = db.schedule.insert_series(
        "Latin I", "12600", "14:00", "14:30", "2",
        "2026-09-01", "2027-06-01", json.dumps(["Room A"]))

    db.schedule.add_exception_day("2026-11-26", "Thanksgiving")
    db.schedule.add_exception_day("2026-09-07")

    db.schedule.add_cancellation(ids["vmr"], "2026-10-13", "Teacher out")
    db.schedule.add_cancellation(ids["vmr"], "2026-09-15", "")
    db.schedule.add_cancellation(ids["paused"], "2026-10-13", "Assembly")
    db.schedule.add_cancellation(ids["retired"], "2026-10-20", "Never exported")

    # Retired last, so its cancellation rule is written while it is still a
    # real class — exactly how one would exist in the field.
    db.schedule.deactivate_series(ids["retired"], "2026-09-04")
    return ids


class ExportTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.ids = populate(self.db)

    def tearDown(self):
        self.db.close()

    def rows(self, filename, files=None):
        files = files if files is not None else schedule_export.export_files(
            self.db)
        return schedule_files.read_csv(files[filename],
                                       schedule_files.COLUMNS[filename])

    def class_row(self, name, files=None):
        for row in self.rows(schedule_files.CLASSES_FILE, files):
            if row["name"] == name:
                return row
        self.fail(f"no class named {name!r} in classes.csv")


class ByteStabilityTests(ExportTestCase):
    def test_two_exports_of_one_database_are_byte_identical(self):
        """The property the whole feature rests on. If this fails, every
        diff shows phantom changes and the drift check is worthless."""
        first = schedule_export.export_files(self.db)
        second = schedule_export.export_files(self.db)
        self.assertEqual(first, second)
        self.assertEqual(schedule_files.schedule_fingerprint(first),
                         schedule_files.schedule_fingerprint(second))

    def test_every_file_is_present_with_the_exact_header(self):
        files = schedule_export.export_files(self.db)
        self.assertEqual(sorted(files), sorted(schedule_files.CSV_FILES))
        for filename, columns in schedule_files.COLUMNS.items():
            self.assertEqual(files[filename].splitlines()[0],
                             ",".join(columns))
            self.assertTrue(files[filename].endswith("\n"))
            self.assertNotIn("\r", files[filename])

    def test_rows_are_sorted_by_their_documented_key(self):
        files = schedule_export.export_files(self.db)
        keys = [r["key"] for r in self.rows(schedule_files.CLASSES_FILE, files)]
        self.assertEqual(keys, sorted(keys))
        aliases = [r["alias"] for r in
                   self.rows(schedule_files.ROOMS_FILE, files)]
        self.assertEqual(aliases, sorted(aliases))
        names = [r["name"] for r in
                 self.rows(schedule_files.OUTSIDE_FILE, files)]
        self.assertEqual(names, sorted(names))
        dates = [r["date"] for r in
                 self.rows(schedule_files.NO_SCHOOL_FILE, files)]
        self.assertEqual(dates, sorted(dates))
        pairs = [(r["class_key"], r["date"]) for r in
                 self.rows(schedule_files.CANCELLATIONS_FILE, files)]
        self.assertEqual(pairs, sorted(pairs))

    def test_a_days_of_week_stored_out_of_order_exports_sorted(self):
        """'4,0' and '0,4' are the same week and must be the same bytes."""
        row = self.class_row("Engineering 110")
        self.assertEqual(row["days_of_week"], "0,4")


class ClassRowTests(ExportTestCase):
    def test_a_vmr_class_carries_its_alias_and_no_destination(self):
        row = self.class_row("Spanish II")
        self.assertEqual(row["vmr_alias"], "12345")
        self.assertEqual(row["destination"], "")
        self.assertEqual(row["external_mode"], "")
        self.assertEqual(row["participants"], "Room A;Room B")
        self.assertEqual(row["auto_reconnect"], "yes")
        self.assertEqual(row["paused"], "no")
        self.assertEqual(row["host_view"], "")
        self.assertEqual((row["start_date"], row["end_date"]),
                         ("2026-09-01", "2027-06-01"))

    def test_a_direct_external_class_carries_the_destination_name_only(self):
        row = self.class_row('Chem, "Honors"')
        self.assertEqual(row["vmr_alias"], "")
        self.assertEqual(row["destination"], "OAKMERE SOC 150A")
        self.assertEqual(row["external_mode"], MODE_DIRECT)
        self.assertEqual(row["auto_reconnect"], "no")

    def test_a_bridged_class_carries_both_its_alias_and_destination(self):
        """Contract amendment 5: a bridged class genuinely is both — our
        conference is provisioned and the far end is dialled into it."""
        row = self.class_row("Engineering 110")
        self.assertEqual(row["vmr_alias"], "12401")
        self.assertEqual(row["destination"], "Fieldstone ENG 110")
        self.assertEqual(row["external_mode"], MODE_BRIDGED)
        self.assertEqual(row["host_view"], "two_mains")

    def test_a_paused_class_says_so(self):
        self.assertEqual(self.class_row("Study Hall")["paused"], "yes")

    def test_a_name_with_a_comma_and_a_quote_round_trips(self):
        files = schedule_export.export_files(self.db)
        self.assertIn('"Chem, ""Honors"""', files[schedule_files.CLASSES_FILE])
        self.assertEqual(self.class_row('Chem, "Honors"', files)["name"],
                         'Chem, "Honors"')

    def test_a_retired_class_is_not_exported(self):
        names = [r["name"] for r in self.rows(schedule_files.CLASSES_FILE)]
        self.assertNotIn("Latin I", names)

    def test_a_class_pointing_at_a_deleted_destination_is_an_error(self):
        self.db.conn.execute(
            "UPDATE series SET external_destination_id = 9999 WHERE id = ?",
            (self.ids["direct"],))
        self.db.conn.commit()
        with self.assertRaises(schedule_export.ExportError) as caught:
            schedule_export.export_files(self.db)
        self.assertIn('Chem, "Honors"', str(caught.exception))


class SourceKeyTests(ExportTestCase):
    def test_export_backfills_a_key_and_preserves_it(self):
        first = schedule_export.export_files(self.db)
        keys = {r["name"]: r["key"] for r in
                self.rows(schedule_files.CLASSES_FILE, first)}
        self.assertEqual(keys["Spanish II"], "spanish-ii")
        self.assertEqual(keys["Study Hall"], "study-hall")
        stored = self.db.schedule.get_series(self.ids["vmr"])["source_key"]
        self.assertEqual(stored, "spanish-ii")

        # Renaming the class must not re-mint the key: the key is the
        # identity apply matches on, and re-minting it would retire the
        # class and create a twin.
        self.db.conn.execute("UPDATE series SET name = 'Spanish 2' WHERE id = ?",
                             (self.ids["vmr"],))
        self.db.conn.commit()
        renamed = {r["name"]: r["key"] for r in
                   self.rows(schedule_files.CLASSES_FILE)}
        self.assertEqual(renamed["Spanish 2"], "spanish-ii")

    def test_a_retired_class_holds_its_key_against_a_new_one(self):
        """`source_key` is UNIQUE, so a name colliding with a retired
        class's key must take the -2 suffix rather than fail to insert."""
        schedule_export.export_files(self.db)
        self.assertEqual(self.db.schedule.get_series(self.ids["retired"])["source_key"],
                         None)
        # The retired class was never keyed (export skips it), so key it by
        # hand the way a pre-existing export would have.
        self.db.schedule.set_series_source_key(self.ids["retired"], "latin-i")
        twin = self.db.schedule.insert_series(
            "Latin I", "12601", "15:00", "15:30", "2",
            "2026-09-01", "2027-06-01", json.dumps(["Room A"]))
        schedule_export.export_files(self.db)
        self.assertEqual(self.db.schedule.get_series(twin)["source_key"], "latin-i-2")

    def test_persist_keys_false_leaves_the_column_null(self):
        files = schedule_export.export_files(self.db, persist_keys=False)
        self.assertEqual(
            [r["key"] for r in
             self.rows(schedule_files.CLASSES_FILE, files)].count(""), 0)
        for name in ("vmr", "direct", "bridged", "paused"):
            self.assertIsNone(
                self.db.schedule.get_series(self.ids[name])["source_key"])

    def test_keys_are_assigned_in_a_deterministic_order(self):
        """Two same-named classes must take the same suffix on every
        export, so assignment walks (start_time, name, id)."""
        early = self.db.schedule.insert_series(
            "Art", "12700", "08:00", "08:30", "0",
            "2026-09-01", "2027-06-01", json.dumps(["Room A"]))
        late = self.db.schedule.insert_series(
            "Art", "18109", "16:00", "16:30", "0",
            "2026-09-01", "2027-06-01", json.dumps(["Room A"]))
        schedule_export.export_files(self.db)
        self.assertEqual(self.db.schedule.get_series(early)["source_key"], "art")
        self.assertEqual(self.db.schedule.get_series(late)["source_key"], "art-2")


class OtherFileTests(ExportTestCase):
    def test_no_school_days_carry_every_date_and_a_blank_reason(self):
        rows = self.rows(schedule_files.NO_SCHOOL_FILE)
        self.assertEqual(rows, [{"date": "2026-09-07", "reason": "",
                                 "district": "", "until": ""},
                                {"date": "2026-11-26",
                                 "reason": "Thanksgiving", "district": "",
                                 "until": ""}])

    def test_cancellations_name_their_class_by_key_and_omit_retired(self):
        rows = self.rows(schedule_files.CANCELLATIONS_FILE)
        self.assertEqual(
            rows,
            [{"class_key": "spanish-ii", "date": "2026-09-15", "reason": ""},
             {"class_key": "spanish-ii", "date": "2026-10-13",
              "reason": "Teacher out"},
             {"class_key": "study-hall", "date": "2026-10-13",
              "reason": "Assembly"}])

    def test_rooms_carry_intent_and_omit_retired_rows(self):
        rows = self.rows(schedule_files.ROOMS_FILE)
        self.assertEqual([r["alias"] for r in rows], ["12300", "12345"])
        self.assertEqual(
            rows[1],
            {"name": "Spanish Room", "alias": "12345", "pin": "1234",
             "host_view": "one_main_zero", "guest_view": "",
             "managed_by_sentinel": "yes"})
        self.assertEqual(rows[0]["managed_by_sentinel"], "no")

    def test_outside_destinations_omit_kind(self):
        rows = self.rows(schedule_files.OUTSIDE_FILE)
        self.assertEqual(rows, [
            {"name": "Fieldstone ENG 110",
             "destination": "98765432109@zoomcrc.com"},
            {"name": "OAKMERE SOC 150A",
             "destination": "12345678901@zoomcrc.com"}])


class FingerprintTests(ExportTestCase):
    def test_fingerprint_is_stable_and_never_writes(self):
        before = schedule_export.fingerprint(self.db)
        self.assertEqual(before, schedule_export.fingerprint(self.db))
        self.assertIsNone(self.db.schedule.get_series(self.ids["vmr"])["source_key"])

    def test_fingerprint_changes_when_a_class_changes(self):
        before = schedule_export.fingerprint(self.db)
        self.db.schedule.update_series(self.ids["vmr"], "Spanish II", "12345", "09:05",
                                       "09:45", "0,2,4", "2026-09-01", "2027-06-01",
                                       json.dumps(["Room A", "Room B"]), "2026-09-04")
        self.assertNotEqual(before, schedule_export.fingerprint(self.db))

    def test_fingerprint_changes_when_a_no_school_day_is_added(self):
        before = schedule_export.fingerprint(self.db)
        self.db.schedule.add_exception_day("2026-12-24", "Winter break")
        self.assertNotEqual(before, schedule_export.fingerprint(self.db))

    def test_fingerprint_ignores_runtime_state(self):
        """A poll landing or a conference being provisioned must not move
        the fingerprint, or the drift check cries wolf every morning."""
        before = schedule_export.fingerprint(self.db)
        vmr = self.db.schedule.get_vmr_by_alias("12345")
        self.db.schedule.set_vmr_provision_state(vmr["id"], "created",
                                                 conference_id="c-1")
        self.assertEqual(before, schedule_export.fingerprint(self.db))


class MetadataAndPackagingTests(ExportTestCase):
    def test_metadata_has_the_four_keys_and_a_default_timestamp(self):
        meta = schedule_export.export_metadata("abc123", "DLSENTINEL01",
                                               "2.3.0")
        self.assertEqual(sorted(meta),
                         ["exported_at", "fingerprint", "sentinel_version",
                          "source_host"])
        self.assertEqual(len(meta["exported_at"]), len("2026-09-04T14:03:11"))
        self.assertEqual(
            schedule_export.metadata_text(meta),
            json.dumps(meta, indent=2, sort_keys=True) + "\n")

    def test_write_export_writes_six_files_that_read_back(self):
        files = schedule_export.export_files(self.db)
        meta = schedule_export.export_metadata(
            schedule_files.schedule_fingerprint(files), "HOST", "2.3.0",
            exported_at="2026-09-04T14:03:11")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "schedule"
            written = schedule_export.write_export(str(target), files, meta)
            self.assertEqual(
                sorted(Path(p).name for p in written),
                sorted(schedule_files.CSV_FILES
                       + (schedule_files.METADATA_FILE,)))
            for filename in schedule_files.CSV_FILES:
                self.assertEqual(
                    (target / filename).read_text(encoding="utf-8"),
                    files[filename])
            reloaded = json.loads(
                (target / schedule_files.METADATA_FILE).read_text("utf-8"))
            self.assertEqual(reloaded, meta)
            # Overwriting in place is deliberate: the directory is
            # committed and export must not remove what it did not write.
            (target / "README.md").write_text("keep me", encoding="utf-8")
            schedule_export.write_export(str(target), files, meta)
            self.assertTrue((target / "README.md").exists())

    def test_zip_round_trips_to_the_same_bodies_in_a_fixed_order(self):
        files = schedule_export.export_files(self.db)
        meta = schedule_export.export_metadata(
            "abc123", "HOST", "2.3.0", exported_at="2026-09-04T14:03:11")
        blob = schedule_export.zip_export(files, meta)
        with zipfile.ZipFile(BytesIO(blob)) as archive:
            self.assertEqual(
                archive.namelist(),
                list(schedule_files.CSV_FILES) + [schedule_files.METADATA_FILE])
            for filename in schedule_files.CSV_FILES:
                self.assertEqual(archive.read(filename).decode("utf-8"),
                                 files[filename])
            self.assertEqual(
                json.loads(archive.read(schedule_files.METADATA_FILE)), meta)
        # Same inputs, same bytes: the entry timestamps are pinned rather
        # than read from the clock.
        self.assertEqual(blob, schedule_export.zip_export(files, meta))


class EmptyDatabaseTests(unittest.TestCase):
    def test_an_empty_database_exports_headers_only(self):
        db = DB(Path(":memory:"))
        try:
            files = schedule_export.export_files(db)
            for filename, columns in schedule_files.COLUMNS.items():
                self.assertEqual(files[filename], ",".join(columns) + "\n")
            self.assertEqual(schedule_export.fingerprint(db),
                             schedule_files.schedule_fingerprint(files))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
