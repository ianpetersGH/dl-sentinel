"""District closures (#359): one district's no-school day.

The rule, settled 2026-09-23: a class needs two sites. A closed
district's rooms are left out; if fewer than two sites are left the class is
cancelled for the day. The far end of an external class (a Zoom meeting, an
OAKMERE room) and each college dialled in (#127) count as sites.
"""

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from sentinel import closures, reports, schedule_export
from sentinel import schedule_files as sf
from sentinel.config import DeviceConfig
from sentinel.db import DB
from sentinel.materialize import Materializer
from sentinel.schedule_apply import apply_plan, plan_apply
from sentinel.scheduler import SchedulerThread as Scheduler
from sentinel.timeutil import DEFAULT_TIMEZONE, local_today
from sentinel.web import create_app

from fixtures import make_config, make_service
from helpers import authenticated_client, edit_mid_materialize

TOKEN = "sekrit"

ROOMS = {
    "Westlake DL Room 1": "Westlake",
    "Hillcrest DL Room 1": "Hillcrest",
    "Riverbend CSD Room 2": "Riverbend",
    "WV Elementary": "Willowview Valley",
    "NTC Studio Room": "NTC",
}


def _config():
    devices = [DeviceConfig(name=name, school=school, ip=f"192.0.2.{i}",
                            sip_uri=f"1000{i}@example.org")
               for i, (name, school) in enumerate(ROOMS.items(), start=1)]
    devices.append(DeviceConfig(name="Core Switch", school="Network Core",
                                ip="192.0.2.99", type="generic"))
    return make_config(devices=devices)


def _day(offset):
    today = datetime.strptime(local_today(DEFAULT_TIMEZONE), "%Y-%m-%d")
    return (today + timedelta(days=offset)).strftime("%Y-%m-%d")


SCHOOLS = dict(ROOMS)


def row(participants, destination_kind="vmr", external_sites=None):
    return {"participants": json.dumps(participants),
            "destination_kind": destination_kind,
            "external_sites": json.dumps(external_sites) if external_sites else None}


class RuleTests(unittest.TestCase):
    """closures.closure_plan — the whole rule, as a pure function."""

    def test_a_two_room_class_with_either_room_closed_is_cancelled(self):
        plan = closures.closure_plan(
            row(["Westlake DL Room 1", "Hillcrest DL Room 1"]),
            {"Westlake": "Snow day"}, SCHOOLS)
        self.assertTrue(plan["cancel"])
        self.assertEqual(plan["closed_rooms"], ["Westlake DL Room 1"])
        self.assertEqual(plan["note"], "Westlake closed (Snow day)")

    def test_a_three_room_class_runs_with_the_two_open_rooms(self):
        plan = closures.closure_plan(
            row(["Westlake DL Room 1", "Hillcrest DL Room 1", "Riverbend CSD Room 2"]),
            {"Westlake": "Snow day"}, SCHOOLS)
        self.assertFalse(plan["cancel"])
        self.assertEqual(plan["open_rooms"],
                         ["Hillcrest DL Room 1", "Riverbend CSD Room 2"])

    def test_three_rooms_with_two_closed_is_cancelled(self):
        plan = closures.closure_plan(
            row(["Westlake DL Room 1", "Hillcrest DL Room 1", "Riverbend CSD Room 2"]),
            {"Westlake": "Snow day", "Riverbend": "Snow day"}, SCHOOLS)
        self.assertTrue(plan["cancel"])
        self.assertEqual(plan["note"],
                         "Riverbend closed (Snow day); Westlake closed (Snow day)")

    def test_the_far_end_of_an_external_class_counts_as_a_site(self):
        # One room on a professor's Zoom meeting is still a class.
        plan = closures.closure_plan(
            row(["Westlake DL Room 1", "Hillcrest DL Room 1"], "external"),
            {"Westlake": "Snow day"}, SCHOOLS)
        self.assertFalse(plan["cancel"])
        # ...but with no room of ours left there is nobody to teach.
        plan = closures.closure_plan(
            row(["NTC Studio Room"], "external"), {"NTC": "Other"}, SCHOOLS)
        self.assertTrue(plan["cancel"])

    def test_a_college_dialled_into_our_vmr_counts_as_a_site(self):
        plan = closures.closure_plan(
            row(["Westlake DL Room 1", "Hillcrest DL Room 1"],
                external_sites=[{"site": "OAKMERE", "destination": "x@y", "kind": "external"}]),
            {"Westlake": "Snow day"}, SCHOOLS)
        self.assertFalse(plan["cancel"])

    def test_a_class_with_no_room_in_the_district_is_untouched(self):
        self.assertIsNone(closures.closure_plan(
            row(["Hillcrest DL Room 1", "Riverbend CSD Room 2"]),
            {"Westlake": "Snow day"}, SCHOOLS))

    def test_a_room_with_no_district_is_never_closed(self):
        self.assertIsNone(closures.closure_plan(
            row(["Somewhere Unknown", "Hillcrest DL Room 1"]),
            {"Westlake": "Snow day"}, SCHOOLS))

    def test_the_district_list_leaves_out_network_core(self):
        config = _config()
        districts = closures.closable_districts(
            config.devices, config.fleet_policy.closure_excluded_schools)
        self.assertIn("NTC", districts)
        self.assertNotIn("Network Core", districts)
        self.assertEqual(districts, sorted(districts))
        # No fleet_policy: every school is a district (#473).
        self.assertIn("Network Core",
                      closures.closable_districts(config.devices))

    def test_all_means_every_district(self):
        for value in (None, "", "All", "all", " ALL "):
            self.assertTrue(closures.is_all(value), value)
        self.assertFalse(closures.is_all("Westlake"))


class MaterializeTests(unittest.TestCase):
    """The acceptance cases from the issue, through the materializer and the
    scheduler's one reading of a class's rooms."""

    def setUp(self):
        self.config = _config()
        self.db = DB(Path(":memory:"))
        self.date = _day(2)
        self.psych = self._series("Psychology (OAKMERE)", [
            "Hillcrest DL Room 1", "Riverbend CSD Room 2", "WV Elementary",
            "Westlake DL Room 1"], destination_kind="external")
        self.westlake_only = self._series(
            "Westlake Spanish", ["Westlake DL Room 1", "Hillcrest DL Room 1"])
        self.elsewhere = self._series(
            "Riverbend Math", ["Riverbend CSD Room 2", "WV Elementary"])

    def tearDown(self):
        self.db.close()

    def _series(self, name, rooms, destination_kind="vmr"):
        return self.db.schedule.insert_series(
            name, "" if destination_kind == "external" else f"{len(name)}@x",
            "09:00", "09:45", "0,1,2,3,4,5,6", _day(0), _day(10),
            json.dumps(rooms), destination_kind=destination_kind,
            external_mode="direct" if destination_kind == "external" else None)

    def materialize(self):
        Materializer(self.db, devices=self.config.devices).run()
        return {o["series_id"]: o for o in self.db.schedule.get_occurrences(self.date, self.date)}

    def test_a_closure_trims_a_shared_class_and_cancels_a_single_district_one(self):
        self.materialize()
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        occs = self.materialize()

        psych = occs[self.psych]
        self.assertEqual(psych["status"], "pending")
        self.assertEqual(Scheduler._participants(psych),
                         ["Hillcrest DL Room 1", "Riverbend CSD Room 2", "WV Elementary"])
        self.assertEqual(closures.closed_rooms(psych), ["Westlake DL Room 1"])

        spanish = occs[self.westlake_only]
        self.assertEqual(spanish["status"], "cancelled")
        self.assertEqual(spanish["cancel_reason"], "Westlake closed (Snow day)")

        math = occs[self.elsewhere]
        self.assertEqual(math["status"], "pending")
        self.assertEqual(closures.closed_rooms(math), [])

    def test_reopening_the_district_puts_everything_back(self):
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        self.materialize()
        self.assertTrue(self.db.schedule.remove_district_closure(self.date, "Westlake"))
        occs = self.materialize()
        self.assertEqual(occs[self.westlake_only]["status"], "pending")
        self.assertEqual(len(Scheduler._participants(occs[self.psych])), 4)

    def test_a_whole_district_day_behaves_as_before(self):
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        self.db.schedule.add_exception_day(self.date, "Snow day")
        self.assertEqual(self.materialize(), {})

    def test_a_closure_added_mid_pass_is_applied(self):
        # #407: the pass already running used to rebuild the dropped rows
        # without the closure, and the follow-up pass left them alone.
        self.materialize()
        edit_mid_materialize(
            self.db, Materializer(self.db, devices=self.config.devices),
            lambda: self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day"))
        occs = self.materialize()
        self.assertEqual(occs[self.westlake_only]["status"], "cancelled")
        self.assertEqual(closures.closed_rooms(occs[self.psych]),
                         ["Westlake DL Room 1"])

    def test_a_reopening_mid_pass_puts_everything_back(self):
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        self.materialize()
        edit_mid_materialize(
            self.db, Materializer(self.db, devices=self.config.devices),
            lambda: self.db.schedule.remove_district_closure(self.date, "Westlake"))
        occs = self.materialize()
        self.assertEqual(occs[self.westlake_only]["status"], "pending")
        self.assertEqual(closures.closed_rooms(occs[self.psych]), [])

    def test_other_days_are_untouched(self):
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        Materializer(self.db, devices=self.config.devices).run()
        other = self.db.schedule.get_occurrences(_day(3), _day(3))
        self.assertTrue(other)
        self.assertTrue(all(not closures.closed_rooms(o) for o in other))

    def test_a_class_already_on_air_is_left_alone(self):
        occs = self.materialize()
        self.db.schedule.update_occurrence_status(occs[self.westlake_only]["occurrence_id"],
                                                  "active")
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        occs = self.materialize()
        self.assertEqual(occs[self.westlake_only]["status"], "active")
        self.assertEqual(closures.closed_rooms(occs[self.westlake_only]), [])

    def test_restoring_a_hand_cancellation_does_not_undo_the_closure(self):
        self.db.schedule.add_cancellation(self.westlake_only, self.date, "Teacher out")
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        self.materialize()
        self.db.schedule.remove_cancellation(self.westlake_only, self.date)
        occ = self.materialize()[self.westlake_only]
        self.assertEqual(occ["status"], "cancelled")
        self.assertEqual(occ["cancel_reason"], "Westlake closed (Snow day)")

    def test_the_extension_conflict_check_ignores_a_closed_room(self):
        from sentinel.conflicts import find_occurrence_conflict
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        occs = list(self.materialize().values())
        psych = next(o for o in occs if o["series_id"] == self.psych)
        clash = find_occurrence_conflict(
            [psych], -1, "other@x", ["Westlake DL Room 1"],
            "2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00",
            lambda o: ("2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00"),
            destination_keys=None)
        self.assertIsNone(clash)

    def test_the_impact_report_names_the_district(self):
        self.db.schedule.add_district_closure(self.date, "Westlake", "Snow day")
        self.materialize()
        result = reports.exception_day_impact(self.db, _day(0), _day(10), self.config)
        self.assertEqual(result["rows"], [{
            "date": self.date, "district": "Westlake", "reason": "Snow day",
            "cancelled": 1, "trimmed": 1}])
        delivered = reports.class_delivery(self.db, self.config, _day(0), _day(10))
        self.assertEqual(delivered["totals"]["cancelled"], 1)


class RoundTripTests(unittest.TestCase):
    def setUp(self):
        self.config = _config()
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_closures_round_trip_through_export_and_apply(self):
        self.db.schedule.add_exception_day("2026-11-26", "Holiday")
        self.db.schedule.add_district_closure("2026-12-14", "Westlake", "Snow day")
        self.db.schedule.add_district_closure("2026-12-15", "Westlake",
                                              "Delayed 2 Hrs", "10:00")
        files = schedule_export.export_files(self.db)
        body = files[sf.NO_SCHOOL_FILE]
        self.assertEqual(body, "date,reason,district,until\n"
                               "2026-11-26,Holiday,,\n"
                               "2026-12-14,Snow day,Westlake,\n"
                               "2026-12-15,Delayed 2 Hrs,Westlake,10:00\n")

        other = DB(Path(":memory:"))
        try:
            plan = plan_apply(other, self.config, files, "2026-09-23")
            self.assertEqual(plan.errors, [])
            apply_plan(other, plan, "2026-09-23")
            self.assertEqual(other.schedule.get_exception_days(), {"2026-11-26": "Holiday"})
            self.assertEqual(other.schedule.get_district_closures(), [
                {"date": "2026-12-14", "district": "Westlake",
                 "reason": "Snow day", "until": None},
                {"date": "2026-12-15", "district": "Westlake",
                 "reason": "Delayed 2 Hrs", "until": "10:00"}])
            again = plan_apply(other, self.config, files, "2026-09-23")
            self.assertTrue(again.is_noop())
        finally:
            other.close()

    def test_apply_removes_a_closure_the_file_no_longer_has(self):
        self.db.schedule.add_district_closure("2026-12-14", "Westlake", "Snow day")
        files = schedule_export.export_files(self.db)
        files[sf.NO_SCHOOL_FILE] = "date,reason,district\n"
        plan = plan_apply(self.db, self.config, files, "2026-09-23")
        apply_plan(self.db, plan, "2026-09-23")
        self.assertEqual(self.db.schedule.get_district_closures(), [])

    def test_apply_refuses_an_unknown_district(self):
        files = schedule_export.export_files(self.db)
        files[sf.NO_SCHOOL_FILE] = "date,reason,district\n2026-12-14,Snow day,Atlantis\n"
        plan = plan_apply(self.db, self.config, files, "2026-09-23")
        self.assertEqual(len(plan.errors), 1)
        self.assertIn("unknown district 'Atlantis'", plan.errors[0])

    def test_apply_refuses_a_new_closure_on_a_past_date(self):
        # The web route refuses this with a 400 (#384); apply must too.
        files = schedule_export.export_files(self.db)
        files[sf.NO_SCHOOL_FILE] = "date,reason,district\n2026-09-22,Snow day,Westlake\n"
        plan = plan_apply(self.db, self.config, files, "2026-09-23")
        self.assertEqual(plan.errors, [
            "no_school_days.csv row 1: That date has passed; a district can "
            "only be closed today or later."])
        self.assertEqual(plan.no_school["add"], [])

    def test_apply_keeps_a_past_closure_the_server_already_has(self):
        # Every export carries it, so a plain export -> apply must pass (#384).
        self.db.schedule.add_district_closure("2026-09-22", "Westlake", "Snow day")
        files = schedule_export.export_files(self.db)
        plan = plan_apply(self.db, self.config, files, "2026-09-23")
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.is_noop())

    def test_apply_accepts_a_new_closure_today_or_later(self):
        files = schedule_export.export_files(self.db)
        files[sf.NO_SCHOOL_FILE] = ("date,reason,district\n"
                                    "2026-09-23,Snow day,Westlake\n"
                                    "2026-09-24,Snow day,Hillcrest\n")
        plan = plan_apply(self.db, self.config, files, "2026-09-23")
        self.assertEqual(plan.errors, [])
        self.assertEqual([(e["date"], e["district"]) for e in plan.no_school["add"]],
                         [("2026-09-23", "Westlake"), ("2026-09-24", "Hillcrest")])

    def test_apply_still_accepts_a_new_past_day_for_every_district(self):
        # The web route has no past-date check for an "All" day either, so
        # #384 leaves it alone.
        files = schedule_export.export_files(self.db)
        files[sf.NO_SCHOOL_FILE] = "date,reason,district\n2026-09-22,Holiday,\n"
        plan = plan_apply(self.db, self.config, files, "2026-09-23")
        self.assertEqual(plan.errors, [])
        self.assertEqual(len(plan.no_school["add"]), 1)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(_config())
        self.client = authenticated_client(create_app(self.service), TOKEN)
        self.date = _day(2)
        db = self.service.db
        self.spanish = db.schedule.insert_series(
            "Westlake Spanish", "1@x", "09:00", "09:45", "0,1,2,3,4,5,6",
            _day(0), _day(10), json.dumps(["Westlake DL Room 1", "Hillcrest DL Room 1"]))
        self.psych = db.schedule.insert_series(
            "Psychology", "2@x", "10:00", "10:45", "0,1,2,3,4,5,6",
            _day(0), _day(10), json.dumps(["Westlake DL Room 1", "Hillcrest DL Room 1",
                                                    "Riverbend CSD Room 2"]))
        self.service.trigger_materialize()

    def tearDown(self):
        self.service.db.close()

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"X-CSRF-Token": TOKEN})

    def statuses(self):
        return {o["name"]: o for o in self.service.db.schedule.get_occurrences(self.date, self.date)}

    def test_listing_carries_the_districts_to_pick_from(self):
        data = self.client.get("/api/schedule/exceptions").get_json()
        self.assertIn("Westlake", data["districts"])
        self.assertEqual(data["closures"], [])
        self.assertEqual(data["exceptions"], {})

    def test_preview_writes_nothing_and_says_what_would_happen(self):
        resp = self.post("/api/schedule/exceptions/preview",
                         {"date": self.date, "district": "Westlake", "reason": "Snow day"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual([c["name"] for c in data["cancelled"]], ["Westlake Spanish"])
        self.assertEqual([t["name"] for t in data["trimmed"]], ["Psychology"])
        self.assertEqual(data["trimmed"][0]["open_rooms"],
                         ["Hillcrest DL Room 1", "Riverbend CSD Room 2"])
        self.assertEqual(self.service.db.schedule.get_district_closures(), [])
        self.assertEqual(self.statuses()["Westlake Spanish"]["status"], "pending")

    def test_preview_for_all_cancels_every_class(self):
        data = self.post("/api/schedule/exceptions/preview",
                         {"date": self.date, "district": "All"}).get_json()
        self.assertEqual(len(data["cancelled"]), 2)
        self.assertEqual(data["district"], "All")

    def test_closing_a_district_applies_at_once_and_reopening_restores(self):
        resp = self.post("/api/schedule/exceptions",
                         {"date": self.date, "district": "Westlake", "reason": "Snow day"})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["cancelled_occurrences"], 1)
        occs = self.statuses()
        self.assertEqual(occs["Westlake Spanish"]["status"], "cancelled")
        self.assertEqual(closures.closed_rooms(occs["Psychology"]),
                         ["Westlake DL Room 1"])

        # The restore button refuses a class the closure called off.
        occ_id = occs["Westlake Spanish"]["occurrence_id"]
        refused = self.client.delete(f"/api/schedule/occurrences/{occ_id}/cancel",
                                     headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(refused.status_code, 409)
        self.assertIn("district closure", refused.get_json()["description"])

        resp = self.client.delete(f"/api/schedule/exceptions/{self.date}?district=Westlake",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)
        occs = self.statuses()
        self.assertEqual(occs["Westlake Spanish"]["status"], "pending")
        self.assertEqual(closures.closed_rooms(occs["Psychology"]), [])

    def test_an_all_day_still_works_exactly_as_before(self):
        resp = self.post("/api/schedule/exceptions", {"date": self.date, "reason": "Holiday"})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["cancelled_occurrences"], 2)
        self.assertEqual(self.statuses(), {})
        self.assertEqual(self.service.db.schedule.get_exception_days(), {self.date: "Holiday"})

    def test_an_unknown_district_or_a_past_date_is_refused(self):
        resp = self.post("/api/schedule/exceptions",
                         {"date": self.date, "district": "Atlantis"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Unknown district", resp.get_json()["description"])
        resp = self.post("/api/schedule/exceptions",
                         {"date": _day(-1), "district": "Westlake"})
        self.assertEqual(resp.status_code, 400)

    def test_reopening_a_district_that_was_not_closed_is_a_404(self):
        resp = self.client.delete(f"/api/schedule/exceptions/{self.date}?district=Westlake",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 404)

    def test_the_calendar_rows_carry_the_closed_rooms(self):
        self.post("/api/schedule/exceptions",
                  {"date": self.date, "district": "Westlake", "reason": "Snow day"})
        data = self.client.get(
            f"/api/schedule/occurrences?from={self.date}&to={self.date}").get_json()
        psych = next(o for o in data["occurrences"] if o["name"] == "Psychology")
        self.assertEqual(psych["closed_rooms"], ["Westlake DL Room 1"])
        self.assertEqual(psych["closure_note"], "Westlake closed (Snow day)")


if __name__ == "__main__":
    unittest.main()


def timed(participants, start_time):
    return {**row(participants), "start_time": start_time}


class DelayedOpeningRuleTests(unittest.TestCase):
    """A closure with `until` (#535): only classes starting before it lose
    the district's rooms."""

    SPANISH = ["Westlake DL Room 1", "Hillcrest DL Room 1"]
    DELAY = {"Westlake": {"reason": "Delayed 2 Hrs", "until": "10:00"}}

    def test_a_class_starting_before_until_is_closed_as_usual(self):
        plan = closures.closure_plan(timed(self.SPANISH, "08:00"),
                                     self.DELAY, SCHOOLS)
        self.assertTrue(plan["cancel"])
        self.assertEqual(plan["note"],
                         "Westlake closed until 10:00 (Delayed 2 Hrs)")

    def test_a_class_starting_at_or_after_until_is_left_alone(self):
        for start in ("10:00", "10:10", "13:00"):
            self.assertIsNone(closures.closure_plan(
                timed(self.SPANISH, start), self.DELAY, SCHOOLS), start)

    def test_a_class_starting_a_minute_before_until_is_closed(self):
        # It would run mostly after the bell, but a delayed opening means
        # nobody is in the room when it starts.
        self.assertIsNotNone(closures.closure_plan(
            timed(self.SPANISH, "09:59"), self.DELAY, SCHOOLS))

    def test_a_later_class_still_drops_an_all_day_district(self):
        plan = closures.closure_plan(
            timed(["Westlake DL Room 1", "Hillcrest DL Room 1",
                   "Riverbend CSD Room 2"], "10:30"),
            {**self.DELAY, "Riverbend": {"reason": "Snow day", "until": None}},
            SCHOOLS)
        self.assertEqual(plan["closed_rooms"], ["Riverbend CSD Room 2"])
        self.assertFalse(plan["cancel"])
        self.assertEqual(plan["note"], "Riverbend closed (Snow day)")

    def test_a_plain_reason_string_is_still_all_day(self):
        self.assertTrue(closures.closure_plan(
            timed(self.SPANISH, "14:00"), {"Westlake": "Snow day"},
            SCHOOLS)["cancel"])

    def test_preview_with_until_leaves_later_classes_out(self):
        rows = [{**timed(self.SPANISH, "08:00"), "name": "Spanish"},
                {**timed(self.SPANISH, "10:10"), "name": "Psych"}]
        out = closures.preview(rows, {}, "Westlake", "Delay", SCHOOLS, "10:00")
        self.assertEqual([c["name"] for c in out["cancelled"]], ["Spanish"])
        self.assertEqual(out["trimmed"], [])
        out = closures.preview(rows, {}, "Westlake", "Snow day", SCHOOLS)
        self.assertEqual([c["name"] for c in out["cancelled"]],
                         ["Spanish", "Psych"])


class DelayedOpeningStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_until_is_stored_replaced_and_cleared(self):
        s = self.db.schedule
        s.add_district_closure("2026-12-14", "Westlake", "Delayed", "10:00")
        self.assertEqual(s.closures_by_date(), {"2026-12-14": {
            "Westlake": {"reason": "Delayed", "until": "10:00"}}})
        # Upgrading the delay to a full closure clears until.
        s.add_district_closure("2026-12-14", "Westlake", "Snow day")
        self.assertEqual(s.get_district_closures(), [
            {"date": "2026-12-14", "district": "Westlake",
             "reason": "Snow day", "until": None}])

    def test_an_older_database_gains_the_column(self):
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE district_closures (date TEXT NOT NULL, "
                         "district TEXT NOT NULL, reason TEXT, "
                         "PRIMARY KEY (date, district))")
            conn.execute("INSERT INTO district_closures VALUES "
                         "('2026-12-14', 'Westlake', 'Snow day')")
            conn.commit()
            conn.close()
            db = DB(path)
            try:
                self.assertEqual(db.schedule.get_district_closures(), [
                    {"date": "2026-12-14", "district": "Westlake",
                     "reason": "Snow day", "until": None}])
            finally:
                db.close()


class DelayedOpeningMaterializeTests(unittest.TestCase):
    def setUp(self):
        self.config = _config()
        self.db = DB(Path(":memory:"))
        self.date = _day(2)
        rooms = json.dumps(["Westlake DL Room 1", "Hillcrest DL Room 1"])
        for name, start, end in (("Early", "08:00", "08:45"),
                                 ("Late", "10:00", "10:45")):
            self.db.schedule.insert_series(
                name, f"{len(name)}@x", start, end, "0,1,2,3,4,5,6",
                _day(0), _day(10), rooms)

    def tearDown(self):
        self.db.close()

    def test_only_the_class_before_until_is_cancelled(self):
        self.db.schedule.add_district_closure(self.date, "Westlake",
                                              "Delayed 2 Hrs", "10:00")
        Materializer(self.db, devices=self.config.devices).run()
        occs = {o["name"]: o for o in
                self.db.schedule.get_occurrences(self.date, self.date)}
        self.assertEqual(occs["Early"]["status"], "cancelled")
        self.assertEqual(occs["Early"]["closure_note"],
                         "Westlake closed until 10:00 (Delayed 2 Hrs)")
        self.assertEqual(occs["Late"]["status"], "pending")
        self.assertEqual(closures.closed_rooms(occs["Late"]), [])


class DelayedOpeningApiTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(_config())
        self.client = authenticated_client(create_app(self.service), TOKEN)
        self.date = _day(2)
        db = self.service.db
        rooms = json.dumps(["Westlake DL Room 1", "Hillcrest DL Room 1"])
        db.schedule.insert_series("Spanish", "1@x", "08:00", "08:45",
                                  "0,1,2,3,4,5,6", _day(0), _day(10), rooms)
        db.schedule.insert_series("Psychology", "2@x", "10:10", "10:55",
                                  "0,1,2,3,4,5,6", _day(0), _day(10), rooms)
        self.service.trigger_materialize()

    def tearDown(self):
        self.service.db.close()

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"X-CSRF-Token": TOKEN})

    def test_preview_and_add_with_until(self):
        body = {"date": self.date, "district": "Westlake",
                "reason": "Delayed 2 Hrs", "until": "10:00"}
        data = self.post("/api/schedule/exceptions/preview", body).get_json()
        self.assertEqual(data["until"], "10:00")
        self.assertEqual([c["name"] for c in data["cancelled"]], ["Spanish"])
        resp = self.post("/api/schedule/exceptions", body)
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["cancelled_occurrences"], 1)
        occs = {o["name"]: o for o in
                self.service.db.schedule.get_occurrences(self.date, self.date)}
        self.assertEqual(occs["Spanish"]["status"], "cancelled")
        self.assertEqual(occs["Psychology"]["status"], "pending")
        listed = self.client.get("/api/schedule/exceptions").get_json()
        self.assertEqual(listed["closures"][0]["until"], "10:00")

    def test_until_is_normalised_and_blank_means_all_day(self):
        resp = self.post("/api/schedule/exceptions/preview",
                         {"date": self.date, "district": "Westlake",
                          "until": ""})
        self.assertIsNone(resp.get_json()["until"])
        self.assertEqual(len(resp.get_json()["cancelled"]), 2)

    def test_a_bad_until_is_refused(self):
        for bad in ("10", "25:00", "ten", 10):
            resp = self.post("/api/schedule/exceptions/preview",
                             {"date": self.date, "district": "Westlake",
                              "until": bad})
            self.assertEqual(resp.status_code, 400, bad)

    def test_a_delay_for_every_district_is_refused(self):
        for district in (None, "All"):
            body = {"date": self.date, "until": "10:00"}
            if district:
                body["district"] = district
            resp = self.post("/api/schedule/exceptions", body)
            self.assertEqual(resp.status_code, 400)
            self.assertIn("needs a district", resp.get_json()["description"])
        self.assertEqual(self.service.db.schedule.get_exception_days(), {})


class DelayedOpeningApplyTests(unittest.TestCase):
    def setUp(self):
        self.config = _config()
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def plan(self, body):
        files = schedule_export.export_files(self.db)
        files[sf.NO_SCHOOL_FILE] = body
        return plan_apply(self.db, self.config, files, "2026-09-23")

    def test_an_older_three_column_file_still_reads(self):
        plan = self.plan("date,reason,district\n2026-12-14,Snow day,Westlake\n")
        self.assertEqual(plan.errors, [])
        self.assertIsNone(plan.no_school["add"][0]["until"])

    def test_changing_until_is_a_change(self):
        self.db.schedule.add_district_closure("2026-12-14", "Westlake",
                                              "Delay", "10:00")
        plan = self.plan("date,reason,district,until\n"
                         "2026-12-14,Delay,Westlake,11:00\n")
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.no_school["add"][0]["changes"],
                         ["until: 10:00 -> 11:00"])
        apply_plan(self.db, plan, "2026-09-23")
        self.assertEqual(self.db.schedule.get_district_closures()[0]["until"],
                         "11:00")

    def test_a_bad_or_districtless_until_is_refused(self):
        plan = self.plan("date,reason,district,until\n"
                         "2026-12-14,Delay,Westlake,10am\n"
                         "2026-12-15,Delay,,10:00\n")
        self.assertEqual(len(plan.errors), 2)
        self.assertIn("HH:MM", plan.errors[0])
        self.assertIn("needs a district", plan.errors[1])
