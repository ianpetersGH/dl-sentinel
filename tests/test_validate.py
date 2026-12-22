"""sentinel/validate.py: the field checks the API and the importers share."""

import unittest

from sentinel import validate


class FieldCheckTests(unittest.TestCase):

    def test_a_date_is_normalised_or_refused_naming_the_field(self):
        self.assertEqual(validate.parse_date("2026-1-5"), "2026-01-05")
        self.assertEqual(validate.to_date("2026-11-03").weekday(), 1)
        for bad in ("2026-02-30", "11/03/2026", "", None):
            with self.assertRaisesRegex(ValueError,
                                        "^start_date must be a real date"):
                validate.parse_date(bad, "start_date")

    def test_a_time_is_normalised_to_hh_mm(self):
        self.assertEqual(validate.parse_time("9:05", "start_time"), "09:05")
        with self.assertRaisesRegex(ValueError, "^end_time must be a time"):
            validate.parse_time("25:00", "end_time")

    def test_days_accept_a_string_or_a_list_and_come_back_sorted(self):
        self.assertEqual(validate.parse_days("4, 0,4"), "0,4")
        self.assertEqual(validate.parse_days([2, "1"]), "1,2")
        for bad, message in ((7, "must be a list"), ("x", "non-number"),
                             ("7", "0 \\(Mon\\) to 6"), (",", "at least one")):
            with self.assertRaisesRegex(ValueError, message):
                validate.parse_days(bad)

    def test_flags_and_yes_no_cells(self):
        self.assertIs(validate.parse_flag(None, "paused", default=False), False)
        with self.assertRaisesRegex(ValueError, "paused must be true or false"):
            validate.parse_flag("yes", "paused")
        self.assertIs(validate.parse_yes_no(" Y ", "paused", default=False),
                      True)
        self.assertIs(validate.parse_yes_no("", "paused", default=False), False)
        with self.assertRaisesRegex(ValueError, r"\(blank means no\)"):
            validate.parse_yes_no("maybe", "paused", default=False)

    def test_alias_pin_and_length(self):
        self.assertEqual(validate.parse_alias("60020"), "60020")
        with self.assertRaisesRegex(ValueError, "alias must be numeric"):
            validate.parse_alias("60a20")
        self.assertIsNone(validate.parse_pin("  "))
        self.assertEqual(validate.parse_pin(1234), "1234")
        for bad in ("12", "12ab", True):
            with self.assertRaises(ValueError):
                validate.parse_pin(bad)
        with self.assertRaisesRegex(ValueError, r"name is too long \(max 3"):
            validate.bounded("abcd", "name", 3)


class CellTests(unittest.TestCase):

    def test_a_cell_returns_its_normal_form_or_a_row_error(self):
        errors = []
        row = {"start_date": " 2026-9-1 ", "end_date": "nope", "name": ""}
        self.assertEqual(validate.cell(row, "start_date", 2, errors,
                                       validate.parse_date), "2026-09-01")
        self.assertIsNone(validate.cell(row, "end_date", 2, errors,
                                        validate.parse_date))
        self.assertIsNone(validate.cell(row, "name", 2, errors))
        self.assertIsNone(validate.cell(row, "note", 2, errors,
                                        required=False))
        self.assertEqual(errors, [
            "row 2: end_date must be a real date in YYYY-MM-DD form.",
            "row 2: missing required field: name"])

    def test_message_replaces_the_checks_wording(self):
        errors = []
        validate.cell({"days_of_week": "8"}, "days_of_week", 3, errors,
                      validate.parse_days, message=validate.DAYS_CELL_MESSAGE)
        self.assertEqual(errors, [f"row 3: {validate.DAYS_CELL_MESSAGE}"])

    def test_a_refused_yes_no_cell_reads_as_its_default(self):
        errors = []
        self.assertIs(validate.yes_no_cell({"paused": "?"}, "paused", 4,
                                           errors, default=False), False)
        self.assertEqual(errors, [
            "row 4: paused must be yes or no (blank means no)."])


if __name__ == "__main__":
    unittest.main()
