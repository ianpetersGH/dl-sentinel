"""The external-destination registry and the series columns that point at
it (#291, spec §2 / §9 item 2).

Three things are load-bearing here and each has its own class below:

* **Back-compatibility.** `destination_kind` defaults to `'vmr'`, so every
  series that already exists — and every caller that never heard of these
  columns — keeps producing and reading exactly the VMR class it does
  today. A fresh database and one that predates the columns must end up in
  the same state, which is why the migration path is exercised and not just
  the CREATE TABLE.
* **The delete refusal.** It is the referential integrity the deliberately
  absent soft-delete flag would otherwise provide.
* **The blank alias.** `''` in `vmr_alias` is what stops a direct-external
  class provisioning a conference nobody dials.
"""

import json
import sqlite3
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from fixtures import seed_session
from helpers import FakePexipConfig
from sentinel.db import DB
from sentinel.destinations import (
    KIND_EXTERNAL,
    KIND_VMR,
    MODE_BRIDGED,
    MODE_DIRECT,
    DestinationError,
    classify,
    resolve_series_destination,
)
from sentinel.materialize import Materializer

ZOOM = "12345678901.4321..987654@zoomcrc.com"


class RegistryTests(unittest.TestCase):
    """external_destinations: a named bridge an operator picks rather than
    a CRC string retyped onto every codec by hand."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_a_new_room_is_external_by_default(self):
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        row = self.db.schedule.get_external_destination(dest_id)
        self.assertEqual(row["name"], "OAKMERE SOC 150A")
        self.assertEqual(row["destination"], ZOOM)
        self.assertEqual(row["kind"], KIND_EXTERNAL)

    def test_the_kind_is_stored_not_re_derived(self):
        # A partner SIP bridge classify() does not know about yet is still
        # somebody else's bridge, and saying so has to survive the read.
        dest_id = self.db.schedule.create_external_destination(
            "Partner bridge", "room@example.invalid", kind=KIND_EXTERNAL)
        self.assertEqual(
            self.db.schedule.get_external_destination(dest_id)["kind"], KIND_EXTERNAL)

    def test_a_classify_derived_kind_is_floored_to_external(self):
        """Spec §3 has the API classify a non-Zoom destination with
        classify(), which answers "is there reason to reclassify this" and
        so returns KIND_VMR for a partner bridge — meaning "no reason to
        think otherwise", not "this is a conference on our node". Stored
        verbatim it would put a row claiming to be ours in a table of other
        people's bridges, and Session.is_external reads exactly this value.
        """
        destination = "room101@bridge.partner.edu"
        self.assertEqual(classify(destination), KIND_VMR)   # the trap
        dest_id = self.db.schedule.create_external_destination(
            "Partner Bridge", destination, kind=classify(destination))
        self.assertEqual(
            self.db.schedule.get_external_destination(dest_id)["kind"], KIND_EXTERNAL)

    def test_a_nonsense_kind_is_floored_too(self):
        # Not just 'vmr': the orchestrator asks `kind == KIND_EXTERNAL`, so
        # a typo fails it in precisely the same direction and turns the
        # Pexip-flavoured behaviours back on.
        dest_id = self.db.schedule.create_external_destination(
            "Typo", "room@example.invalid", kind="externl")
        self.assertEqual(
            self.db.schedule.get_external_destination(dest_id)["kind"], KIND_EXTERNAL)

    def test_a_floored_row_resolves_to_an_external_triple(self):
        """The end of the path the review found: a row written the way the
        spec tells PR6 to write it must not hand the orchestrator
        ('room101@bridge.partner.edu', 'vmr', False) — a triple that says
        "ask Pexip about a conference we never provisioned"."""
        destination = "room101@bridge.partner.edu"
        dest_id = self.db.schedule.create_external_destination(
            "Partner Bridge", destination, kind=classify(destination))
        series_id = self.db.schedule.insert_series(
            "SOC 150A", "", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)
        self.assertEqual(
            resolve_series_destination(self.db.schedule.get_series(series_id),
                                       self.db.schedule.list_external_destinations()),
            (destination, KIND_EXTERNAL, False))

    def test_the_list_is_keyed_by_id_for_the_resolver(self):
        first = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        rows = self.db.schedule.list_external_destinations()
        self.assertEqual(set(rows), {first})
        self.assertEqual(rows[first]["name"], "OAKMERE SOC 150A")

    def test_the_list_is_in_name_order_for_the_panel(self):
        """One read serves both callers: the resolver indexes it by id, and
        the rooms panel iterates .values() without re-sorting."""
        self.db.schedule.create_external_destination("zeta", ZOOM)
        self.db.schedule.create_external_destination("Alpha", "a@example.invalid")
        self.db.schedule.create_external_destination("middle", "m@example.invalid")
        names = [r["name"] for r in
                 self.db.schedule.list_external_destinations().values()]
        self.assertEqual(names, ["Alpha", "middle", "zeta"])

    def test_an_empty_registry_reads_as_an_empty_map(self):
        self.assertEqual(self.db.schedule.list_external_destinations(), {})

    def test_lookup_by_name_is_how_an_import_resolves_a_row(self):
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        row = self.db.schedule.get_external_destination_by_name("OAKMERE SOC 150A")
        self.assertEqual(row["id"], dest_id)

    def test_lookup_by_name_ignores_case_and_padding(self):
        # The name arrives from a spreadsheet cell in whatever case and
        # with whatever stray spaces someone typed.
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        self.assertEqual(
            self.db.schedule.get_external_destination_by_name("  oakmere soc 150a ")["id"],
            dest_id)

    def test_an_unknown_name_and_an_unknown_id_read_as_none(self):
        self.assertIsNone(self.db.schedule.get_external_destination_by_name("ghost"))
        self.assertIsNone(self.db.schedule.get_external_destination(404))

    def test_the_name_is_stripped_before_it_is_stored(self):
        # Otherwise ' OAKMERE SOC 150A' and 'OAKMERE SOC 150A' are two rows the
        # UNIQUE index is happy with and an import cannot tell apart.
        dest_id = self.db.schedule.create_external_destination("  OAKMERE SOC 150A  ",
                                                               f"  {ZOOM}  ")
        row = self.db.schedule.get_external_destination(dest_id)
        self.assertEqual(row["name"], "OAKMERE SOC 150A")
        self.assertEqual(row["destination"], ZOOM)

    def test_a_duplicate_name_is_an_operator_facing_refusal(self):
        """Not a raw sqlite 'UNIQUE constraint failed: ...' string: the API
        layer turns this message into the error a technician reads."""
        self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        with self.assertRaises(DestinationError) as caught:
            self.db.schedule.create_external_destination("OAKMERE SOC 150A",
                                                         "other@example.invalid")
        message = str(caught.exception)
        self.assertIn("OAKMERE SOC 150A", message)
        self.assertNotIn("UNIQUE", message)
        self.assertEqual(len(self.db.schedule.list_external_destinations()), 1)

    def test_a_duplicate_differing_only_in_case_is_refused_too(self):
        # The UNIQUE index is case-sensitive and cannot catch this, but an
        # import resolving by name would then get an order-dependent answer.
        self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        with self.assertRaises(DestinationError):
            self.db.schedule.create_external_destination("oakmere soc 150a", ZOOM)

    def test_the_unique_index_is_the_backstop_and_is_translated_too(self):
        """The pre-check and the INSERT are two statements. Within this
        process the lock closes the gap; a second process on the same file
        does not have it, and what comes back must still be readable."""
        self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        with unittest.mock.patch.object(
                self.db.schedule, "get_external_destination_by_name",
                return_value=None):
            with self.assertRaises(DestinationError) as caught:
                self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        self.assertNotIn("UNIQUE", str(caught.exception))

    def test_a_row_needs_a_name_and_something_to_dial(self):
        with self.assertRaises(DestinationError):
            self.db.schedule.create_external_destination("   ", ZOOM)
        with self.assertRaises(DestinationError):
            self.db.schedule.create_external_destination("OAKMERE SOC 150A", "  ")
        self.assertEqual(self.db.schedule.list_external_destinations(), {})


class DeleteRefusalTests(unittest.TestCase):
    """Deletion is refused while an *active* series references the row —
    the referential integrity the missing soft-delete flag would otherwise
    provide, for the price of one SELECT."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A",
                                                                    ZOOM)

    def tearDown(self):
        self.db.close()

    def _external_series(self, name="SOC 150A", mode=MODE_DIRECT):
        return self.db.schedule.insert_series(
            name, "", "09:00", "10:00", "0", "2026-01-01", "2026-06-01",
            json.dumps(["Room A"]), destination_kind=KIND_EXTERNAL,
            external_destination_id=self.dest_id, external_mode=mode)

    def test_an_active_class_blocks_the_delete_and_is_named(self):
        self._external_series()
        with self.assertRaises(DestinationError) as caught:
            self.db.schedule.delete_external_destination(self.dest_id)
        self.assertIn("SOC 150A", str(caught.exception))
        self.assertIn(self.dest_id, self.db.schedule.list_external_destinations())

    def test_a_bridged_class_blocks_it_just_the_same(self):
        # Bridged mode dials the class VMR, but the registry row is still
        # what Pexip is told to dial out to.
        self._external_series(mode=MODE_BRIDGED)
        with self.assertRaises(DestinationError):
            self.db.schedule.delete_external_destination(self.dest_id)

    def test_a_retired_class_does_not_block_it(self):
        """A soft-deleted series keeps its external_destination_id forever,
        so counting those would fill the registry with rows nothing could
        ever remove — the exact failure the absent flag was avoiding."""
        series_id = self._external_series()
        self.db.schedule.deactivate_series(series_id, today="2026-01-01")
        self.db.schedule.delete_external_destination(self.dest_id)
        self.assertEqual(self.db.schedule.list_external_destinations(), {})

    def test_history_survives_the_delete(self):
        """Why refusing on active series alone is sufficient:
        call_sessions.destination froze the string that was dialled, so a
        class that already ran still reads back after its room is gone."""
        series_id = self._external_series()
        seed_session(self.db, 901, ZOOM, "2026-03-02T09:00:00", "active",
                     destination_kind=KIND_EXTERNAL)
        self.db.schedule.deactivate_series(series_id, today="2026-03-03")
        self.db.schedule.delete_external_destination(self.dest_id)
        row = next(r for r in self.db.calls.load_open_sessions() if r["id"] == 901)
        self.assertEqual(row["destination"], ZOOM)

    def test_the_refusal_names_the_first_few_and_counts_the_rest(self):
        for i in range(5):
            self._external_series(name=f"Class {i}")
        with self.assertRaises(DestinationError) as caught:
            self.db.schedule.delete_external_destination(self.dest_id)
        self.assertIn("and 2 more", str(caught.exception))

    def test_a_vmr_class_with_a_stale_id_does_not_block(self):
        # Switching a class back to a VMR leaves the id behind; the
        # resolver keys off destination_kind alone, so it is inert here too.
        self.db.schedule.insert_series(
            "Algebra", "60001", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            external_destination_id=self.dest_id)
        self.assertEqual(
            self.db.schedule.series_using_external_destination(self.dest_id), [])
        self.db.schedule.delete_external_destination(self.dest_id)
        self.assertEqual(self.db.schedule.list_external_destinations(), {})

    def test_series_using_it_can_be_asked_to_include_retired_rows(self):
        series_id = self._external_series()
        self.db.schedule.deactivate_series(series_id, today="2026-01-01")
        self.assertEqual(
            self.db.schedule.series_using_external_destination(self.dest_id), [])
        self.assertEqual(len(self.db.schedule.series_using_external_destination(
            self.dest_id, include_inactive=True)), 1)

    def test_deleting_a_room_nothing_uses_just_works(self):
        self.db.schedule.delete_external_destination(self.dest_id)
        self.assertEqual(self.db.schedule.list_external_destinations(), {})


class SeriesDestinationColumnTests(unittest.TestCase):
    """The three series columns, and the back-compatibility that lets every
    existing caller keep working untouched (spec §8 trap 6)."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def _old_style_series(self):
        """Exactly the call CSV import, DL Junction import, the copy path,
        web.py and some 25 tests make today — positional, no new fields."""
        return self.db.schedule.insert_series(
            "Algebra", "60001", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]))

    def test_an_old_style_call_still_makes_an_ordinary_vmr_class(self):
        row = self.db.schedule.get_series(self._old_style_series())
        self.assertEqual(row["destination_kind"], KIND_VMR)
        self.assertIsNone(row["external_destination_id"])
        self.assertIsNone(row["external_mode"])
        self.assertEqual(resolve_series_destination(row, {}),
                         ("60001", KIND_VMR, True))

    def test_the_new_fields_are_keyword_only(self):
        """Passing one positionally must be a TypeError, not a silent
        misassignment: this signature already carries eight positional
        parameters, and the next author to append one at the end would
        break CSV, Junction, copy and web all at once."""
        with self.assertRaises(TypeError):
            self.db.schedule.insert_series(
                "Algebra", "", "09:00", "10:00", "0", "2026-01-01",
                "2026-06-01", json.dumps(["Room A"]), True, None, None,
                KIND_EXTERNAL)

    def test_an_external_series_stores_all_three_fields(self):
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        series_id = self.db.schedule.insert_series(
            "SOC 150A", "", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)
        row = self.db.schedule.get_series(series_id)
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(row["external_destination_id"], dest_id)
        self.assertEqual(row["external_mode"], MODE_DIRECT)
        self.assertEqual(row["vmr_alias"], "")
        self.assertEqual(
            resolve_series_destination(
                row, self.db.schedule.list_external_destinations()),
            (ZOOM, KIND_EXTERNAL, False))

    def test_an_ordinary_edit_does_not_erase_the_destination(self):
        """The schedule form as it stands passes every field it knows and
        none of these, so defaulting them would quietly turn an OAKMERE class
        back into a VMR class that provisions a conference nobody dials."""
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        series_id = self.db.schedule.insert_series(
            "SOC 150A", "", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)
        self.db.schedule.update_series(series_id, "SOC 150A", "", "10:15", "11:15",
                                       "0", "2026-01-01", "2026-06-01",
                                       json.dumps(["Room A"]), today="2026-01-01")
        row = self.db.schedule.get_series(series_id)
        self.assertEqual(row["start_time"], "10:15")
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(row["external_destination_id"], dest_id)
        self.assertEqual(row["external_mode"], MODE_DIRECT)

    def test_an_edit_can_move_a_class_onto_an_external_room(self):
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        series_id = self._old_style_series()
        self.db.schedule.update_series(series_id, "Algebra", "", "09:00", "10:00",
                                       "0", "2026-01-01", "2026-06-01",
                                       json.dumps(["Room A"]), today="2026-01-01",
                                       destination_kind=KIND_EXTERNAL,
                                       external_destination_id=dest_id,
                                       external_mode=MODE_BRIDGED)
        row = self.db.schedule.get_series(series_id)
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(row["external_destination_id"], dest_id)
        self.assertEqual(row["external_mode"], MODE_BRIDGED)

    def test_an_edit_can_move_a_class_back_onto_a_vmr(self):
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        series_id = self.db.schedule.insert_series(
            "SOC 150A", "", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)
        self.db.schedule.update_series(series_id, "SOC 150A", "60001", "09:00",
                                       "10:00", "0", "2026-01-01", "2026-06-01",
                                       json.dumps(["Room A"]), today="2026-01-01",
                                       destination_kind=KIND_VMR,
                                       external_destination_id=None,
                                       external_mode=None)
        row = self.db.schedule.get_series(series_id)
        self.assertEqual(resolve_series_destination(row, {}),
                         ("60001", KIND_VMR, True))

    def test_list_series_carries_the_columns(self):
        # The board and the materializer read series through list_series,
        # so the columns have to arrive there and not only via get_series.
        self._old_style_series()
        row = self.db.schedule.list_series()[0]
        self.assertEqual(row["destination_kind"], KIND_VMR)
        self.assertIn("external_destination_id", row)
        self.assertIn("external_mode", row)


class SeriesColumnMigrationTests(unittest.TestCase):
    """A deployed sentinel_history.db keeps its original series schema
    forever unless it is altered explicitly, so the migration path is what
    actually runs on the live node — a fresh database proves nothing about
    it. Both must end up in the same state."""

    def _old_shape(self, path):
        """A series table from before the destination columns existed,
        holding a class that has been on the calendar for months."""
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE series (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL, vmr_alias TEXT NOT NULL, "
            "start_time TEXT NOT NULL, end_time TEXT NOT NULL, "
            "days_of_week TEXT NOT NULL, start_date TEXT NOT NULL, "
            "end_date TEXT NOT NULL, participants TEXT NOT NULL, "
            "active INTEGER NOT NULL DEFAULT 1)")
        conn.execute(
            "INSERT INTO series (name, vmr_alias, start_time, end_time, "
            "days_of_week, start_date, end_date, participants) "
            "VALUES ('Old Class', '12345', '09:00', '10:00', '0', "
            "'2026-01-01', '2026-06-01', '[\"Room A\"]')")
        conn.commit()
        conn.close()

    def test_an_existing_class_comes_up_as_the_vmr_class_it_was(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._old_shape(path)
            db = DB(path)
            try:
                row = db.schedule.get_series(1)
                self.assertEqual(row["destination_kind"], KIND_VMR)
                self.assertIsNone(row["external_destination_id"])
                self.assertIsNone(row["external_mode"])
                self.assertEqual(resolve_series_destination(row, {}),
                                 ("12345", KIND_VMR, True))
            finally:
                db.close()

    def test_a_migrated_database_can_hold_an_external_class(self):
        # The registry table arrives through CREATE TABLE IF NOT EXISTS and
        # the columns through ALTER, so this is the pair working together.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._old_shape(path)
            db = DB(path)
            try:
                dest_id = db.schedule.create_external_destination("OAKMERE SOC 150A",
                                                                  ZOOM)
                series_id = db.schedule.insert_series(
                    "SOC 150A", "", "11:00", "12:00", "0", "2026-01-01",
                    "2026-06-01", json.dumps(["Room B"]),
                    destination_kind=KIND_EXTERNAL,
                    external_destination_id=dest_id,
                    external_mode=MODE_DIRECT)
                self.assertEqual(
                    resolve_series_destination(
                        db.schedule.get_series(series_id),
                        db.schedule.list_external_destinations()),
                    (ZOOM, KIND_EXTERNAL, False))
            finally:
                db.close()

    def test_reopening_a_migrated_database_is_a_no_op(self):
        # _migrate runs on every open; a second pass must not fail on the
        # columns the first one added.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            self._old_shape(path)
            DB(path).close()
            db = DB(path)
            try:
                self.assertEqual(db.schedule.get_series(1)["destination_kind"],
                                 KIND_VMR)
            finally:
                db.close()


class BlankAliasSkipTests(unittest.TestCase):
    """Spec §8 trap 5, pinned.

    `Materializer.sync_vmrs` already skips a series whose vmr_alias is
    blank, which is the whole reason `''` is the right thing to store for a
    direct-external class. This test exists to guard against a
    well-intentioned future refactor "fixing" that blank check — from the
    assertion alone it looks like an accident of the loop rather than the
    behaviour a whole feature rests on. If it starts failing, the fix is
    not to delete it: something has begun provisioning a Pexip conference
    for every Zoom-hosted class in the district.
    """

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.log = []

    def tearDown(self):
        self.db.close()

    def _sync(self):
        pexip = FakePexipConfig()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        return pexip

    def test_a_direct_external_class_provisions_no_vmr(self):
        dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A", ZOOM)
        self.db.schedule.insert_series(
            "SOC 150A", "", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)
        self.assertEqual(self._sync().created, [])

    def test_an_ordinary_class_alongside_it_is_still_provisioned(self):
        # The skip must be about the blank alias, not about there being an
        # external class in the list at all.
        self.db.schedule.insert_series(
            "SOC 150A", "", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_mode=MODE_DIRECT)
        self.db.schedule.insert_series(
            "Algebra", "60001", "11:00", "12:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room B"]))
        self.assertEqual(self._sync().created, [("Algebra", ["60001"])])

    def test_a_whitespace_only_alias_is_skipped_too(self):
        # `.strip()` in the loop is part of the same guard: a form that
        # posts a space would otherwise ask Pexip to create '' as an alias.
        self.db.schedule.insert_series(
            "SOC 150A", "   ", "09:00", "10:00", "0", "2026-01-01",
            "2026-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL, external_mode=MODE_DIRECT)
        self.assertEqual(self._sync().created, [])


if __name__ == "__main__":
    unittest.main()
