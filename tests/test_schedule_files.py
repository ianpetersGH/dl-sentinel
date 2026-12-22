"""The golden schedule's file format (#312): slugs, CSV, fingerprint."""

import unittest

from sentinel import schedule_files as sf


class ClassKeyTests(unittest.TestCase):
    def test_a_name_becomes_a_slug(self):
        self.assertEqual(sf.class_key("Spanish II", set()), "spanish-ii")

    def test_runs_of_punctuation_collapse_to_one_dash(self):
        self.assertEqual(
            sf.class_key("Algebra  I -- (Period 3)", set()),
            "algebra-i-period-3")

    def test_leading_and_trailing_dashes_are_stripped(self):
        self.assertEqual(sf.class_key("  !Art!  ", set()), "art")

    def test_a_name_with_no_usable_characters_still_gets_a_key(self):
        self.assertEqual(sf.class_key("???", set()), "class")

    def test_collisions_take_the_first_free_suffix(self):
        """Two schools both run 'Spanish II' at different times, which is
        exactly why series has no natural key in the first place."""
        taken = set()
        keys = []
        for _ in range(3):
            key = sf.class_key("Spanish II", taken)
            taken.add(key)
            keys.append(key)
        self.assertEqual(keys, ["spanish-ii", "spanish-ii-2", "spanish-ii-3"])

    def test_a_gap_in_the_suffixes_is_filled(self):
        taken = {"spanish-ii", "spanish-ii-3"}
        self.assertEqual(sf.class_key("Spanish II", taken), "spanish-ii-2")

    def test_the_taken_set_is_not_modified(self):
        taken = {"spanish-ii"}
        sf.class_key("Spanish II", taken)
        self.assertEqual(taken, {"spanish-ii"})


class WriteReadTests(unittest.TestCase):
    def test_an_older_room_export_drops_the_unused_lifecycle_column(self):
        old = ("name,alias,pin,host_view,guest_view,lifecycle,managed_by_sentinel\n"
               "Spanish Room,60001,4821,one_main_zero,,always_on,yes\n")
        rows = sf.read_schedule_csv(sf.ROOMS_FILE, old)
        self.assertEqual(rows, [{"name": "Spanish Room", "alias": "60001",
                                 "pin": "4821", "host_view": "one_main_zero",
                                 "guest_view": "", "managed_by_sentinel": "yes"}])
        current = sf.write_csv(sf.ROOM_COLUMNS, rows)
        self.assertNotIn("lifecycle", current)
        self.assertEqual(sf.read_schedule_csv(sf.ROOMS_FILE, current), rows)

    def test_header_only_when_there_are_no_rows(self):
        self.assertEqual(sf.write_csv(("a", "b"), []), "a,b\n")

    def test_missing_keys_and_nones_write_blank(self):
        text = sf.write_csv(("a", "b", "c"), [{"a": "1", "c": None}])
        self.assertEqual(text, "a,b,c\n1,,\n")

    def test_booleans_are_refused(self):
        """The format spells flags yes/no; a stray True would round-trip
        into a value no reader understands."""
        with self.assertRaises(TypeError) as ctx:
            sf.write_csv(("paused",), [{"paused": True}])
        self.assertIn("paused", str(ctx.exception))

    def test_a_comma_and_a_quote_survive_the_round_trip(self):
        rows = [{
            "name": 'Spanish II, "Advanced"',
            "participants": "Riverbend HS;Hillcrest HS",
        }]
        text = sf.write_csv(("name", "participants"), rows)
        self.assertEqual(sf.read_csv(text, ("name", "participants")), rows)

    def test_line_endings_are_newlines_only(self):
        text = sf.write_csv(("a",), [{"a": "1"}])
        self.assertNotIn("\r", text)

    def test_reading_strips_cells_and_skips_blank_rows(self):
        text = "a,b\n 1 , 2 \n\n,\n3,4\n"
        self.assertEqual(
            sf.read_csv(text, ("a", "b")),
            [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}])

    def test_a_bom_is_stripped(self):
        """Excel writes one, and the district edits these files in Excel."""
        text = "﻿" + sf.write_csv(("a",), [{"a": "1"}])
        self.assertEqual(sf.read_csv(text, ("a",)), [{"a": "1"}])

    def test_a_missing_column_is_named(self):
        with self.assertRaises(ValueError) as ctx:
            sf.read_csv("key,name\nx,y\n", sf.CANCELLATION_COLUMNS)
        message = str(ctx.exception)
        self.assertIn("missing", message)
        self.assertIn("class_key", message)
        self.assertIn("date", message)

    def test_an_extra_column_is_named(self):
        with self.assertRaises(ValueError) as ctx:
            sf.read_csv("date,reason,notes\n", sf.NO_SCHOOL_COLUMNS)
        message = str(ctx.exception)
        self.assertIn("unexpected", message)
        self.assertIn("notes", message)

    def test_reordered_columns_are_refused(self):
        with self.assertRaises(ValueError) as ctx:
            sf.read_csv("reason,date,district,until\n", sf.NO_SCHOOL_COLUMNS)
        self.assertIn("out of order", str(ctx.exception))

    def test_an_empty_file_is_refused(self):
        with self.assertRaises(ValueError):
            sf.read_csv("", sf.NO_SCHOOL_COLUMNS)

    def test_a_short_row_names_its_line(self):
        with self.assertRaises(ValueError) as ctx:
            sf.read_csv("date,reason,district,until\n2026-11-26\n",
                        sf.NO_SCHOOL_COLUMNS)
        self.assertIn("row 2", str(ctx.exception))

    # -- district closures (#359) -----------------------------------------

    def test_a_no_school_file_from_before_districts_reads_as_every_district(self):
        rows = sf.read_schedule_csv(
            sf.NO_SCHOOL_FILE, "date,reason\n2026-11-26,Thanksgiving\n")
        self.assertEqual(rows, [{"date": "2026-11-26", "reason": "Thanksgiving",
                                 "district": "", "until": ""}])

    def test_a_hand_typed_row_may_leave_the_district_off(self):
        rows = sf.read_schedule_csv(
            sf.NO_SCHOOL_FILE,
            "date,reason,district\n2027-01-15,Snow day\n2027-01-16,Snow day,Westlake\n")
        self.assertEqual([r["district"] for r in rows], ["", "Westlake"])

    def test_only_the_district_may_be_left_off(self):
        with self.assertRaises(ValueError) as ctx:
            sf.read_schedule_csv(sf.NO_SCHOOL_FILE,
                                 "date,reason,district\n2027-01-15\n")
        self.assertIn("row 2", str(ctx.exception))

    # -- delayed openings (#535) --------------------------------------------

    def test_district_and_until_may_be_left_off(self):
        rows = sf.read_schedule_csv(
            sf.NO_SCHOOL_FILE,
            "date,reason,district,until\n2027-01-15,Snow day\n"
            "2027-01-16,Snow day,Westlake\n2027-01-17,Delay,Westlake,10:00\n")
        self.assertEqual([(r["district"], r["until"]) for r in rows],
                         [("", ""), ("Westlake", ""), ("Westlake", "10:00")])

    def test_only_district_and_until_may_be_left_off(self):
        with self.assertRaises(ValueError) as ctx:
            sf.read_schedule_csv(sf.NO_SCHOOL_FILE,
                                 "date,reason,district,until\n2027-01-15\n")
        self.assertIn("row 2", str(ctx.exception))

    def test_a_file_from_before_delays_reads_as_all_day(self):
        rows = sf.read_schedule_csv(
            sf.NO_SCHOOL_FILE, "date,reason,district\n2027-01-16,Snow,Westlake\n")
        self.assertEqual(rows, [{"date": "2027-01-16", "reason": "Snow",
                                 "district": "Westlake", "until": ""}])


class FingerprintTests(unittest.TestCase):
    def _files(self, **overrides):
        files = {name: f"body of {name}\n" for name in sf.CSV_FILES}
        files.update(overrides)
        return files

    def test_the_same_bodies_hash_the_same_twice(self):
        self.assertEqual(
            sf.schedule_fingerprint(self._files()),
            sf.schedule_fingerprint(self._files()))

    def test_a_changed_body_changes_the_hash(self):
        self.assertNotEqual(
            sf.schedule_fingerprint(self._files()),
            sf.schedule_fingerprint(
                self._files(**{sf.CLASSES_FILE: "something else\n"})))

    def test_the_hash_is_order_sensitive(self):
        """Two files whose bodies are swapped are a different schedule, so
        they must not collide with the original."""
        swapped = self._files(**{
            sf.CLASSES_FILE: f"body of {sf.ROOMS_FILE}\n",
            sf.ROOMS_FILE: f"body of {sf.CLASSES_FILE}\n",
        })
        self.assertNotEqual(
            sf.schedule_fingerprint(self._files()),
            sf.schedule_fingerprint(swapped))

    def test_extra_entries_are_ignored(self):
        """The metadata file carries the fingerprint, so it cannot be part
        of what the fingerprint covers."""
        self.assertEqual(
            sf.schedule_fingerprint(self._files()),
            sf.schedule_fingerprint(
                self._files(**{sf.METADATA_FILE: '{"anything": 1}'})))

    def test_a_missing_file_is_named(self):
        files = self._files()
        del files[sf.ROOMS_FILE]
        with self.assertRaises(KeyError) as ctx:
            sf.schedule_fingerprint(files)
        self.assertIn(sf.ROOMS_FILE, str(ctx.exception))


class ColumnMapTests(unittest.TestCase):
    def test_every_csv_file_has_columns(self):
        self.assertEqual(set(sf.COLUMNS), set(sf.CSV_FILES))

    def test_csv_files_is_sorted(self):
        """The fingerprint hashes in this order, so 'alphabetical' has to
        stay true rather than merely look true."""
        self.assertEqual(sf.CSV_FILES, tuple(sorted(sf.CSV_FILES)))


if __name__ == "__main__":
    unittest.main()
