"""Planning and applying the golden schedule (#312 P3).

The specification test is `NoOpTests`: a database populated by hand and a
file set describing the same state must plan to nothing. Everything else
here is one deviation from that baseline at a time — one field changed, one
row added, one row removed, one guard tripped — because that is how the
apply is used and the only way to be sure a diff shows real changes rather
than phantom ones.

Files are built through `schedule_files.write_csv` rather than imported
from `schedule_export`, so this module tests the applier against the
*format* and not against whatever the exporter happens to emit.
"""

import json
import unittest
from pathlib import Path

from sentinel import schedule_apply as apply_mod
from sentinel import schedule_files as sf
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL, MODE_BRIDGED, MODE_DIRECT

from fixtures import TIMEZONE, make_config

TODAY = "2026-09-04"


def class_row(key="algebra-2", name="Algebra 2", vmr_alias="60001",
              destination="", external_mode="", start_time="09:00",
              end_time="09:45", days_of_week="0,1,2,3,4",
              start_date="2026-09-01", end_date="2027-06-01",
              participants="Room A;Room B", auto_reconnect="yes",
              paused="no", host_view=""):
    return dict(locals())


def room_row(name="Algebra 2", alias="60001", pin="", host_view="",
             guest_view="", managed_by_sentinel="yes"):
    return dict(locals())


def build_files(classes=(), rooms=(), outside=(), no_school=(),
                cancellations=(), omit=()):
    files = {
        sf.CLASSES_FILE: sf.write_csv(sf.CLASS_COLUMNS, list(classes)),
        sf.ROOMS_FILE: sf.write_csv(sf.ROOM_COLUMNS, list(rooms)),
        sf.OUTSIDE_FILE: sf.write_csv(sf.OUTSIDE_COLUMNS, list(outside)),
        sf.NO_SCHOOL_FILE: sf.write_csv(sf.NO_SCHOOL_COLUMNS,
                                        list(no_school)),
        sf.CANCELLATIONS_FILE: sf.write_csv(sf.CANCELLATION_COLUMNS,
                                            list(cancellations)),
    }
    for filename in omit:
        del files[filename]
    return files


class ApplyTestCase(unittest.TestCase):
    """A database holding one VMR class, its room, and one outside room."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(switch=True, timezone=TIMEZONE)
        self.dest_id = self.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901@zoomcrc.com")
        self.vmr_id = self.db.schedule.insert_vmr("Algebra 2", "60001")
        self.series_id = self.db.schedule.insert_series(
            "Algebra 2", "60001", "09:00", "09:45", "0,1,2,3,4",
            "2026-09-01", "2027-06-01", json.dumps(["Room A", "Room B"]))
        self.db.schedule.set_series_source_key(self.series_id, "algebra-2")

    def tearDown(self):
        self.db.close()

    def baseline(self, **overrides):
        """The file set that describes setUp's database exactly."""
        kwargs = {
            "classes": [class_row()],
            "rooms": [room_row()],
            "outside": [{"name": "OAKMERE SOC 150A",
                         "destination": "12345678901@zoomcrc.com"}],
        }
        kwargs.update(overrides)
        return build_files(**kwargs)

    def plan(self, files):
        return apply_mod.plan_apply(self.db, self.config, files, TODAY)


class NoOpTests(ApplyTestCase):
    def test_an_older_room_export_is_still_a_no_op(self):
        files = self.baseline()
        columns = ("name", "alias", "pin", "host_view", "guest_view",
                   "lifecycle", "managed_by_sentinel")
        files[sf.ROOMS_FILE] = sf.write_csv(
            columns, [{**room_row(), "lifecycle": "always_on"}])
        plan = self.plan(files)
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.is_noop(), apply_mod.render_plan(plan))

    def test_files_describing_the_database_plan_nothing(self):
        plan = self.plan(self.baseline())
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.is_noop(), apply_mod.render_plan(plan))
        self.assertEqual(plan.classes["unchanged"], 1)
        self.assertEqual(plan.rooms["unchanged"], 1)
        self.assertEqual(plan.outside["unchanged"], 1)

    def test_no_school_days_and_cancellations_round_trip(self):
        self.db.schedule.add_exception_day("2026-11-26", "Thanksgiving")
        self.db.schedule.add_cancellation(self.series_id, "2026-10-13", "Field trip")
        plan = self.plan(self.baseline(
            no_school=[{"date": "2026-11-26", "reason": "Thanksgiving"}],
            cancellations=[{"class_key": "algebra-2", "date": "2026-10-13",
                            "reason": "Field trip"}]))
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.is_noop(), apply_mod.render_plan(plan))

    def test_applying_a_no_op_plan_changes_nothing(self):
        plan = self.plan(self.baseline())
        before = self.db.schedule.list_series(include_inactive=True)
        summary = apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(summary["classes"]["unchanged"], 1)
        self.assertEqual(self.db.schedule.list_series(include_inactive=True), before)

    def test_a_blank_optional_column_still_round_trips(self):
        """host_view NULL in the database is '' in the file, not a change."""
        self.assertIsNone(self.db.schedule.get_series(self.series_id)["host_view"])
        plan = self.plan(self.baseline(classes=[class_row(host_view="")]))
        self.assertTrue(plan.is_noop(), apply_mod.render_plan(plan))


class ClassPlanTests(ApplyTestCase):
    def test_a_changed_field_is_an_update_naming_it(self):
        plan = self.plan(self.baseline(
            classes=[class_row(start_time="09:15")]))
        self.assertEqual(plan.errors, [])
        self.assertEqual(len(plan.classes["update"]), 1)
        entry = plan.classes["update"][0]
        self.assertEqual(entry["label"], "Algebra 2 [algebra-2]")
        self.assertEqual(entry["changes"], ["start_time: '09:00' -> '09:15'"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(self.db.schedule.get_series(self.series_id)["start_time"],
                         "09:15")

    def test_a_new_row_creates_and_a_missing_row_retires(self):
        plan = self.plan(self.baseline(classes=[
            class_row(key="spanish-ii", name="Spanish II", vmr_alias="60002",
                      start_time="10:00", end_time="10:45",
                      participants="Room A")]))
        self.assertEqual(plan.errors, [])
        self.assertEqual([e["key"] for e in plan.classes["create"]],
                         ["spanish-ii"])
        self.assertEqual([e["name"] for e in plan.classes["retire"]],
                         ["Algebra 2"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertFalse(self.db.schedule.get_series(self.series_id)["active"])
        live = self.db.schedule.list_series()
        self.assertEqual([s["name"] for s in live], ["Spanish II"])
        self.assertEqual(live[0]["source_key"], "spanish-ii")

    def test_a_blank_key_is_assigned_one_avoiding_collisions(self):
        plan = self.plan(self.baseline(classes=[
            class_row(),
            class_row(key="", name="Algebra 2", vmr_alias="60002",
                      start_time="11:00", end_time="11:45",
                      participants="Room A")]))
        self.assertEqual(plan.errors, [])
        self.assertEqual([e["key"] for e in plan.classes["create"]],
                         ["algebra-2-2"])

    def test_a_key_matching_a_retired_series_reactivates_it(self):
        self.db.schedule.deactivate_series(self.series_id, TODAY)
        plan = self.plan(self.baseline(
            classes=[class_row(end_time="09:50")]))
        self.assertEqual(plan.errors, [])
        self.assertEqual(len(plan.classes["reactivate"]), 1)
        self.assertEqual(plan.classes["reactivate"][0]["changes"],
                         ["end_time: '09:45' -> '09:50'"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        row = self.db.schedule.get_series(self.series_id)
        self.assertTrue(row["active"])
        self.assertIsNone(row["deactivated_at"])
        self.assertEqual(row["end_time"], "09:50")

    def test_an_active_series_with_no_key_at_all_is_retired(self):
        stray = self.db.schedule.insert_series(
            "Hand added", "60009", "13:00", "13:45", "0", "2026-09-01",
            "2027-06-01", json.dumps(["Room A"]))
        plan = self.plan(self.baseline())
        self.assertEqual([e["series_id"] for e in plan.classes["retire"]],
                         [stray])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertFalse(self.db.schedule.get_series(stray)["active"])

    def test_paused_and_auto_reconnect_round_trip_as_words(self):
        plan = self.plan(self.baseline(
            classes=[class_row(paused="yes", auto_reconnect="no")]))
        self.assertEqual(sorted(plan.classes["update"][0]["changes"]),
                         ["auto_reconnect: True -> False",
                          "paused: False -> True"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        row = self.db.schedule.get_series(self.series_id)
        self.assertEqual((row["paused"], row["auto_reconnect"]), (1, 0))

    def test_participant_order_is_part_of_the_class(self):
        plan = self.plan(self.baseline(
            classes=[class_row(participants="Room B;Room A")]))
        self.assertEqual(
            plan.classes["update"][0]["changes"],
            ["participants: ['Room A', 'Room B'] -> ['Room B', 'Room A']"])


class ClassValidationTests(ApplyTestCase):
    def assert_error(self, files, needle):
        plan = self.plan(files)
        self.assertTrue(any(needle in e for e in plan.errors), plan.errors)
        self.assertFalse(plan.is_noop())
        return plan

    def test_duplicate_keys_are_refused(self):
        self.assert_error(
            self.baseline(classes=[class_row(),
                                   class_row(vmr_alias="60002",
                                             start_time="11:00",
                                             end_time="11:45")]),
            "key 'algebra-2' is already used by row 1")

    def test_an_unknown_room_names_the_nearest_match(self):
        self.assert_error(self.baseline(classes=[class_row(
            participants="Room A;Room C")]),
            "unknown room: 'Room C'. Did you mean 'Room B'?")

    def test_an_unknown_destination_points_at_the_outside_file(self):
        self.assert_error(
            self.baseline(classes=[class_row(vmr_alias="",
                                             destination="OAKMERE SOC 202")]),
            "It must name a row in outside_destinations.csv")

    def test_a_key_that_is_not_a_slug_is_refused(self):
        self.assert_error(self.baseline(classes=[class_row(key="Algebra 2")]),
                          "key must be lowercase letters")

    def test_an_inverted_window_is_refused(self):
        self.assert_error(self.baseline(classes=[class_row(end_time="08:00")]),
                          "end_time must be after start_time")

    def test_a_direct_external_class_may_not_carry_an_alias(self):
        self.assert_error(
            self.baseline(classes=[class_row(destination="OAKMERE SOC 150A",
                                             external_mode=MODE_DIRECT)]),
            "leave vmr_alias blank")

    def test_two_file_rows_on_one_bridge_at_one_time_collide(self):
        self.assert_error(self.baseline(classes=[
            class_row(key="one", name="One", vmr_alias="",
                      destination="OAKMERE SOC 150A", participants="Room A"),
            class_row(key="two", name="Two", vmr_alias="",
                      destination="OAKMERE SOC 150A", participants="Room B")]),
            "External room OAKMERE SOC 150A is already used by series 'One'")

    def test_a_live_class_blocks_the_whole_apply(self):
        self.db.schedule.add_occurrence(self.series_id, "2026-09-08", status="active")
        plan = self.assert_error(
            self.baseline(classes=[class_row(start_time="09:15")]),
            "has an occurrence on 2026-09-08 that is active")
        before = self.db.schedule.get_series(self.series_id)
        with self.assertRaises(apply_mod.ApplyError):
            apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(self.db.schedule.get_series(self.series_id), before)

    def test_a_live_class_cannot_be_retired_by_absence_either(self):
        self.db.schedule.add_occurrence(self.series_id, "2026-09-08", status="starting")
        plan = self.assert_error(self.baseline(classes=[], rooms=[]),
                                 "that is starting")
        self.assertEqual(plan.classes["retire"], [])

    def test_a_live_class_does_not_block_an_apply_that_leaves_it_alone(self):
        self.db.schedule.add_occurrence(self.series_id, "2026-09-08", status="active")
        plan = self.plan(self.baseline(
            no_school=[{"date": "2026-12-24", "reason": "Winter break"}]))
        self.assertEqual(plan.errors, [])
        self.assertEqual(len(plan.no_school["add"]), 1)

    def test_the_hand_typed_mistakes_each_get_their_own_sentence(self):
        """One pass over a file names every problem in it, not the first.

        These arrive hand-typed in Excel, so the realistic file has three
        mistakes in it and the operator wants all three at once.
        """
        plan = self.plan(self.baseline(classes=[
            class_row(key="a", name="X" * 200, days_of_week=""),
            class_row(key="b", days_of_week="9", participants="",
                      auto_reconnect="maybe", paused="perhaps"),
            class_row(key="c", start_date="2027-01-01",
                      end_date="2026-01-01"),
            class_row(key="d", start_date="")]))
        joined = "\n".join(plan.errors)
        for needle in ("row 1: name is too long",
                       "row 1: missing required field: days_of_week",
                       "row 2: days_of_week must be 0 (Mon) to 6 (Sun)",
                       "row 2: auto_reconnect must be yes or no",
                       "row 2: paused must be yes or no (blank means no).",
                       "row 3: end_date must not be before start_date",
                       "row 4: missing required field: start_date"):
            self.assertIn(needle, joined)

    def test_a_class_with_no_rooms_is_refused(self):
        self.assert_error(self.baseline(classes=[class_row(participants="")]),
                          "participants must name at least one room")

    def test_blank_flag_cells_take_their_documented_defaults(self):
        plan = self.plan(self.baseline(
            classes=[class_row(auto_reconnect="", paused="")],
            rooms=[room_row(managed_by_sentinel="")]))
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.is_noop(), apply_mod.render_plan(plan))

    def test_a_failed_occurrence_from_the_past_does_not_block(self):
        """`failed` is durable, so an old one is not a class on air."""
        self.db.schedule.add_occurrence(self.series_id, "2026-03-02", status="failed")
        plan = self.plan(self.baseline(
            classes=[class_row(start_time="09:15")]))
        self.assertEqual(plan.errors, [])


class BridgedClassTests(ApplyTestCase):
    def test_an_alias_named_in_the_file_is_adopted(self):
        files = self.baseline(
            classes=[class_row(key="oakmere", name="OAKMERE Sociology",
                               vmr_alias="60005",
                               destination="OAKMERE SOC 150A",
                               external_mode=MODE_BRIDGED,
                               participants="Room A")],
            rooms=[room_row(name="OAKMERE Sociology", alias="60005")])
        plan = self.plan(files)
        self.assertEqual(plan.errors, [])
        self.assertIsNone(plan.classes["create"][0]["allocated_alias"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        row = self.db.schedule.list_series()[0]
        self.assertEqual(row["vmr_alias"], "60005")
        self.assertEqual(row["external_mode"], MODE_BRIDGED)
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(row["external_destination_id"], self.dest_id)
        # The room was declared in rooms.csv, so the claim adopted the row
        # created a step earlier rather than inserting a second one.
        self.assertEqual([v["alias"] for v in self.db.schedule.list_vmrs()], ["60005"])
        self.assertEqual(len(self.db.schedule.list_vmrs(include_retired=True)), 2)

    def test_a_blank_alias_is_allocated_from_the_import_band(self):
        plan = self.plan(self.baseline(
            classes=[class_row(key="oakmere", name="OAKMERE Sociology",
                               vmr_alias="", destination="OAKMERE SOC 150A",
                               external_mode=MODE_BRIDGED,
                               participants="Room A")]))
        self.assertEqual(plan.errors, [])
        allocated = plan.classes["create"][0]["allocated_alias"]
        self.assertEqual(allocated, "700000")
        self.assertTrue(any(allocated in note for note in plan.notes))
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(self.db.schedule.get_vmr_by_alias(allocated)["name"],
                         "OAKMERE Sociology")

    def test_an_allocated_alias_claimed_in_between_refuses_the_apply(self):
        plan = self.plan(self.baseline(
            classes=[class_row(key="oakmere", name="OAKMERE Sociology",
                               vmr_alias="", destination="OAKMERE SOC 150A",
                               external_mode=MODE_BRIDGED,
                               participants="Room A")]))
        self.db.schedule.insert_vmr("Somebody else", "700000")
        with self.assertRaises(apply_mod.ApplyError) as caught:
            apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertIn("700000", str(caught.exception))

    def test_a_blank_alias_keeps_the_conference_the_class_already_has(self):
        bridged = self.db.schedule.insert_series(
            "OAKMERE Sociology", "700000", "10:00", "10:45", "0",
            "2026-09-01", "2027-06-01", json.dumps(["Room A"]),
            destination_kind=KIND_EXTERNAL,
            external_destination_id=self.dest_id,
            external_mode=MODE_BRIDGED)
        self.db.schedule.set_series_source_key(bridged, "oakmere")
        self.db.schedule.insert_vmr("OAKMERE Sociology", "700000")
        plan = self.plan(self.baseline(
            classes=[class_row(),
                     class_row(key="oakmere", name="OAKMERE Sociology",
                               vmr_alias="", destination="OAKMERE SOC 150A",
                               external_mode=MODE_BRIDGED,
                               start_time="10:00", end_time="10:45",
                               days_of_week="0", participants="Room A")],
            rooms=[room_row(), room_row(name="OAKMERE Sociology",
                                        alias="700000")]))
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.is_noop(), apply_mod.render_plan(plan))


class RoomTests(ApplyTestCase):
    def test_create_update_and_retire(self):
        plan = self.plan(self.baseline(
            classes=[class_row(vmr_alias="60002")],
            rooms=[room_row(name="Algebra 2 (Riverbend)", alias="60002",
                            pin="1234")]))
        self.assertEqual(plan.errors, [])
        self.assertEqual([e["alias"] for e in plan.rooms["create"]], ["60002"])
        self.assertEqual([e["alias"] for e in plan.rooms["retire"]], ["60001"])
        self.assertTrue(any("delete the conference" in n for n in plan.notes))
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertFalse(self.db.schedule.get_vmr(self.vmr_id)["active"])
        created = self.db.schedule.get_vmr_by_alias("60002")
        self.assertEqual((created["name"], created["pin"], created["active"]),
                         ("Algebra 2 (Riverbend)", "1234", 1))
        # Never provisioned from here: the materializer does that on the
        # next service start.
        self.assertEqual(created["provision_state"], "pending")

    def test_an_edited_name_is_an_update(self):
        plan = self.plan(self.baseline(
            rooms=[room_row(name="Algebra 2 (Riverbend)")]))
        self.assertEqual(plan.rooms["update"][0]["changes"],
                         ["name: 'Algebra 2' -> 'Algebra 2 (Riverbend)'"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(self.db.schedule.get_vmr(self.vmr_id)["name"],
                         "Algebra 2 (Riverbend)")

    def test_retiring_a_room_a_class_still_dials_is_refused(self):
        plan = self.plan(self.baseline(rooms=[]))
        self.assertTrue(any("still holds a class on it: Algebra 2" in e
                            for e in plan.errors), plan.errors)
        with self.assertRaises(apply_mod.ApplyError):
            apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertTrue(self.db.schedule.get_vmr(self.vmr_id)["active"])

    def test_a_retired_alias_cannot_be_reused(self):
        self.db.schedule.retire_vmr(self.vmr_id)
        plan = self.plan(self.baseline(
            rooms=[room_row(name="Something else")]))
        self.assertTrue(any("was used by a retired room" in e
                            for e in plan.errors), plan.errors)

    def test_managed_by_sentinel_is_not_editable(self):
        plan = self.plan(self.baseline(
            rooms=[room_row(managed_by_sentinel="no")]))
        self.assertTrue(any("managed_by_sentinel cannot be changed" in e
                            for e in plan.errors), plan.errors)

    def test_a_repeated_alias_and_a_nameless_room_are_refused(self):
        plan = self.plan(self.baseline(rooms=[
            room_row(), room_row(name="Second claim"),
            room_row(name="", alias="60006")]))
        joined = "\n".join(plan.errors)
        self.assertIn("row 2: alias 60001 appears more than once.", joined)
        self.assertIn("row 3: missing required field: name", joined)

    def test_a_class_alias_with_no_room_row_is_allowed(self):
        plan = self.plan(self.baseline(
            classes=[class_row(),
                     class_row(key="art", name="Art", vmr_alias="60007",
                               start_time="12:00", end_time="12:45",
                               participants="Room A")]))
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.rooms["retire"], [])


class OutsideDestinationTests(ApplyTestCase):
    def test_a_new_room_is_created_and_a_class_may_name_it(self):
        plan = self.plan(self.baseline(
            classes=[class_row(key="oakmere", name="OAKMERE Art", vmr_alias="",
                               destination="OAKMERE ART 110",
                               participants="Room A")],
            rooms=[],
            outside=[{"name": "OAKMERE ART 110",
                      "destination": "98765432109@zoomcrc.com"}]))
        self.assertEqual(plan.errors, [])
        self.assertEqual([e["name"] for e in plan.outside["create"]],
                         ["OAKMERE ART 110"])
        self.assertEqual([e["name"] for e in plan.outside["remove"]],
                         ["OAKMERE SOC 150A"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        registry = self.db.schedule.list_external_destinations()
        self.assertEqual([r["name"] for r in registry.values()],
                         ["OAKMERE ART 110"])
        series = self.db.schedule.list_series()[0]
        self.assertEqual(series["external_destination_id"],
                         next(iter(registry)))
        self.assertEqual(series["external_mode"], MODE_DIRECT)
        self.assertEqual(series["vmr_alias"], "")

    def test_a_repointed_room_keeps_its_name_and_its_classes(self):
        plan = self.plan(self.baseline(
            outside=[{"name": "oakmere soc 150A",
                      "destination": "22222222222@zoomcrc.com"}]))
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.outside["update"][0]["changes"],
                         ["destination: '12345678901@zoomcrc.com' -> "
                          "'22222222222@zoomcrc.com'"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        row = self.db.schedule.get_external_destination(self.dest_id)
        self.assertEqual((row["name"], row["destination"]),
                         ("OAKMERE SOC 150A", "22222222222@zoomcrc.com"))

    def test_removing_a_room_a_class_still_names_is_refused(self):
        """The refusal lands on the class, which is the useful half.

        A class can only name a room the file still carries, so dropping a
        room out from under one is an unknown-room error on the class row
        rather than a second guard on the removal.
        """
        plan = self.plan(self.baseline(
            classes=[class_row(key="oakmere", name="OAKMERE Sociology",
                               vmr_alias="", destination="OAKMERE SOC 150A",
                               participants="Room A")],
            rooms=[], outside=[]))
        self.assertTrue(any("unknown external room: 'OAKMERE SOC 150A'" in e
                            for e in plan.errors), plan.errors)
        with self.assertRaises(apply_mod.ApplyError):
            apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertIsNotNone(
            self.db.schedule.get_external_destination(self.dest_id))

    def test_a_duplicate_name_is_refused(self):
        plan = self.plan(self.baseline(outside=[
            {"name": "OAKMERE SOC 150A", "destination": "1@zoomcrc.com"},
            {"name": "OAKMERE SOC 150A", "destination": "2@zoomcrc.com"}]))
        self.assertTrue(any("appears more than once" in e
                            for e in plan.errors), plan.errors)

    def test_a_room_with_nothing_to_dial_is_refused(self):
        plan = self.plan(self.baseline(outside=[
            {"name": "OAKMERE SOC 150A", "destination": ""}]))
        self.assertTrue(any("needs something to dial" in e
                            for e in plan.errors), plan.errors)


class NoSchoolDayTests(ApplyTestCase):
    def test_add_remove_and_reword(self):
        self.db.schedule.add_exception_day("2026-11-26", "Thanksgving")
        self.db.schedule.add_exception_day("2026-10-12", "Columbus Day")
        plan = self.plan(self.baseline(no_school=[
            {"date": "2026-11-26", "reason": "Thanksgiving"},
            {"date": "2026-12-24", "reason": "Winter break"}]))
        self.assertEqual(plan.errors, [])
        self.assertEqual([e["date"] for e in plan.no_school["add"]],
                         ["2026-11-26", "2026-12-24"])
        self.assertEqual([e["date"] for e in plan.no_school["remove"]],
                         ["2026-10-12"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(self.db.schedule.get_exception_days(),
                         {"2026-11-26": "Thanksgiving",
                          "2026-12-24": "Winter break"})

    def test_a_bad_date_and_a_repeated_one_are_refused(self):
        plan = self.plan(self.baseline(no_school=[
            {"date": "26/11/2026", "reason": ""},
            {"date": "2026-11-26", "reason": "Thanksgiving"},
            {"date": "2026-11-26", "reason": "again"}]))
        joined = "\n".join(plan.errors)
        self.assertIn("row 1: date must be a real date", joined)
        self.assertIn("row 3: 2026-11-26 appears more than once.", joined)


class CancellationTests(ApplyTestCase):
    def test_add_remove_and_reword(self):
        self.db.schedule.add_occurrence(self.series_id, "2026-10-13")
        self.db.schedule.add_cancellation(self.series_id, "2026-09-29", "Assembly")
        plan = self.plan(self.baseline(cancellations=[
            {"class_key": "algebra-2", "date": "2026-10-13",
             "reason": "Field trip"}]))
        self.assertEqual(plan.errors, [])
        self.assertEqual([e["date"] for e in plan.cancellations["add"]],
                         ["2026-10-13"])
        self.assertEqual([e["date"] for e in plan.cancellations["remove"]],
                         ["2026-09-29"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        rules = self.db.schedule.get_cancellations()
        self.assertEqual([(r["date"], r["reason"]) for r in rules],
                         [("2026-10-13", "Field trip")])
        occurrence = self.db.schedule.get_occurrences("2026-10-13", "2026-10-13")[0]
        self.assertEqual(occurrence["status"], "cancelled")
        self.assertEqual(occurrence["cancel_reason"], "Field trip")

    def test_a_reworded_reason_is_an_upsert(self):
        self.db.schedule.add_cancellation(self.series_id, "2026-10-13", "Trip")
        plan = self.plan(self.baseline(cancellations=[
            {"class_key": "algebra-2", "date": "2026-10-13",
             "reason": "Field trip"}]))
        self.assertEqual(plan.cancellations["add"][0]["changes"],
                         ["reason: 'Trip' -> 'Field trip'"])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(self.db.schedule.get_cancellations()[0]["reason"],
                         "Field trip")

    def test_a_rule_for_a_class_being_created_resolves_after_the_class(self):
        plan = self.plan(build_files(
            classes=[class_row(key="spanish-ii", name="Spanish II",
                               vmr_alias="60002", participants="Room A")],
            cancellations=[{"class_key": "spanish-ii", "date": "2026-10-13",
                            "reason": "Snow"}]))
        self.assertEqual(plan.errors, [])
        apply_mod.apply_plan(self.db, plan, TODAY)
        created = self.db.schedule.list_series()[0]
        self.assertEqual(self.db.schedule.get_cancellations(created["id"])[0]["date"],
                         "2026-10-13")

    def test_a_rule_naming_no_class_is_refused(self):
        plan = self.plan(self.baseline(cancellations=[
            {"class_key": "french-i", "date": "2026-10-13", "reason": ""}]))
        self.assertTrue(any("no class in classes.csv has the key 'french-i'"
                            in e for e in plan.errors), plan.errors)

    def test_a_rule_with_no_class_key_or_a_repeated_one_is_refused(self):
        plan = self.plan(self.baseline(cancellations=[
            {"class_key": "", "date": "2026-10-13", "reason": ""},
            {"class_key": "algebra-2", "date": "2026-10-13", "reason": ""},
            {"class_key": "algebra-2", "date": "2026-10-13", "reason": "x"}]))
        joined = "\n".join(plan.errors)
        self.assertIn("row 1: missing required field: class_key", joined)
        self.assertIn("row 3: algebra-2 on 2026-10-13 appears more than once.",
                      joined)

    def test_rules_on_a_retired_class_are_left_alone(self):
        """Export never carries them, so absence cannot mean 'remove'."""
        other = self.db.schedule.insert_series(
            "Latin I", "60003", "13:00", "13:45", "0", "2026-09-01",
            "2027-06-01", json.dumps(["Room A"]))
        self.db.schedule.set_series_source_key(other, "latin-i")
        self.db.schedule.add_cancellation(other, "2026-10-13", "Trip")
        plan = self.plan(self.baseline())
        self.assertEqual(plan.cancellations["remove"], [])
        apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertEqual(len(self.db.schedule.get_cancellations(other)), 1)


class FileLevelTests(ApplyTestCase):
    def test_a_missing_file_is_an_error_not_an_exception(self):
        plan = self.plan(self.baseline(omit=[sf.ROOMS_FILE]))
        self.assertEqual(plan.errors, ["rooms.csv: the file is missing."])
        self.assertFalse(plan.is_noop())

    def test_a_missing_file_stops_before_planning_retires(self):
        plan = self.plan(self.baseline(omit=[sf.CLASSES_FILE]))
        self.assertEqual(plan.classes["retire"], [])

    def test_a_renamed_column_names_itself(self):
        files = self.baseline()
        files[sf.NO_SCHOOL_FILE] = "date,why\n2026-11-26,Thanksgiving\n"
        plan = self.plan(files)
        self.assertEqual(
            plan.errors,
            ["no_school_days.csv: header missing reason, district, until; "
             "unexpected why"])

    def test_apply_refuses_a_plan_with_errors_and_writes_nothing(self):
        plan = self.plan(self.baseline(classes=[class_row(end_time="08:00")]))
        before = self.db.schedule.list_series(include_inactive=True)
        with self.assertRaises(apply_mod.ApplyError) as caught:
            apply_mod.apply_plan(self.db, plan, TODAY)
        self.assertIn("end_time must be after start_time",
                      str(caught.exception))
        self.assertEqual(self.db.schedule.list_series(include_inactive=True), before)


class RenderPlanTests(ApplyTestCase):
    def test_a_no_op_plan_says_so(self):
        text = apply_mod.render_plan(self.plan(self.baseline()))
        self.assertIn("DL Sentinel schedule apply plan", text)
        self.assertIn("CLASSES - create 0, reactivate 0, update 0, retire 0, "
                      "unchanged 1", text)
        self.assertIn("Nothing to do", text)

    def test_changes_notes_and_errors_all_appear(self):
        self.db.schedule.insert_vmr("Old room", "60008")
        plan = self.plan(self.baseline(
            classes=[class_row(start_time="09:15")]))
        text = apply_mod.render_plan(plan)
        self.assertIn("    update     Algebra 2 [algebra-2]", text)
        self.assertIn("                 start_time: '09:00' -> '09:15'", text)
        self.assertIn("    retire     60008 (Old room)", text)
        self.assertIn("delete the conference in the Management Node by hand.",
                      text)
        self.assertNotIn("Nothing to do", text)

    def test_errors_are_listed_last(self):
        plan = self.plan(self.baseline(classes=[class_row(end_time="08:00")]))
        text = apply_mod.render_plan(plan)
        self.assertIn("ERRORS (1)", text)
        self.assertIn("classes.csv row 1: end_time must be after start_time.",
                      text)


if __name__ == "__main__":
    unittest.main()
