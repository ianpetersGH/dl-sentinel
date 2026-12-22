"""Scheduling API: validation, conflict detection, and destructive-edit guards.

Malformed bodies must come back as 400s naming the field, not 500s — these
endpoints are driven by hand-typed operator input, and a bad row here used to
reach the scheduler thread and kill it.
"""

import csv
import io
import json
import socket
import unittest
import zipfile
from datetime import datetime, timedelta

import sentinel
from sentinel import schedule_files
from sentinel.materialize import Materializer

from fixtures import WebTestCase, default_rooms, switch_device
from helpers import FakePexipConfig, TEST_API_TOKEN

TOKEN = "sekrit"


def _dates(offset_days=0, span_days=30):
    start = datetime.now() + timedelta(days=offset_days)
    return (start.strftime("%Y-%m-%d"),
            (start + timedelta(days=span_days)).strftime("%Y-%m-%d"))


class ScheduleApiTestCase(WebTestCase):
    csrf_token = TOKEN

    def devices(self):
        return default_rooms(sip=True) + [switch_device()]

    def setUp(self):
        super().setUp()
        self.bearer_client = self.app.test_client()
        self.start_date, self.end_date = _dates()

    def payload(self, **overrides):
        body = {
            "name": "Algebra 2",
            "vmr_alias": "12345@example.org",
            "start_time": "09:00",
            "end_time": "10:00",
            "days_of_week": "0,1,2,3,4",
            "start_date": self.start_date,
            "end_date": self.end_date,
            "participants": ["Room A", "Room B"],
        }
        body.update(overrides)
        return body

    def post(self, body=None, token=TOKEN, **overrides):
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post("/api/schedule/series",
                                json=self.payload(**overrides) if body is None else body,
                                headers=headers)


class ValidationTests(ScheduleApiTestCase):
    def test_valid_series_is_created_and_materialized(self):
        resp = self.post()
        self.assertEqual(resp.status_code, 201)
        series_id = resp.get_json()["id"]
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)
        occurrences = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertTrue(occurrences)
        self.assertTrue(all(o["series_id"] == series_id for o in occurrences))

    def test_participants_are_stored_as_a_json_list(self):
        self.post()
        stored = self.service.db.schedule.list_series()[0]["participants"]
        self.assertEqual(json.loads(stored), ["Room A", "Room B"])

    def test_days_of_week_is_normalized(self):
        self.post(days_of_week=[4, 0, 0, 2])
        self.assertEqual(self.service.db.schedule.list_series()[0]["days_of_week"], "0,2,4")

    def test_non_json_body_is_400(self):
        resp = self.client.post("/api/schedule/series", data="not json",
                                content_type="text/plain",
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 400)

    def test_missing_fields_are_400_naming_the_field(self):
        for field in ("name", "vmr_alias", "start_time", "end_time",
                      "start_date", "end_date"):
            body = self.payload()
            del body[field]
            resp = self.post(body=body)
            self.assertEqual(resp.status_code, 400, f"{field} should be required")
            self.assertIn(field, resp.get_json()["description"])

    def test_bad_time_and_date_formats_are_400(self):
        self.assertEqual(self.post(start_time="9am").status_code, 400)
        self.assertEqual(self.post(start_time="25:00").status_code, 400)
        self.assertEqual(self.post(start_date="01/15/2026").status_code, 400)
        self.assertEqual(self.post(start_date="2026-02-30").status_code, 400)

    def test_inverted_windows_are_400(self):
        self.assertEqual(self.post(start_time="10:00", end_time="09:00").status_code, 400)
        self.assertEqual(self.post(start_time="10:00", end_time="10:00").status_code, 400)
        self.assertEqual(
            self.post(start_date=self.end_date, end_date=self.start_date).status_code,
            400)

    def test_bad_days_of_week_is_400_not_a_500(self):
        # This is the value the materializer runs int() over on the scheduler
        # thread; it must never reach the database.
        for bad in ("not-a-day", "9", "-1", "", [], {"mon": True}):
            resp = self.post(days_of_week=bad)
            self.assertEqual(resp.status_code, 400, f"days_of_week={bad!r}")
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_unknown_or_non_codec_participants_are_400(self):
        self.assertEqual(self.post(participants=["Nope"]).status_code, 400)
        self.assertEqual(self.post(participants=["Switch"]).status_code, 400)
        self.assertEqual(self.post(participants=[]).status_code, 400)
        self.assertEqual(self.post(participants="Room A").status_code, 400)

    def test_editing_an_unknown_series_is_404(self):
        body = self.payload()
        body["id"] = 999
        self.assertEqual(self.post(body=body).status_code, 404)

    def test_non_integer_id_is_400(self):
        body = self.payload()
        body["id"] = "1"
        self.assertEqual(self.post(body=body).status_code, 400)


class AutoReconnectTests(ScheduleApiTestCase):
    """Per-class auto-reconnect toggle (#114)."""

    def _series(self, series_id):
        rows = self.client.get("/api/schedule/series").get_json()["series"]
        return next(s for s in rows if s["id"] == series_id)

    def test_a_new_class_has_auto_reconnect_on(self):
        series_id = self.post().get_json()["id"]
        self.assertIs(self._series(series_id)["auto_reconnect"], True)

    def test_a_body_without_the_field_still_means_on(self):
        # Every client that predates the toggle keeps the old behaviour.
        body = self.payload()
        body.pop("auto_reconnect", None)
        series_id = self.post(body=body).get_json()["id"]
        self.assertIs(self._series(series_id)["auto_reconnect"], True)

    def test_it_can_be_turned_off_at_creation(self):
        series_id = self.post(auto_reconnect=False).get_json()["id"]
        self.assertIs(self._series(series_id)["auto_reconnect"], False)

    def test_editing_a_series_flips_the_flag(self):
        series_id = self.post().get_json()["id"]
        body = self.payload(auto_reconnect=False)
        body["id"] = series_id
        self.assertEqual(self.post(body=body).status_code, 201)
        self.assertIs(self._series(series_id)["auto_reconnect"], False)

        body["auto_reconnect"] = True
        self.assertEqual(self.post(body=body).status_code, 201)
        self.assertIs(self._series(series_id)["auto_reconnect"], True)

    def test_a_non_boolean_is_a_400(self):
        resp = self.post(auto_reconnect="no")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("auto_reconnect", resp.get_json()["description"])

    def test_copy_carries_the_flag(self):
        series_id = self.post(auto_reconnect=False).get_json()["id"]
        resp = self.client.post(f"/api/schedule/series/{series_id}/copy",
                                headers={"X-CSRF-Token": TOKEN})
        self.assertIs(resp.get_json()["auto_reconnect"], False)


class LayoutTests(ScheduleApiTestCase):
    """Per-series VMR layout (#116)."""

    def _series(self, series_id):
        rows = self.client.get("/api/schedule/series").get_json()["series"]
        return next(s for s in rows if s["id"] == series_id)

    def test_a_new_class_has_no_explicit_layout(self):
        # null, not "": provisioning falls back to pexip.default_host_view,
        # which is what every series that predates the field does too.
        series_id = self.post().get_json()["id"]
        self.assertIsNone(self._series(series_id)["host_view"])

    def test_a_layout_round_trips(self):
        series_id = self.post(host_view="four_mains_zero_pips").get_json()["id"]
        self.assertEqual(self._series(series_id)["host_view"],
                         "four_mains_zero_pips")

    def test_clearing_the_layout_returns_to_the_default(self):
        series_id = self.post(host_view="four_mains_zero_pips").get_json()["id"]
        body = self.payload(host_view="")
        body["id"] = series_id
        self.assertEqual(self.post(body=body).status_code, 201)
        self.assertIsNone(self._series(series_id)["host_view"])

    def test_an_unknown_layout_is_a_400(self):
        resp = self.post(host_view="four_mains_zero_pip")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("four_mains_zero_pip", resp.get_json()["description"])

    def test_copy_carries_the_layout(self):
        series_id = self.post(host_view="four_mains_zero_pips").get_json()["id"]
        resp = self.client.post(f"/api/schedule/series/{series_id}/copy",
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.get_json()["host_view"], "four_mains_zero_pips")

    def test_the_option_cache_follows_a_pexip_swap(self):
        # #170: the cache used to live for the process's life, so a config
        # reload that added or repointed Pexip kept serving whatever was
        # cached first — here, the fallback from a Pexip-less start.
        before = self.client.get("/api/schedule/layouts").get_json()
        self.assertIn("four_mains_zero_pips",
                      [layout["value"] for layout in before["layouts"]])

        class _LayoutPexip:
            def get_layout_options(self):
                return [("brand_new_layout", "Brand new layout")]

        # What reload_config does on a pexip block change: swap the client.
        self.service.orchestrator.pexip = _LayoutPexip()
        after = self.client.get("/api/schedule/layouts").get_json()
        self.assertEqual([layout["value"] for layout in after["layouts"]],
                         ["brand_new_layout"])

        # And validation follows the same set — the new layout is accepted,
        # a fallback-only name from the stale set is not.
        self.assertEqual(self.post(host_view="brand_new_layout").status_code,
                         201)
        resp = self.post(vmr_alias="99999", start_time="11:00",
                         end_time="12:00", host_view="four_mains_zero_pips")
        self.assertEqual(resp.status_code, 400)

    def test_the_option_list_is_served_without_pexip_configured(self):
        # The dropdown must never come up empty just because the
        # Management Node is unreachable or not set up.
        data = self.client.get("/api/schedule/layouts").get_json()
        values = [layout["value"] for layout in data["layouts"]]
        self.assertIn("four_mains_zero_pips", values)
        self.assertTrue(all(layout["label"] for layout in data["layouts"]))
        self.assertEqual(data["default"], "")


class ConflictTests(ScheduleApiTestCase):
    def test_overlapping_room_is_a_conflict(self):
        self.assertEqual(self.post().status_code, 201)
        resp = self.post(name="Ecology", vmr_alias="99999@example.org",
                         participants=["Room A"])
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Room A", resp.get_json()["description"])

    def test_overlapping_vmr_is_a_conflict(self):
        self.assertEqual(self.post().status_code, 201)
        resp = self.post(name="Ecology", participants=["Room B"])
        self.assertEqual(resp.status_code, 409)
        self.assertIn("12345@example.org", resp.get_json()["description"])

    def test_no_conflict_when_times_do_not_overlap(self):
        self.assertEqual(self.post().status_code, 201)
        resp = self.post(name="Ecology", vmr_alias="99999@example.org",
                         start_time="10:00", end_time="11:00")
        self.assertEqual(resp.status_code, 201)

    def test_no_conflict_when_days_do_not_overlap(self):
        self.assertEqual(self.post(days_of_week="0,1").status_code, 201)
        resp = self.post(name="Ecology", vmr_alias="99999@example.org",
                         days_of_week="3,4")
        self.assertEqual(resp.status_code, 201)

    def test_editing_a_series_does_not_conflict_with_itself(self):
        series_id = self.post().get_json()["id"]
        body = self.payload(name="Algebra 2 (moved)")
        body["id"] = series_id
        self.assertEqual(self.post(body=body).status_code, 201)


class SoftDeleteTests(ScheduleApiTestCase):
    def _delete(self, series_id):
        return self.client.delete(f"/api/schedule/series/{series_id}",
                                  headers={"X-CSRF-Token": TOKEN})

    def _fire_one_occurrence(self, series_id):
        occ = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]
        self.service.db.schedule.update_occurrence_status(
            occ["occurrence_id"], "completed", session_id=1)
        return occ["occurrence_id"]

    def test_delete_retires_the_series_and_hides_it(self):
        series_id = self.post().get_json()["id"]
        self.assertEqual(self._delete(series_id).status_code, 200)
        self.assertEqual(self.service.db.schedule.list_series(), [])
        # The row survives so history can still resolve its name.
        self.assertEqual(len(self.service.db.schedule.list_series(include_inactive=True)), 1)

    def test_delete_cancels_future_classes_but_keeps_fired_history(self):
        series_id = self.post().get_json()["id"]
        fired = self._fire_one_occurrence(series_id)
        before = len(self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01"))

        resp = self._delete(series_id)
        self.assertEqual(resp.get_json()["cancelled_occurrences"], before - 1)

        remaining = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertEqual([o["occurrence_id"] for o in remaining], [fired])
        # A hard delete used to erase this along with the series.
        self.assertEqual(remaining[0]["name"], "Algebra 2")

    def test_delete_leaves_a_class_on_air_running(self):
        series_id = self.post().get_json()["id"]
        occ = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]
        self.service.db.schedule.update_occurrence_status(
            occ["occurrence_id"], "active", session_id=1)

        resp = self._delete(series_id)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("on air", resp.get_json()["note"])
        # The scheduler still needs this row to hang the call up.
        still_live = self.service.db.schedule.get_pending_occurrences_for_day(occ["date"])
        self.assertEqual([o["occurrence_id"] for o in still_live],
                         [occ["occurrence_id"]])

    def test_retired_series_is_not_materialized_again(self):
        series_id = self.post().get_json()["id"]
        self._delete(series_id)
        Materializer(self.service.db).run()
        self.assertEqual(self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01"), [])

    def test_retired_series_does_not_block_a_new_one(self):
        series_id = self.post().get_json()["id"]
        self._delete(series_id)
        # Same rooms, same VMR, same slot — no longer a conflict.
        self.assertEqual(self.post().status_code, 201)

    def test_retired_series_cannot_be_edited_or_deleted_again(self):
        series_id = self.post().get_json()["id"]
        self._delete(series_id)
        body = self.payload()
        body["id"] = series_id
        self.assertEqual(self.post(body=body).status_code, 404)
        self.assertEqual(self._delete(series_id).status_code, 404)

    def test_delete_unknown_series_is_404(self):
        self.assertEqual(self._delete(999).status_code, 404)


class CopySeriesTests(ScheduleApiTestCase):
    """Copy returns a pre-filled body, creates
    nothing, and the same body must be submittable straight to the create
    endpoint."""

    def _copy(self, series_id, token=TOKEN):
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post(f"/api/schedule/series/{series_id}/copy",
                                headers=headers)

    def test_copy_is_prefilled_and_suffixed_but_creates_nothing(self):
        series_id = self.post().get_json()["id"]
        resp = self._copy(series_id)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["name"], "Algebra 2 (copy)")
        self.assertEqual(body["vmr_alias"], "12345@example.org")
        self.assertEqual(body["participants"], ["Room A", "Room B"])
        self.assertNotIn("id", body)
        # Nothing was created — still exactly the one series from setUp.
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)

    def test_the_copy_body_conflicts_at_the_same_slot(self):
        series_id = self.post().get_json()["id"]
        copy_body = self._copy(series_id).get_json()
        # Same rooms, same VMR, same slot — submitting the copy unedited
        # must hit the same conflict check a hand-typed duplicate would.
        resp = self.post(body=copy_body)
        self.assertEqual(resp.status_code, 409)

    def test_the_copy_body_creates_cleanly_once_the_period_changes(self):
        series_id = self.post().get_json()["id"]
        copy_body = self._copy(series_id).get_json()
        copy_body["start_time"] = "13:00"
        copy_body["end_time"] = "14:00"
        resp = self.post(body=copy_body)
        self.assertEqual(resp.status_code, 201)
        names = sorted(s["name"] for s in self.service.db.schedule.list_series())
        self.assertEqual(names, ["Algebra 2", "Algebra 2 (copy)"])

    def test_copying_a_retired_series_still_works(self):
        series_id = self.post().get_json()["id"]
        self.client.delete(f"/api/schedule/series/{series_id}",
                          headers={"X-CSRF-Token": TOKEN})
        resp = self._copy(series_id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["name"], "Algebra 2 (copy)")

    def test_copy_unknown_series_is_404(self):
        self.assertEqual(self._copy(999).status_code, 404)

    def test_copy_requires_a_token(self):
        series_id = self.post().get_json()["id"]
        self.assertEqual(self._copy(series_id, token=None).status_code, 403)


class ExceptionDayTests(ScheduleApiTestCase):
    def test_adding_an_exception_cancels_pending_classes_and_says_how_many(self):
        self.post()
        target = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]["date"]
        resp = self.client.post("/api/schedule/exceptions",
                                json={"date": target, "reason": "Snow day"},
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["cancelled_occurrences"], 1)
        self.assertEqual(self.service.db.schedule.get_occurrences(target, target), [])

    def test_bad_exception_date_is_400(self):
        resp = self.client.post("/api/schedule/exceptions",
                                json={"date": "tomorrow"},
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 400)

    def test_removing_an_exception_day_restores_the_classes_it_cancelled(self):
        # #49: adding an exception deletes the day's occurrences, so removing
        # it has to re-materialize — otherwise the classes stay gone until the
        # next daily pass, or forever if the date has already fallen inside
        # the horizon that pass has covered.
        self.post()
        target = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]["date"]
        before = len(self.service.db.schedule.get_occurrences(target, target))
        self.client.post("/api/schedule/exceptions",
                         json={"date": target, "reason": "Snow day"},
                         headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(self.service.db.schedule.get_occurrences(target, target), [])

        resp = self.client.delete(f"/api/schedule/exceptions/{target}",
                                  headers={"X-CSRF-Token": TOKEN})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.service.db.schedule.get_occurrences(target, target)),
                         before)

    def test_exception_days_are_listed(self):
        self.client.post("/api/schedule/exceptions",
                         json={"date": "2026-12-25", "reason": "Christmas"},
                         headers={"X-CSRF-Token": TOKEN})
        data = self.client.get("/api/schedule/exceptions").get_json()
        self.assertEqual(data["exceptions"]["2026-12-25"], "Christmas")


class OccurrenceReadTests(ScheduleApiTestCase):
    def test_occurrences_endpoint_reports_materialized_classes(self):
        self.post()
        data = self.client.get(
            f"/api/schedule/occurrences?from={self.start_date}"
            f"&to={self.end_date}").get_json()
        self.assertTrue(data["occurrences"])
        first = data["occurrences"][0]
        self.assertEqual(first["name"], "Algebra 2")
        self.assertEqual(first["status"], "pending")

    def test_bad_range_is_400(self):
        resp = self.client.get("/api/schedule/occurrences?from=nope")
        self.assertEqual(resp.status_code, 400)


class CancelOccurrenceTests(ScheduleApiTestCase):
    """Calling off one class on one date (#312).

    The route writes a rule, not a deletion, so the assertions here are
    about the rule surviving — a materialization pass, a series edit, and
    the scheduler's own idea of what it may dial.
    """

    def _occurrence(self, series_id=None, index=0):
        rows = self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        if series_id is not None:
            rows = [r for r in rows if r["series_id"] == series_id]
        return rows[index]

    def _cancel(self, occurrence_id, reason="field trip", token=TOKEN):
        return self.client.post(
            f"/api/schedule/occurrences/{occurrence_id}/cancel",
            json={"reason": reason},
            headers={"X-CSRF-Token": token} if token else {})

    def _restore(self, occurrence_id, token=TOKEN):
        return self.client.delete(
            f"/api/schedule/occurrences/{occurrence_id}/cancel",
            headers={"X-CSRF-Token": token} if token else {})

    def _status(self, occurrence_id):
        return next(r["status"] for r in
                    self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
                    if r["occurrence_id"] == occurrence_id)

    def test_cancel_marks_the_occurrence_and_records_the_rule(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        resp = self._cancel(occ["occurrence_id"])
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "cancelled")
        self.assertEqual(body["series_id"], series_id)
        self.assertEqual(body["date"], occ["date"])
        self.assertEqual(self._status(occ["occurrence_id"]), "cancelled")
        self.assertEqual(
            [(c["series_id"], c["date"], c["reason"])
             for c in self.service.db.schedule.get_cancellations()],
            [(series_id, occ["date"], "field trip")])

    def test_the_reason_reaches_every_occurrence_reader(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"], "field trip")
        feed = self.client.get(
            f"/api/schedule/occurrences?from={occ['date']}&to={occ['date']}"
        ).get_json()["occurrences"]
        row = next(r for r in feed if r["occurrence_id"] == occ["occurrence_id"])
        self.assertEqual(row["cancel_reason"], "field trip")
        detail = self.client.get(
            f"/api/schedule/occurrences/{occ['occurrence_id']}").get_json()
        self.assertEqual(detail["cancel_reason"], "field trip")

    def test_cancelling_twice_is_idempotent(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        resp = self._cancel(occ["occurrence_id"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "cancelled")
        self.assertEqual(len(self.service.db.schedule.get_cancellations()), 1)

    def test_cancel_survives_a_materialization_pass(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        Materializer(self.service.db).run()
        self.assertEqual(self._status(occ["occurrence_id"]), "cancelled")

    def test_cancel_survives_a_series_edit(self):
        # The edit deletes the future rows, cancelled ones included; the
        # rule is what puts the cancellation back on the regenerated row.
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        body = self.payload(start_time="10:15", end_time="11:15")
        body["id"] = series_id
        self.assertEqual(self.post(body=body).status_code, 201)
        rows = [r for r in self.service.db.schedule.get_occurrences(occ["date"], occ["date"])
                if r["series_id"] == series_id]
        self.assertEqual([r["status"] for r in rows], ["cancelled"])
        self.assertEqual(rows[0]["start_time"], "10:15")

    def test_the_scheduler_never_sees_a_cancelled_class(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        due = self.service.db.schedule.get_pending_occurrences_for_day(occ["date"])
        self.assertEqual([o["occurrence_id"] for o in due], [])

    def test_a_class_on_air_is_refused(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self.service.db.schedule.update_occurrence_status(
            occ["occurrence_id"], "active", session_id=1)
        resp = self._cancel(occ["occurrence_id"])
        self.assertEqual(resp.status_code, 409)
        self.assertIn("End class", resp.get_json()["description"])
        self.assertEqual(self.service.db.schedule.get_cancellations(), [])

    def test_a_finished_class_is_refused(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self.service.db.schedule.update_occurrence_status(
            occ["occurrence_id"], "completed", session_id=1)
        self.assertEqual(self._cancel(occ["occurrence_id"]).status_code, 409)

    def test_unknown_occurrence_is_404(self):
        self.assertEqual(self._cancel(999).status_code, 404)
        self.assertEqual(self._restore(999).status_code, 404)

    def test_a_long_reason_is_400(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        resp = self._cancel(occ["occurrence_id"], reason="x" * 500)
        self.assertEqual(resp.status_code, 400)

    def test_the_reason_is_optional(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        resp = self.client.post(
            f"/api/schedule/occurrences/{occ['occurrence_id']}/cancel",
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.service.db.schedule.get_cancellations()[0]["reason"], "")

    def test_restore_puts_the_class_back(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        resp = self._restore(occ["occurrence_id"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "pending")
        self.assertEqual(self._status(occ["occurrence_id"]), "pending")
        self.assertEqual(self.service.db.schedule.get_cancellations(), [])

    def test_restore_returns_a_paused_series_to_paused(self):
        series_id = self.post(paused=True).get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        resp = self._restore(occ["occurrence_id"])
        self.assertEqual(resp.get_json()["status"], "paused")
        self.assertEqual(self._status(occ["occurrence_id"]), "paused")

    def test_restoring_something_that_is_not_cancelled_is_409(self):
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self.assertEqual(self._restore(occ["occurrence_id"]).status_code, 409)

    def test_a_past_date_cannot_be_restored(self):
        # The stale sweep would mark it missed, which is a worse record
        # than the cancellation it replaced.
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        self._cancel(occ["occurrence_id"])
        self.service.db.conn.execute(
            "UPDATE occurrences SET date = '2000-01-01' WHERE id = ?",
            (occ["occurrence_id"],))
        self.service.db.conn.commit()
        resp = self._restore(occ["occurrence_id"])
        self.assertEqual(resp.status_code, 400)

    def test_both_routes_accept_the_bearer_token(self):
        # Scheduling authority, like the exception-day routes: an agent
        # that can call off the whole district can call off one class.
        series_id = self.post().get_json()["id"]
        occ = self._occurrence(series_id)
        headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        resp = self.bearer_client.post(
            f"/api/schedule/occurrences/{occ['occurrence_id']}/cancel",
            json={"reason": "assembly"}, headers=headers)
        self.assertEqual(resp.status_code, 200)
        resp = self.bearer_client.delete(
            f"/api/schedule/occurrences/{occ['occurrence_id']}/cancel",
            headers=headers)
        self.assertEqual(resp.status_code, 200)


class CalendarPayloadTests(ScheduleApiTestCase):
    """What the calendar grid draws itself from. The occurrence feed carries
    the geometry so the browser never does DST arithmetic."""

    def _occurrences(self):
        return self.client.get(
            f"/api/schedule/occurrences?from={self.start_date}"
            f"&to={self.end_date}").get_json()

    def test_participants_come_back_as_a_list_not_a_json_string(self):
        self.post()
        first = self._occurrences()["occurrences"][0]
        self.assertEqual(first["participants"], ["Room A", "Room B"])

    def test_series_and_occurrences_carry_their_connection_type(self):
        # The schedule view filters on this (#326); deriving it server-side
        # keeps the calendar and the Classes list from disagreeing.
        self.post()
        riverview = self.service.db.schedule.create_external_destination(
            "RIVERVIEW 712345672", "712345672@vc.riverview.example")
        resp = self.post(name="French 4", vmr_alias="",
                         destination_kind="external",
                         external_destination_id=riverview,
                         external_mode="direct",
                         participants=["Room A"], start_time="11:00",
                         end_time="12:00")
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        series = self.client.get("/api/schedule/series").get_json()["series"]
        self.assertEqual({s["name"]: s["connection_type"] for s in series},
                         {"Algebra 2": "local", "French 4": "riverview"})
        types = {o["name"]: o["connection_type"]
                 for o in self._occurrences()["occurrences"]}
        self.assertEqual(types, {"Algebra 2": "local", "French 4": "riverview"})

    def test_display_names_map_rides_the_occurrence_feed(self):
        # The calendar abbreviates column heads from config, not from a list
        # compiled into the JavaScript (issue #101).
        self.service.config.display_names = {"Brookside": "AND"}
        data = self._occurrences()
        self.assertEqual(data["display_names"], {"Brookside": "AND"})

    def test_display_names_default_to_an_empty_map(self):
        data = self._occurrences()
        self.assertEqual(data["display_names"], {})

    def test_series_participants_are_a_list_too(self):
        self.post()
        series = self.client.get("/api/schedule/series").get_json()["series"][0]
        self.assertEqual(series["participants"], ["Room A", "Room B"])

    def test_start_and_end_minutes_are_past_local_midnight(self):
        self.post()
        first = self._occurrences()["occurrences"][0]
        self.assertEqual(first["start_min"], 9 * 60)      # 09:00
        self.assertEqual(first["end_min"], 10 * 60)       # 10:00

    def test_the_window_and_zone_travel_with_the_occurrences(self):
        self.post()
        data = self._occurrences()
        self.assertEqual(data["timezone"], self.service.config.timezone)
        self.assertEqual(data["view"]["day_start_min"], 420)    # 07:00
        self.assertEqual(data["view"]["day_end_min"], 1020)     # 17:00
        self.assertEqual(data["dial_lead_sec"], 0)

    def test_the_window_follows_configuration(self):
        self.service.config.schedule_day_start = "06:30"
        self.service.config.schedule_day_end = "18:00"
        self.post()
        view = self._occurrences()["view"]
        self.assertEqual(view["day_start_min"], 390)
        self.assertEqual(view["day_end_min"], 1080)

    def test_the_existing_occurrence_fields_are_untouched(self):
        # The additions are additive: the list view reads these same rows.
        self.post()
        first = self._occurrences()["occurrences"][0]
        for key in ("occurrence_id", "date", "status", "name", "vmr_alias",
                    "start_time", "end_time", "series_id"):
            self.assertIn(key, first)


class CsvImportWebTests(ScheduleApiTestCase):
    """Over the actual HTTP surface: the dry-run
    endpoint must write nothing, and commit must only proceed with a
    confirm_token that matches the exact bytes just reviewed."""

    def _row(self, name="Algebra 2", vmr="12345", start="09:00", end="09:45",
             days="0,1,2,3,4", date="", start_date=None, end_date=None,
             participants="Room A;Room B"):
        return [name, vmr, start, end, days, date,
               start_date or self.start_date, end_date or self.end_date,
               participants]

    def _csv(self, *rows):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["name", "vmr_alias", "start_time", "end_time",
                         "days_of_week", "date", "start_date", "end_date",
                         "participants"])
        for r in rows:
            writer.writerow(r)
        return buf.getvalue()

    def _upload(self, path, csv_body, token=TOKEN, extra_form=None,
                bearer=False):
        if bearer:
            headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
            client = self.bearer_client
        else:
            headers = {"X-CSRF-Token": token} if token else {}
            client = self.client
        data = {"file": (io.BytesIO(csv_body.encode()), "import.csv")}
        if extra_form:
            data.update(extra_form)
        return client.post(path, data=data, headers=headers,
                           content_type="multipart/form-data")

    def test_template_download(self):
        resp = self.client.get("/api/schedule/import/template")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/csv")
        self.assertIn("name,vmr_alias", resp.get_data(as_text=True))

    def test_dry_run_returns_a_confirm_token_and_writes_nothing(self):
        resp = self._upload("/api/schedule/import/dry-run", self._csv(self._row()))
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["valid"])
        self.assertIn("confirm_token", body)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_dry_run_requires_a_token(self):
        resp = self._upload("/api/schedule/import/dry-run", self._csv(self._row()),
                            token=None)
        self.assertEqual(resp.status_code, 403)

    def test_invalid_rows_do_not_get_a_confirm_token(self):
        resp = self._upload("/api/schedule/import/dry-run",
                            self._csv(self._row(participants="Nope")))
        body = resp.get_json()
        self.assertFalse(body["valid"])
        self.assertNotIn("confirm_token", body)

    def test_commit_without_a_matching_token_is_400(self):
        resp = self._upload("/api/schedule/import/commit", self._csv(self._row()),
                            extra_form={"confirm_token": "bogus"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_commit_with_the_right_token_creates_and_materializes(self):
        body_text = self._csv(self._row())
        dry = self._upload("/api/schedule/import/dry-run", body_text).get_json()
        resp = self._upload("/api/schedule/import/commit", body_text,
                            extra_form={"confirm_token": dry["confirm_token"]})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)
        self.assertTrue(self.service.db.schedule.get_occurrences("2000-01-01", "2100-01-01"))

    def test_bearer_can_dry_run_and_commit_without_a_session_or_csrf(self):
        body_text = self._csv(self._row())
        dry_response = self._upload(
            "/api/schedule/import/dry-run", body_text, bearer=True)
        self.assertEqual(dry_response.status_code, 200)
        dry = dry_response.get_json()
        response = self._upload(
            "/api/schedule/import/commit", body_text, bearer=True,
            extra_form={"confirm_token": dry["confirm_token"]})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)
        self.assertIsNone(self.bearer_client.get_cookie("session"))

    def test_commit_rejects_a_token_for_different_content(self):
        dry = self._upload("/api/schedule/import/dry-run",
                           self._csv(self._row())).get_json()
        different = self._csv(self._row(name="Something Else"))
        resp = self._upload("/api/schedule/import/commit", different,
                            extra_form={"confirm_token": dry["confirm_token"]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_commit_requires_a_token(self):
        resp = self._upload("/api/schedule/import/commit", self._csv(self._row()),
                            token=None, extra_form={"confirm_token": "x"})
        self.assertEqual(resp.status_code, 403)


class VmrSyncOnWriteTests(ScheduleApiTestCase):
    """Issue #31: creating a series (or bulk-importing) used to materialize
    real occurrences right away but leave VMR provisioning to the
    scheduler's own once-a-day sync_vmrs pass — a same-day class could fire
    with no Pexip conference to dial into for up to 24h. Both write paths
    now reconcile VMRs immediately, reusing that same tested logic."""

    def setUp(self):
        super().setUp()
        self.fake_pexip = FakePexipConfig(retain_created=True)
        self.service.orchestrator.pexip = self.fake_pexip

    def test_creating_a_series_provisions_its_missing_vmr_immediately(self):
        resp = self.post(vmr_alias="55501@example.org")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.fake_pexip.created,
                         [("Algebra 2", ["55501@example.org"])])

    def test_an_alias_that_already_exists_on_pexip_is_not_recreated(self):
        self.fake_pexip.conferences = [{"aliases": ["55501@example.org"]}]
        resp = self.post(vmr_alias="55501@example.org")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.fake_pexip.created, [])

    def test_without_pexip_configured_series_creation_still_succeeds(self):
        self.service.orchestrator.pexip = None
        resp = self.post(vmr_alias="55501@example.org")
        self.assertEqual(resp.status_code, 201)


class VmrApiTests(ScheduleApiTestCase):
    """GUI-driven VMR management (#34) — the VMR is a declared entity now,
    not a string someone typed into the series form and hoped for."""

    def setUp(self):
        super().setUp()
        self.fake_pexip = FakePexipConfig(retain_created=True)
        self.service.orchestrator.pexip = self.fake_pexip

    def vmr(self, token=TOKEN, **fields):
        body = {"name": "Spanish II", "alias": "60001"}
        body.update(fields)
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post("/api/vmrs", json=body, headers=headers)

    def test_creating_a_vmr_provisions_it(self):
        resp = self.vmr(pin="4821")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.fake_pexip.created, [("Spanish II", ["60001"])])
        self.assertEqual(self.fake_pexip.created_pins, [("Spanish II", "4821")])

    def test_a_write_needs_the_token(self):
        self.assertEqual(self.vmr(token=None).status_code, 403)
        self.assertEqual(self.vmr(token="wrong").status_code, 403)
        self.assertEqual(self.service.db.schedule.list_vmrs(), [])

    def test_alias_must_be_numeric(self):
        resp = self.vmr(alias="spanish-2")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("numeric", resp.get_json()["description"])

    def test_pin_must_be_digits_of_a_usable_length(self):
        self.assertEqual(self.vmr(pin="abcd").status_code, 400)
        self.assertEqual(self.vmr(pin="12").status_code, 400)

    def test_a_blank_pin_means_no_pin(self):
        self.assertEqual(self.vmr(pin="").status_code, 201)
        self.assertEqual(self.fake_pexip.created_pins, [("Spanish II", None)])

    def test_duplicate_alias_is_409(self):
        self.assertEqual(self.vmr().status_code, 201)
        resp = self.vmr(name="Something Else")
        self.assertEqual(resp.status_code, 409)

    def test_the_pin_is_never_sent_back_to_the_browser(self):
        self.vmr(pin="4821")
        row = self.client.get("/api/vmrs").get_json()["vmrs"][0]
        self.assertTrue(row["has_pin"])
        self.assertNotIn("pin", row)

    def test_listing_reports_provision_state_and_class_count(self):
        self.vmr()
        self.post(vmr_alias="60001")
        rows = self.client.get("/api/vmrs").get_json()["vmrs"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provision_state"], "created")
        self.assertEqual(rows[0]["series"], 1)
        self.assertTrue(rows[0]["managed"])
        self.assertNotIn("lifecycle", rows[0])

    def test_the_listing_suggests_a_free_alias(self):
        # So building a room does not start with reading the Pexip console
        # to find a number nobody is using (#31).
        from sentinel.constants import CLASS_VMR_ALIAS_BASE
        base = str(CLASS_VMR_ALIAS_BASE)
        self.assertEqual(
            self.client.get("/api/vmrs").get_json()["suggested_alias"], base)
        self.vmr(alias=base)
        self.assertEqual(
            self.client.get("/api/vmrs").get_json()["suggested_alias"],
            str(CLASS_VMR_ALIAS_BASE + 1))

    def test_a_suggested_alias_never_collides_with_an_import(self):
        # The importer allocates from its own band (#122); the two must not
        # be able to meet in the middle.
        from sentinel.constants import (CLASS_VMR_ALIAS_BASE,
                                        IMPORT_VMR_ALIAS_BASE)
        self.assertLess(CLASS_VMR_ALIAS_BASE, IMPORT_VMR_ALIAS_BASE)

    def test_a_retired_class_does_not_free_its_alias_for_reuse(self):
        # The conference may still exist on the Management Node; handing the
        # number to a new class would put two courses in one room.
        from sentinel.constants import CLASS_VMR_ALIAS_BASE
        base = str(CLASS_VMR_ALIAS_BASE)
        vid = self.vmr(alias=base).get_json()["id"]
        self.client.delete(f"/api/vmrs/{vid}",
                           headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(
            self.client.get("/api/vmrs").get_json()["suggested_alias"],
            str(CLASS_VMR_ALIAS_BASE + 1))

    def test_an_alias_only_a_series_knows_about_is_listed_as_unmanaged(self):
        # Imported classes and everything created before this table — the
        # screen shows the whole picture, not just the rows it owns.
        self.post(vmr_alias="70001")
        rows = self.client.get("/api/vmrs").get_json()["vmrs"]
        self.assertEqual([(r["alias"], r["managed"], r["series"])
                          for r in rows], [("70001", False, 1)])
        self.assertNotIn("lifecycle", rows[0])

    def test_editing_renames_without_touching_the_alias(self):
        vid = self.vmr().get_json()["id"]
        resp = self.client.post("/api/vmrs",
                                json={"id": vid, "name": "Spanish III"},
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.service.db.schedule.get_vmr(vid)["name"], "Spanish III")
        # Reaches Pexip through the materialize the write triggers (#56).
        self.assertEqual(self.fake_pexip.updates,
                         [(1, {"name": "Spanish III"})])

    def test_an_omitted_pin_on_an_edit_leaves_it_alone(self):
        # The PIN is never sent back to the page, so the form's empty PIN
        # box must not read as "clear it" — a rename used to un-PIN the room.
        vid = self.vmr(pin="4821").get_json()["id"]
        self.client.post("/api/vmrs", json={"id": vid, "name": "Spanish III"},
                         headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(self.service.db.schedule.get_vmr(vid)["pin"], "4821")

    def test_an_explicit_null_pin_clears_it(self):
        vid = self.vmr(pin="4821").get_json()["id"]
        self.client.post("/api/vmrs",
                         json={"id": vid, "name": "Spanish II", "pin": None},
                         headers={"X-CSRF-Token": TOKEN})
        self.assertIsNone(self.service.db.schedule.get_vmr(vid)["pin"])

    def test_the_alias_cannot_be_changed(self):
        vid = self.vmr().get_json()["id"]
        resp = self.client.post(
            "/api/vmrs",
            json={"id": vid, "name": "Spanish II", "alias": "60002"},
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("cannot be changed", resp.get_json()["description"])

    def test_editing_an_unknown_vmr_is_404(self):
        resp = self.client.post("/api/vmrs", json={"id": 999, "name": "X"},
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 404)

    def test_retiring_deletes_the_room_on_pexip(self):
        vid = self.vmr().get_json()["id"]
        resp = self.client.delete(f"/api/vmrs/{vid}",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.fake_pexip.deleted, ["1"])
        self.assertEqual(self.service.db.schedule.list_vmrs(), [])
        self.assertIsNotNone(self.service.db.schedule.get_vmr(vid))   # soft delete

    def test_retiring_a_vmr_a_class_still_dials_is_refused(self):
        vid = self.vmr().get_json()["id"]
        self.post(vmr_alias="60001")
        resp = self.client.delete(f"/api/vmrs/{vid}",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Algebra 2", resp.get_json()["description"])
        self.assertEqual(self.fake_pexip.deleted, [])

    def test_a_retired_class_does_not_block_retiring_its_vmr(self):
        vid = self.vmr().get_json()["id"]
        sid = self.post(vmr_alias="60001").get_json()["id"]
        self.client.delete(f"/api/schedule/series/{sid}",
                           headers={"X-CSRF-Token": TOKEN})
        resp = self.client.delete(f"/api/vmrs/{vid}",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)

    def test_a_pexip_delete_failure_still_retires_the_row(self):
        # Leaving it active would have the materializer recreate the room
        # on its next pass, against the operator's stated intent.
        self.fake_pexip.delete_error = "403 forbidden"
        vid = self.vmr().get_json()["id"]
        resp = self.client.delete(f"/api/vmrs/{vid}",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("403 forbidden", resp.get_json()["note"])
        self.assertEqual(self.service.db.schedule.list_vmrs(), [])

    def test_retiring_an_unknown_vmr_is_404(self):
        resp = self.client.delete("/api/vmrs/999",
                                  headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 404)

    def test_without_pexip_configured_a_vmr_can_still_be_declared(self):
        self.service.orchestrator.pexip = None
        resp = self.vmr()
        self.assertEqual(resp.status_code, 201)
        rows = self.client.get("/api/vmrs").get_json()["vmrs"]
        self.assertEqual(rows[0]["provision_state"], "pending")


class CsvImportVmrSyncTests(CsvImportWebTests):
    def setUp(self):
        super().setUp()
        self.fake_pexip = FakePexipConfig(retain_created=True)
        self.service.orchestrator.pexip = self.fake_pexip

    def test_commit_provisions_missing_vmrs_immediately(self):
        body_text = self._csv(self._row(vmr="55501@example.org"))
        dry = self._upload("/api/schedule/import/dry-run", body_text).get_json()
        resp = self._upload("/api/schedule/import/commit", body_text,
                            extra_form={"confirm_token": dry["confirm_token"]})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.fake_pexip.created,
                         [("Algebra 2", ["55501@example.org"])])


class JunctionImportWebTests(ScheduleApiTestCase):
    """DL Junction course-export import (#122) over HTTP: same dry-run then
    confirm_token contract as the hand-typed importer, plus the site
    question the export makes unavoidable."""

    COLUMNS = ["Course Name", "BOCES", "Active", "Semester", "Start Time",
               "End Time", "Time Status", "Course Type", "Department",
               "Teacher", "Max Student Enrollment", "Credits HS",
               "Credits College", "Start Date", "End Date", "Comments",
               "Student Grade Level", "Textbook", "Textbook Edition",
               "textbook_publisher", "Prerequisites", "Additional Equipment",
               "Course Year", "Host Site", "Host Site Enrollment",
               "Receive Site", "Enrollment Number"]

    def _export(self, name="Algebra 2", host="Room A", receive="Room B",
                time_status="proposed"):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(self.COLUMNS)
        writer.writerow([name, "Local", "Active", "Full Year", "8:03 am",
                         "8:48 am", time_status, "Interactive Video", "Math",
                         "J. Rivera", "20", "1", "", self.start_date,
                         self.end_date, "", "9-12", "", "", "", "", "",
                         "2026-2027", host, "12", receive, "8"])
        return buf.getvalue()

    def _upload(self, path, body, token=TOKEN, extra_form=None, bearer=False):
        if bearer:
            headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
            client = self.bearer_client
        else:
            headers = {"X-CSRF-Token": token} if token else {}
            client = self.client
        data = {"file": (io.BytesIO(body.encode()), "courses.csv")}
        if extra_form:
            data.update(extra_form)
        return client.post(path, data=data, headers=headers,
                           content_type="multipart/form-data")

    def test_dry_run_writes_nothing_and_returns_a_confirm_token(self):
        resp = self._upload("/api/schedule/import/junction/dry-run",
                            self._export())
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["valid"], body)
        self.assertIn("confirm_token", body)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_dry_run_requires_a_token(self):
        resp = self._upload("/api/schedule/import/junction/dry-run",
                            self._export(), token=None)
        self.assertEqual(resp.status_code, 403)

    def test_hide_proposed_skips_the_proposed_rows(self):
        resp = self._upload(
            "/api/schedule/import/junction/dry-run?include_proposed=false",
            self._export())
        body = resp.get_json()
        self.assertEqual(body["rows"][0]["status"], "skipped")
        # Nothing left to import, so there is nothing to commit either.
        self.assertFalse(body["valid"])

    def test_commit_creates_the_class_and_materializes_it(self):
        body_text = self._export()
        dry = self._upload("/api/schedule/import/junction/dry-run",
                           body_text).get_json()
        resp = self._upload("/api/schedule/import/junction/commit", body_text,
                            extra_form={"confirm_token": dry["confirm_token"]})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)
        self.assertTrue(self.service.db.schedule.get_occurrences("2000-01-01",
                                                                 "2100-01-01"))

    def test_bearer_can_dry_run_and_commit_without_a_session_or_csrf(self):
        body_text = self._export()
        dry_response = self._upload(
            "/api/schedule/import/junction/dry-run", body_text, bearer=True)
        self.assertEqual(dry_response.status_code, 200)
        dry = dry_response.get_json()
        response = self._upload(
            "/api/schedule/import/junction/commit", body_text, bearer=True,
            extra_form={"confirm_token": dry["confirm_token"]})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(self.service.db.schedule.list_series()), 1)
        self.assertIsNone(self.bearer_client.get_cookie("session"))

    def test_commit_without_a_matching_token_is_400(self):
        resp = self._upload("/api/schedule/import/junction/commit",
                            self._export(),
                            extra_form={"confirm_token": "bogus"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_an_unknown_site_is_answered_once_and_remembered(self):
        text = self._export(receive="University of Brightview")
        first = self._upload("/api/schedule/import/junction/dry-run",
                             text).get_json()
        self.assertFalse(first["valid"])
        self.assertEqual(first["unresolved_sites"], ["University of Brightview"])

        saved = self.client.post(
            "/api/schedule/import/junction/sites",
            json={"site": "University of Brightview",
                  "zoom": {"meeting_id": "12345678901"}},
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(saved.get_json()["destination"],
                         "12345678901@zoomcrc.com")

        second = self._upload("/api/schedule/import/junction/dry-run",
                              text).get_json()
        self.assertTrue(second["valid"], second)

    def test_a_sites_regional_crc_host_is_kept(self):
        """The site answer is frozen into every series the import touches
        (#291), so a rewritten host here is a whole term of classes
        dialling a CRC that is not the professor's."""
        saved = self.client.post(
            "/api/schedule/import/junction/sites",
            json={"site": "OAKMERE", "zoom": {"meeting_id": "12345678901",
                                           "domain": "eu01.zoomcrc.com"}},
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(saved.get_json()["destination"],
                         "12345678901@eu01.zoomcrc.com")

    def test_a_site_answered_with_a_host_that_is_not_a_crc_is_400(self):
        response = self.client.post(
            "/api/schedule/import/junction/sites",
            json={"site": "OAKMERE", "zoom": {"meeting_id": "12345678901",
                                           "domain": "evil.example"}},
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(response.status_code, 400)
        self.assertIn("zoomcrc.com", response.get_json()["description"])

    def test_saving_a_site_requires_a_token_and_a_destination(self):
        anon = self.client.post("/api/schedule/import/junction/sites",
                                json={"site": "X", "destination": "y@z"})
        self.assertEqual(anon.status_code, 403)
        bad = self.client.post("/api/schedule/import/junction/sites",
                               json={"site": "X", "destination": ""},
                               headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(bad.status_code, 400)


class ScheduleOccurrencesScorecardTests(ScheduleApiTestCase):
    def test_occurrences_endpoint_returns_room_scorecard_and_worst_decile_rooms(self):
        resp = self.client.get(f"/api/schedule/occurrences?from={self.start_date}&to={self.start_date}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("room_scorecard", data)
        self.assertIn("worst_decile_rooms", data)
        self.assertIsInstance(data["room_scorecard"], dict)
        self.assertIsInstance(data["worst_decile_rooms"], list)


class SeriesPauseApiTests(ScheduleApiTestCase):
    def test_series_listing_includes_paused_flag(self):
        series_id = self.post().get_json()["id"]
        rows = self.client.get("/api/schedule/series").get_json()["series"]
        row = next(s for s in rows if s["id"] == series_id)
        self.assertIs(row["paused"], False)

    def test_create_paused_series_and_materialize(self):
        series_id = self.post(paused=True).get_json()["id"]
        rows = self.client.get("/api/schedule/series").get_json()["series"]
        row = next(s for s in rows if s["id"] == series_id)
        self.assertIs(row["paused"], True)

        # Occurrences should be materialized with status 'paused'
        resp = self.client.get(f"/api/schedule/occurrences?from={self.start_date}&to={self.end_date}")
        occs = [o for o in resp.get_json()["occurrences"] if o["series_id"] == series_id]
        self.assertTrue(occs)
        self.assertTrue(all(o["status"] == "paused" for o in occs))

    def test_pause_endpoint_pauses_series_and_occurrences(self):
        series_id = self.post().get_json()["id"]
        # Initially pending
        resp = self.client.get(f"/api/schedule/occurrences?from={self.start_date}&to={self.end_date}")
        occs = [o for o in resp.get_json()["occurrences"] if o["series_id"] == series_id]
        self.assertTrue(all(o["status"] == "pending" for o in occs))

        # Pause
        resp = self.client.post(f"/api/schedule/series/{series_id}/pause",
                                headers={"X-CSRF-Token": TOKEN},
                                json={"paused": True})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["id"], series_id)
        self.assertTrue(data["paused"])
        self.assertGreater(data["affected_occurrences"], 0)

        # Check occurrences are now paused
        resp = self.client.get(f"/api/schedule/occurrences?from={self.start_date}&to={self.end_date}")
        occs = [o for o in resp.get_json()["occurrences"] if o["series_id"] == series_id]
        self.assertTrue(all(o["status"] == "paused" for o in occs))

    def test_pause_with_false_resumes(self):
        series_id = self.post(paused=True).get_json()["id"]

        resp = self.client.post(f"/api/schedule/series/{series_id}/pause",
                                headers={"X-CSRF-Token": TOKEN},
                                json={"paused": False})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["paused"])

    def test_pause_bad_type_is_400(self):
        series_id = self.post().get_json()["id"]
        resp = self.client.post(f"/api/schedule/series/{series_id}/pause",
                                headers={"X-CSRF-Token": TOKEN},
                                json={"paused": "not-a-bool"})
        self.assertEqual(resp.status_code, 400)

    def test_pause_unknown_or_retired_is_404(self):
        resp = self.client.post("/api/schedule/series/999/pause",
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 404)

        series_id = self.post().get_json()["id"]
        self.client.delete(f"/api/schedule/series/{series_id}",
                           headers={"X-CSRF-Token": TOKEN})
        resp = self.client.post(f"/api/schedule/series/{series_id}/pause",
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 404)

    def test_copy_of_paused_series_starts_unpaused(self):
        series_id = self.post(paused=True).get_json()["id"]
        resp = self.client.post(f"/api/schedule/series/{series_id}/copy",
                                headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.get_json()["paused"], False)


class ScheduleExportRouteTests(ScheduleApiTestCase):
    """GET /api/schedule/export -- the download the repo's copy comes from.

    A GET, so the bearer token reaches it with no entry in
    TOKEN_SCHEDULING_ENDPOINTS. That is worth a test of its own: the
    laptop-side sync tool has no session and this is the only route it
    reads.
    """

    def setUp(self):
        super().setUp()
        self.series_id = self.post().get_json()["id"]

    def test_the_default_response_is_a_zip_attachment_of_six_files(self):
        resp = self.client.get("/api/schedule/export")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/zip")
        self.assertIn('filename="schedule.zip"',
                      resp.headers["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(resp.data)) as archive:
            self.assertEqual(
                archive.namelist(),
                list(schedule_files.CSV_FILES)
                + [schedule_files.METADATA_FILE])

    def test_format_json_returns_the_bodies_and_the_metadata(self):
        resp = self.client.get("/api/schedule/export?format=json")

        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(
            sorted(payload["files"]),
            sorted(list(schedule_files.CSV_FILES)
                   + [schedule_files.METADATA_FILE]))
        self.assertIn("Algebra 2",
                      payload["files"][schedule_files.CLASSES_FILE])

        metadata = payload["metadata"]
        self.assertEqual(sorted(metadata), ["exported_at", "fingerprint",
                                            "sentinel_version",
                                            "source_host"])
        self.assertEqual(metadata["source_host"], socket.gethostname())
        self.assertEqual(metadata["sentinel_version"], sentinel.__version__)
        # The fingerprint covers the five CSVs and nothing else, so the
        # metadata file carrying it does not change it.
        self.assertEqual(
            metadata["fingerprint"],
            schedule_files.schedule_fingerprint(payload["files"]))
        self.assertEqual(
            json.loads(payload["files"][schedule_files.METADATA_FILE]),
            metadata)

    def test_the_bearer_token_can_take_an_export_without_a_session(self):
        resp = self.bearer_client.get(
            "/api/schedule/export?format=json",
            headers={"Authorization": f"Bearer {TEST_API_TOKEN}"})

        self.assertEqual(resp.status_code, 200)
        self.assertIn("files", resp.get_json())
        self.assertIsNone(self.bearer_client.get_cookie("session"))

    def test_exporting_persists_the_backfilled_class_key(self):
        # The key is the identity every later export and every apply match
        # this class by; handing out a file whose keys were never stored
        # would make the next apply create a twin.
        row = self.service.db.schedule.get_series(self.series_id)
        self.assertIsNone(row["source_key"])

        self.client.get("/api/schedule/export")

        self.assertEqual(self.service.db.schedule.get_series(self.series_id)
                         ["source_key"], "algebra-2")

    def test_a_class_on_a_vanished_destination_is_a_409_naming_it(self):
        self.service.db.schedule.insert_series(
            "Physics", "", "11:00", "11:45", "1,3",
            self.start_date, self.end_date, json.dumps(["Room A"]),
            destination_kind="external", external_destination_id=9999,
            external_mode="direct")

        resp = self.client.get("/api/schedule/export")

        self.assertEqual(resp.status_code, 409)
        self.assertIn("Physics", resp.get_json()["description"])



if __name__ == "__main__":
    unittest.main()
