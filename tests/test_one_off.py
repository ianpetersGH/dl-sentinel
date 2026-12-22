"""One-off (non-recurring) classes.

A one-off is a series that occupies exactly one date — spec §6's "one-off
series". The point of these tests is that modelling it that way is not a
shortcut with holes in it: materialization, conflict detection, editing and
deletion have to behave, and the difference has to survive a round trip
through the database rather than living only in the form that created it.
"""

import json
import re
import unittest
from datetime import datetime, timedelta

from sentinel.materialize import Materializer
from sentinel.timeutil import DEFAULT_TIMEZONE, get_zone, now_utc
from fixtures import WebTestCase, default_rooms

TOKEN = "sekrit"


def in_days(days):
    """A date relative to today *in the zone class times are authored in*.

    This used to read datetime.now(), i.e. the host clock. The endpoints it
    is testing localize through config.timezone instead (audit F12), so on a
    UTC host the two disagreed for the last four hours of every Eastern day —
    in_days(-1) handed back a date the server still considered today, and
    "refuse a one-off booked in the past" failed on CI every evening while
    passing on any correctly-zoned developer machine.
    """
    today = now_utc().astimezone(get_zone(DEFAULT_TIMEZONE))
    return (today + timedelta(days=days)).strftime("%Y-%m-%d")


class OneOffTestCase(WebTestCase):
    csrf_token = TOKEN

    def devices(self):
        return default_rooms()

    def one_off(self, date=None, **overrides):
        body = {"name": "Guest speaker", "vmr_alias": "12345",
                "start_time": "09:00", "end_time": "10:00",
                "date": date or in_days(3),
                "participants": ["Room A"]}
        body.update(overrides)
        return self.post(body)

    def recurring(self, **overrides):
        body = {"name": "Algebra 2", "vmr_alias": "54321",
                "start_time": "09:00", "end_time": "10:00",
                "days_of_week": "0,1,2,3,4",
                "start_date": in_days(0), "end_date": in_days(30),
                "participants": ["Room B"]}
        body.update(overrides)
        return self.post(body)

    def post(self, body, token=TOKEN):
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post("/api/schedule/series", json=body,
                                headers=headers)

    def series(self):
        return self.client.get("/api/schedule/series").get_json()["series"]

    def occurrences(self):
        return self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")


class CreationTests(OneOffTestCase):
    def test_a_one_off_is_stored_as_a_single_dated_series(self):
        date = in_days(3)
        self.assertEqual(self.one_off(date).status_code, 201)
        stored = self.service.db.schedule.list_series()[0]
        self.assertEqual(stored["start_date"], date)
        self.assertEqual(stored["end_date"], date)

    def test_the_weekday_is_derived_from_the_date(self):
        # The materializer only expands dates whose weekday is listed, so a
        # one-off that did not carry its own weekday would never run.
        date = in_days(3)
        self.one_off(date)
        expected = datetime.strptime(date, "%Y-%m-%d").weekday()
        self.assertEqual(self.service.db.schedule.list_series()[0]["days_of_week"],
                         str(expected))

    def test_it_materializes_exactly_one_class(self):
        self.one_off(in_days(3))
        occurrences = self.occurrences()
        self.assertEqual(len(occurrences), 1)
        self.assertEqual(occurrences[0]["date"], in_days(3))

    def test_it_still_only_makes_one_class_after_re_materializing(self):
        # Materialization runs nightly and on every series write; a one-off
        # must not accumulate duplicates.
        self.one_off(in_days(3))
        for _ in range(3):
            Materializer(self.service.db, timezone_name="America/New_York").run()
        self.assertEqual(len(self.occurrences()), 1)

    def test_a_class_booked_for_today_is_created(self):
        self.assertEqual(self.one_off(in_days(0)).status_code, 201)
        self.assertEqual(len(self.occurrences()), 1)

    def test_a_class_beyond_the_materialization_horizon_waits(self):
        # 90 days out is past the 14-day horizon: the booking is kept, and
        # the class appears when the nightly pass reaches it.
        self.assertEqual(self.one_off(in_days(90)).status_code, 201)
        self.assertEqual(self.occurrences(), [])
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)

    def test_participants_and_times_survive_the_round_trip(self):
        self.one_off(in_days(3), participants=["Room A", "Room B"])
        stored = self.service.db.schedule.list_series()[0]
        self.assertEqual(json.loads(stored["participants"]),
                         ["Room A", "Room B"])
        self.assertEqual(stored["start_time"], "09:00")


class ValidationTests(OneOffTestCase):
    def test_a_date_in_the_past_is_refused(self):
        # It could never run: materialization starts at today, so the row
        # would sit in the list doing nothing.
        resp = self.one_off(in_days(-1))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("already passed", resp.get_json()["description"])

    def test_mixing_a_date_with_a_range_is_refused(self):
        resp = self.one_off(in_days(3), start_date=in_days(3),
                            end_date=in_days(9))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("not both", resp.get_json()["description"])

    def test_mixing_a_date_with_days_of_week_is_refused(self):
        resp = self.one_off(in_days(3), days_of_week="0,1")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("not both", resp.get_json()["description"])

    def test_a_malformed_date_is_a_400(self):
        resp = self.one_off("next tuesday")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("date", resp.get_json()["description"])

    def test_end_time_must_still_be_after_start_time(self):
        resp = self.one_off(in_days(3), start_time="10:00", end_time="09:00")
        self.assertEqual(resp.status_code, 400)

    def test_it_still_needs_the_token(self):
        resp = self.post({"name": "x", "vmr_alias": "1", "start_time": "09:00",
                          "end_time": "10:00", "date": in_days(3),
                          "participants": ["Room A"]}, token=None)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_recurring_series_are_unaffected(self):
        self.assertEqual(self.recurring().status_code, 201)
        stored = self.service.db.schedule.list_series()[0]
        self.assertEqual(stored["days_of_week"], "0,1,2,3,4")
        self.assertNotEqual(stored["start_date"], stored["end_date"])


class ConflictTests(OneOffTestCase):
    def test_a_one_off_conflicts_with_a_recurring_class_it_lands_on(self):
        self.recurring()          # Mon-Fri, 09:00-10:00, Room B
        # Find the next weekday this term covers.
        date = next(in_days(d) for d in range(1, 8)
                    if datetime.strptime(in_days(d), "%Y-%m-%d").weekday() < 5)
        resp = self.one_off(date, participants=["Room B"])
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Room B", resp.get_json()["description"])

    def test_a_one_off_on_a_free_day_is_accepted(self):
        self.recurring(days_of_week="0")          # Mondays only
        date = next(in_days(d) for d in range(1, 8)
                    if datetime.strptime(in_days(d), "%Y-%m-%d").weekday() == 2)
        self.assertEqual(self.one_off(date, participants=["Room B"]).status_code,
                         201)

    def test_two_one_offs_on_the_same_day_and_room_conflict(self):
        date = in_days(3)
        self.one_off(date)
        resp = self.one_off(date, vmr_alias="99999")
        self.assertEqual(resp.status_code, 409)

    def test_the_same_room_on_a_different_day_is_fine(self):
        self.one_off(in_days(3))
        self.assertEqual(self.one_off(in_days(4)).status_code, 201)


class ListingTests(OneOffTestCase):
    def test_the_listing_says_which_classes_are_one_offs(self):
        self.one_off(in_days(3))
        self.recurring()
        by_name = {s["name"]: s for s in self.series()}
        self.assertTrue(by_name["Guest speaker"]["one_off"])
        self.assertFalse(by_name["Algebra 2"]["one_off"])

    def test_upcoming_classes_are_not_marked_past(self):
        self.one_off(in_days(3))
        self.assertFalse(self.series()[0]["past"])

    def test_a_finished_class_is_marked_past(self):
        # Written straight to the DB: the API refuses to book one in the
        # past, but yesterday's class is still in the list this morning.
        self.service.db.schedule.insert_series("Yesterday's assembly", "12345",
                                               "09:00", "10:00", "0", in_days(-1),
                                               in_days(-1), json.dumps(["Room A"]))
        row = self.series()[0]
        self.assertTrue(row["past"])
        self.assertTrue(row["one_off"])


class EditingTests(OneOffTestCase):
    def test_a_one_off_can_be_moved_to_another_day(self):
        series_id = self.one_off(in_days(3)).get_json()["id"]
        resp = self.one_off(in_days(5), id=series_id)
        self.assertEqual(resp.status_code, 201)
        stored = self.service.db.schedule.list_series()[0]
        self.assertEqual(stored["start_date"], in_days(5))
        occurrences = self.occurrences()
        self.assertEqual([o["date"] for o in occurrences], [in_days(5)])

    def test_a_one_off_can_be_turned_into_a_recurring_series(self):
        series_id = self.one_off(in_days(3)).get_json()["id"]
        resp = self.recurring(id=series_id, name="Guest speaker",
                              vmr_alias="12345", participants=["Room A"])
        self.assertEqual(resp.status_code, 201)
        row = self.series()[0]
        self.assertFalse(row["one_off"])
        self.assertEqual(row["days_of_week"], "0,1,2,3,4")

    def test_deleting_a_one_off_cancels_its_class(self):
        series_id = self.one_off(in_days(3)).get_json()["id"]
        resp = self.client.delete(f"/api/schedule/series/{series_id}",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["cancelled_occurrences"], 1)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_an_exception_day_cancels_a_one_off_that_falls_on_it(self):
        date = in_days(3)
        self.one_off(date)
        resp = self.client.post("/api/schedule/exceptions",
                                json={"date": date, "reason": "Snow day"},
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.occurrences(), [])


class SchedulePageTests(OneOffTestCase):
    def test_the_page_offers_the_one_off_form(self):
        page = self.client.get("/schedule").data
        self.assertIn(b"s-kind", page)
        self.assertIn(b"s-date-one", page)
        self.assertIn(b"s-show-past", page)

    def test_the_partner_filter_boxes_come_from_config(self):
        # #473: the page renders config.connection_types after Local and Zoom.
        page = self.client.get("/schedule").get_data(as_text=True)
        boxes = re.findall(r'data-conn="([\w-]+)"', page)
        self.assertEqual(boxes, ["all", "local", "zoom", "riverview", "oakmere"])
        self.assertIn("Show OAKMERE", page)
        self.assertIn("Classes with a Zoom link provided by Oakmere.", page)
        self.service.config.connection_types = ()
        page = self.client.get("/schedule").get_data(as_text=True)
        self.assertEqual(re.findall(r'data-conn="([\w-]+)"', page), ["all", "local", "zoom"])


if __name__ == "__main__":
    unittest.main()
