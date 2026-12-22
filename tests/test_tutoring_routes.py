"""The Tutoring tab's page and JSON API (#375): auth, CSRF, the dry-run →
commit import, re-import keeping observations, week removal, and reads."""

import io
import unittest
from pathlib import Path

from fixtures import WebTestCase
from helpers import TEST_API_TOKEN, TEST_CSRF_TOKEN

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tutoring_schedule_sample.csv"
BEARER = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
CSRF = {"X-CSRF-Token": TEST_CSRF_TOKEN}


def sample_bytes():
    return FIXTURE.read_bytes()


def upload(data, token=None, name="schedule.csv"):
    form = {"file": (io.BytesIO(data), name)}
    if token is not None:
        form["confirm_token"] = token
    return form


class TutoringRoutesTestCase(WebTestCase):
    def setUp(self):
        super().setUp()
        self.anon = self.app.test_client()

    def dry_run(self, data=None, client=None, headers=CSRF):
        client = client or self.client
        return client.post("/api/tutoring/import/dry-run",
                           data=upload(data if data is not None
                                       else sample_bytes()),
                           headers=headers, content_type="multipart/form-data")

    def commit(self, data=None, token=None, client=None, headers=CSRF):
        client = client or self.client
        data = data if data is not None else sample_bytes()
        if token is None:
            token = self.dry_run(data, client, headers).get_json()[
                "confirm_token"]
        return client.post("/api/tutoring/import/commit",
                           data=upload(data, token), headers=headers,
                           content_type="multipart/form-data")

    def week(self, week="2026-10-05", **query):
        return self.client.get("/api/tutoring/sessions",
                               query_string={"week": week, **query}).get_json()


class AuthTests(TutoringRoutesTestCase):
    def test_the_page_needs_a_session(self):
        response = self.anon.get("/tutoring")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        page = self.client.get("/tutoring")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn("/static/js/pages/tutoring.js", body)
        self.assertIn('name="csrf-token"', body)

    def test_a_bearer_token_does_not_render_the_page(self):
        self.assertEqual(self.anon.get("/tutoring", headers=BEARER).status_code,
                         302)

    def test_the_api_needs_a_session_or_a_bearer(self):
        self.assertEqual(self.anon.get("/api/tutoring/sessions").status_code,
                         401)
        self.assertEqual(self.anon.get("/api/tutoring/sessions",
                                       headers=BEARER).status_code, 200)

    def test_unsafe_requests_need_csrf(self):
        self.assertEqual(self.dry_run(headers={}).status_code, 403)
        self.assertEqual(
            self.client.delete("/api/tutoring/weeks/2026-10-05").status_code,
            403)

    def test_bearer_may_import_but_not_remove_a_week(self):
        self.assertEqual(self.dry_run(client=self.anon,
                                      headers=BEARER).status_code, 200)
        self.assertEqual(self.commit(client=self.anon,
                                     headers=BEARER).status_code, 201)
        response = self.anon.delete("/api/tutoring/weeks/2026-10-05",
                                    headers=BEARER)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["description"],
                         "This route requires an operator session.")

    def test_the_dashboard_links_the_tab(self):
        for page in ("/", "/schedule", "/reports", "/board"):
            with self.subTest(page=page):
                self.assertIn('href="/tutoring"',
                              self.client.get(page).get_data(as_text=True))


class ImportTests(TutoringRoutesTestCase):
    def test_dry_run_writes_nothing_and_shows_resolved_times(self):
        body = self.dry_run().get_json()
        self.assertTrue(body["valid"])
        self.assertEqual(len(body["sessions"]), 15)
        math = next(s for s in body["sessions"] if s["course"] == "Math")
        self.assertEqual((math["source"], math["start_time"], math["end_time"],
                          math["rule"]), ("6:00-7:15", "18:00", "19:15",
                                          "pm_rule"))
        self.assertEqual(body["weeks"], [{"week_start": "2026-10-05",
                                          "added": 15, "kept": 0,
                                          "removed": 0}])
        self.assertEqual(len(body["confirm_token"]), 64)
        self.assertEqual(self.week()["sessions"], [])

    def test_an_invalid_file_gets_errors_and_no_token(self):
        bad = sample_bytes().replace(b"6:00-7:15", b"6:00-")
        body = self.dry_run(bad).get_json()
        self.assertFalse(body["valid"])
        self.assertNotIn("confirm_token", body)
        self.assertEqual(body["errors"][0]["row"], 2)

    def test_warnings_ride_along_on_a_valid_file(self):
        mismatch = sample_bytes().replace(b",,3.75\r\nVirtual Tutor:,Tutor One",
                                          b",,4\r\nVirtual Tutor:,Tutor One", 1)
        body = self.dry_run(mismatch).get_json()
        self.assertTrue(body["valid"])
        self.assertEqual(len(body["warnings"]), 1)

    def test_commit_needs_the_token_for_these_exact_bytes(self):
        token = self.dry_run().get_json()["confirm_token"]
        other = sample_bytes().replace(b"Tutor One", b"Tutor Uno")
        for data, tok in ((sample_bytes(), ""), (sample_bytes(), "0" * 64),
                          (other, token)):
            response = self.client.post(
                "/api/tutoring/import/commit", data=upload(data, tok),
                headers=CSRF, content_type="multipart/form-data")
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.week()["sessions"], [])

    def test_commit_imports_the_week(self):
        response = self.commit()
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(body["sessions"], 15)
        self.assertEqual(body["weeks"], [{"week_start": "2026-10-05",
                                          "added": 15, "kept": 0,
                                          "removed": 0}])
        week = self.week()
        self.assertEqual(len(week["sessions"]), 15)
        math = next(s for s in week["sessions"] if s["course"] == "Math")
        self.assertEqual(math["state"], "scheduled")
        self.assertEqual(math["starts_at_utc"], "2026-10-05T22:00:00+00:00")
        self.assertEqual(math["tutor_email"], "tutor.one@example.org")

    def test_a_summary_dry_run_leaves_out_the_session_list(self):
        client = self.client
        response = client.post(
            "/api/tutoring/import/dry-run",
            data={**upload(sample_bytes()), "summary": "1"}, headers=CSRF,
            content_type="multipart/form-data")
        body = response.get_json()
        self.assertTrue(body["valid"])
        self.assertNotIn("sessions", body)
        self.assertEqual((body["session_count"], body["first_date"],
                          body["last_date"]), (15, "2026-10-05", "2026-10-08"))
        self.assertEqual(len(body["courses"][0]["pattern"]), 3)
        self.assertEqual(body["confirm_token"],
                         self.dry_run().get_json()["confirm_token"])

    def test_a_date_range_imports_from_this_week_and_empties_days_off(self):
        from unittest import mock
        header = (b"10/1/2026,TO,10/30/2026,Monday,Tuesday,Wednesday,"
                  b"Thursday,Friday,Total\r\n")
        body = sample_bytes().lstrip(b"\xef\xbb\xbf").split(b"\r\n", 1)[1]
        ranged = header + body
        with mock.patch("sentinel.tutoring.routes.local_today",
                        return_value="2026-10-07"):
            self.commit()                        # the single week of 10/5
            self.commit(sample_bytes().replace(b"10/5/2026", b"10/19/2026"))
            plan = self.dry_run(b"Days Off:,10/19/2026-10/23/2026\r\n"
                                + ranged).get_json()
            response = self.commit(b"Days Off:,10/19/2026-10/23/2026\r\n"
                                   + ranged)
        self.assertEqual(response.status_code, 201, response.get_json())
        weeks = {w["week_start"]: w for w in response.get_json()["weeks"]}
        self.assertEqual(weeks, {w["week_start"]: w for w in plan["weeks"]})
        self.assertEqual(sorted(weeks), ["2026-10-05", "2026-10-12",
                                         "2026-10-19", "2026-10-26"])
        self.assertEqual(weeks["2026-10-05"],
                         {"week_start": "2026-10-05", "added": 0, "kept": 15,
                          "removed": 0})
        self.assertEqual(weeks["2026-10-19"],
                         {"week_start": "2026-10-19", "added": 0, "kept": 0,
                          "removed": 15})
        self.assertEqual(len(self.week("2026-10-26")["sessions"]), 15)

    def test_commit_of_an_invalid_file_with_a_forged_token_is_refused(self):
        import hashlib
        bad = sample_bytes().replace(b"6:00-7:15", b"6:00-")
        token = hashlib.sha256(bad.decode("utf-8-sig").encode()).hexdigest()
        response = self.commit(bad, token)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["valid"])

    def test_no_file_is_a_400(self):
        response = self.client.post("/api/tutoring/import/dry-run",
                                    data={}, headers=CSRF)
        self.assertEqual(response.status_code, 400)
        response = self.dry_run(b"\xff\xfe\x00bad")
        self.assertEqual(response.status_code, 400)


class ReimportTests(TutoringRoutesTestCase):
    def test_reimport_keeps_observations_and_replaces_the_week(self):
        self.commit()
        store = self.service.tutoring_store
        math = next(r for r in store.sessions_for_week("2026-10-05")
                    if r["course"] == "Math" and r["date"] == "2026-10-05")
        store.update_observation(math["id"], state="completed",
                                 peak_participants=3,
                                 finalized_at="2026-10-05T23:40:00+00:00")
        from datetime import datetime, timezone
        store.replace_segments(math["id"], [(
            datetime(2026, 10, 5, 22, 1, tzinfo=timezone.utc),
            datetime(2026, 10, 5, 23, 0, tzinfo=timezone.utc))])

        # The new sheet: the tutor's email changes, Math moves district,
        # Monday's English moves by five minutes, and Thursday's Social
        # Studies is dropped.
        new = (sample_bytes()
               .replace(b"tutor.one@example.org", b"tutor.1@example.org")
               .replace(b"District:,Westlake", b"District:,Northview", 1)
               .replace(b"English,,2:05-3:00,", b"English,,2:10-3:00,")
               .replace(b"4:00-5:05,3:00-3:30,,3.75",
                        b"4:00-5:05,,,3.25"))
        plan = self.dry_run(new).get_json()
        self.assertTrue(plan["valid"], plan["errors"])
        self.assertEqual(plan["weeks"], [{"week_start": "2026-10-05",
                                          "added": 1, "kept": 13,
                                          "removed": 2}])
        body = self.commit(new).get_json()
        self.assertEqual(body["weeks"][0], {"week_start": "2026-10-05",
                                            "added": 1, "kept": 13,
                                            "removed": 2})

        kept = store.get_session(math["id"])
        self.assertEqual(kept["state"], "completed")
        self.assertEqual(kept["peak_participants"], 3)
        self.assertEqual(kept["tutor_email"], "tutor.1@example.org")
        self.assertEqual(kept["district"], "Northview")
        self.assertEqual(len(store.segments(math["id"])), 1)
        rows = store.sessions_for_week("2026-10-05")
        self.assertEqual(len(rows), 14)
        self.assertFalse(any(r["course"] == "Social Studies"
                             and r["date"] == "2026-10-08" for r in rows))

    def test_a_database_from_before_districts_gains_the_column(self):
        from sentinel.tutoring import store as store_module
        conn = self.service.db.conn
        conn.execute("DROP TABLE tutoring_sessions")
        old_schema = store_module.SCHEMA.replace(
            "    district TEXT NOT NULL DEFAULT '',    -- the student's school "
            "district\n", "")
        self.assertNotIn("district", old_schema)
        conn.executescript(old_schema)
        conn.execute("INSERT INTO tutoring_sessions (week_start, date, "
                     "start_time, end_time, starts_at_utc, ends_at_utc, course,"
                     " meeting_id) VALUES ('2026-10-05', '2026-10-05', '09:00',"
                     " '10:00', 'x', 'y', 'Math', '1000000001')")
        store_module.TutoringStore(self.service.db)
        row = conn.execute("SELECT course, district FROM tutoring_sessions"
                           ).fetchone()
        self.assertEqual(tuple(row), ("Math", ""))

    def test_a_commit_leaves_other_weeks_alone(self):
        self.commit()
        next_week = sample_bytes().replace(b"10/5/2026", b"10/12/2026")
        self.commit(next_week)
        weeks = self.client.get("/api/tutoring/weeks").get_json()["weeks"]
        self.assertEqual([(w["week_start"], w["sessions"]) for w in weeks],
                         [("2026-10-05", 15), ("2026-10-12", 15)])

    def test_remove_a_week(self):
        self.commit()
        store = self.service.tutoring_store
        first = store.sessions_for_week("2026-10-05")[0]
        from datetime import datetime, timezone
        store.replace_segments(first["id"], [(
            datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc), None)])
        # Any date in the week names it.
        response = self.client.delete("/api/tutoring/weeks/2026-10-07",
                                      headers=CSRF)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"ok": True,
                                               "week_start": "2026-10-05",
                                               "removed": 15})
        self.assertEqual(store.sessions_for_week("2026-10-05"), [])
        self.assertEqual(store.segments(first["id"]), [])
        again = self.client.delete("/api/tutoring/weeks/2026-10-05",
                                   headers=CSRF)
        self.assertEqual(again.status_code, 404)
        bad = self.client.delete("/api/tutoring/weeks/someday", headers=CSRF)
        self.assertEqual(bad.status_code, 400)


class ReadTests(TutoringRoutesTestCase):
    def setUp(self):
        super().setUp()
        self.commit()

    def test_a_day(self):
        body = self.client.get("/api/tutoring/sessions",
                               query_string={"date": "2026-10-06"}).get_json()
        self.assertEqual([s["course"] for s in body["sessions"]],
                         ["Science", "English", "Social Studies",
                          "Social Studies"])
        self.assertEqual((body["from"], body["to"], body["week_start"]),
                         ("2026-10-06", "2026-10-06", "2026-10-05"))
        self.assertEqual(body["sessions"][0]["day"], "Tuesday")
        self.assertEqual([s["district"] for s in body["sessions"]],
                         ["Creekside Valley", "Brookside", "Westlake", "Westlake"])

    def test_a_week_from_any_date_in_it(self):
        body = self.week("2026-10-09")
        self.assertEqual(body["week_start"], "2026-10-05")
        self.assertEqual(body["to"], "2026-10-11")
        self.assertEqual(len(body["sessions"]), 15)
        self.assertIn("generated_at", body)

    def test_the_default_is_the_current_week(self):
        body = self.client.get("/api/tutoring/sessions").get_json()
        self.assertEqual(body["from"], body["week_start"])
        self.assertLessEqual(body["week_start"], body["today"])

    def test_monitor_status_says_zoom_is_not_configured(self):
        monitor = self.week()["monitor"]
        self.assertFalse(monitor["zoom_configured"])
        self.assertEqual(monitor["reason"], "Zoom API not configured")
        self.assertNotIn("client_secret", repr(monitor))

    def test_status_filter(self):
        store = self.service.tutoring_store
        rows = store.sessions_for_week("2026-10-05")
        store.update_observation(rows[0]["id"], state="late_start")
        store.update_observation(rows[1]["id"], state="not_started")
        body = self.week(status="late_start,not_started")
        self.assertEqual(len(body["sessions"]), 2)
        self.assertEqual(body["status_filter"], ["late_start", "not_started"])
        self.assertEqual(len(self.week(status="LIVE")["sessions"]), 0)
        response = self.client.get("/api/tutoring/sessions",
                                   query_string={"status": "lost"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Valid values", response.get_json()["description"])

    def test_bad_query_values(self):
        for query in ({"date": "10/6/2026"}, {"week": "soon"},
                      {"date": "2026-10-06", "week": "2026-10-05"}):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(
                    "/api/tutoring/sessions",
                    query_string=query).status_code, 400)

    def test_one_session_with_its_segments(self):
        from datetime import datetime, timezone
        store = self.service.tutoring_store
        row = store.sessions_for_week("2026-10-05")[0]
        store.update_observation(
            row["id"], state="late_start", start_delay_sec=7 * 60 + 50,
            actual_start_utc="2026-10-05T18:12:50+00:00",
            actual_end_utc="2026-10-05T19:00:00+00:00")
        store.replace_segments(row["id"], [
            (datetime(2026, 10, 5, 18, 13, tzinfo=timezone.utc),
             datetime(2026, 10, 5, 18, 50, tzinfo=timezone.utc))])
        body = self.client.get(f"/api/tutoring/sessions/{row['id']}").get_json()
        self.assertEqual(body["start_delay_min"], 7)
        self.assertTrue(body["late"])
        self.assertEqual(body["actual_start"], "14:12")        # local EDT
        self.assertEqual(body["segments"], [{
            "joined_at_utc": "2026-10-05T18:13:00+00:00",
            "left_at_utc": "2026-10-05T18:50:00+00:00",
            "joined": "14:13", "left": "14:50"}])
        self.assertEqual(self.client.get(
            "/api/tutoring/sessions/999999").status_code, 404)

    def test_weeks(self):
        weeks = self.client.get("/api/tutoring/weeks",
                                headers=BEARER).get_json()["weeks"]
        self.assertEqual(weeks[0]["week_start"], "2026-10-05")
        self.assertEqual(weeks[0]["first_date"], "2026-10-05")
        self.assertEqual(weeks[0]["last_date"], "2026-10-08")


class VarianceTests(TutoringRoutesTestCase):
    """#454: every session carries the variance figures and flags, and the
    list filters on them. Monday's Math is 18:00-19:15 EDT, 22:00-23:15 UTC
    — long past by the time these run."""

    FIELDS = ("scheduled_min", "end_early_min", "together_sec",
              "together_min", "together_pct", "variances")

    def setUp(self):
        super().setUp()
        self.commit()
        self.store = self.service.tutoring_store
        rows = self.store.sessions_for_week("2026-10-05")
        self.ids = {(r["date"], r["start_time"], r["course"]): r["id"]
                    for r in rows}

    def observe(self, date, start, course, **fields):
        session_id = self.ids[(date, start, course)]
        fields.setdefault("finalized_at", "2026-10-06T02:00:00+00:00")
        self.store.update_observation(session_id, **fields)
        return session_id

    def flagged_week(self):
        """Monday's Math late and ended early, short together; Tuesday's
        Science never started; Monday's English fine; Wednesday's Math
        unknown with figures that would flag if it had evidence."""
        self.math = self.observe(
            "2026-10-05", "18:00", "Math", state="late_start",
            start_delay_sec=7 * 60 + 50,
            actual_start_utc="2026-10-05T22:07:50+00:00",
            actual_end_utc="2026-10-05T23:06:00+00:00", together_sec=720)
        self.science = self.observe("2026-10-06", "08:45", "Science",
                                    state="not_started")
        self.english = self.observe(
            "2026-10-05", "14:05", "English", state="completed",
            start_delay_sec=-60, actual_start_utc="2026-10-05T18:04:00+00:00",
            actual_end_utc="2026-10-05T19:01:00+00:00", together_sec=50 * 60)
        self.unknown = self.observe(
            "2026-10-07", "08:45", "Math", state="unknown",
            start_delay_sec=30 * 60, together_sec=0,
            actual_end_utc="2026-10-07T13:00:00+00:00")

    def ids_of(self, body):
        return [s["id"] for s in body["sessions"]]

    def test_every_session_carries_the_fields(self):
        body = self.week()
        for session in body["sessions"]:
            for field in self.FIELDS:
                self.assertIn(field, session)
        math = next(s for s in body["sessions"]
                    if s["id"] == self.ids[("2026-10-05", "18:00", "Math")])
        # Nothing observed: the length, and nulls, and no flags.
        self.assertEqual({f: math[f] for f in self.FIELDS},
                         {"scheduled_min": 75, "end_early_min": None,
                          "together_sec": None, "together_min": None,
                          "together_pct": None, "variances": []})
        self.assertEqual(body["variances"], ["no_meeting", "late_start",
                                             "early_end", "short_together"])
        self.assertIsNone(body["variance_filter"])

    def test_a_flagged_session(self):
        self.flagged_week()
        body = self.client.get(
            f"/api/tutoring/sessions/{self.math}").get_json()
        self.assertEqual(
            {f: body[f] for f in self.FIELDS},
            {"scheduled_min": 75, "end_early_min": 9, "together_sec": 720,
             "together_min": 12, "together_pct": 16, "variances": [
                 {"code": "late_start", "label": "Late start", "minutes": 7,
                  "text": "Started 7 min late"},
                 {"code": "early_end", "label": "Ended early", "minutes": 9,
                  "text": "Ended 9 min early"},
                 {"code": "short_together", "label": "Limited time together",
                  "minutes": 12, "pct": 16,
                  "text": "2+ people together 12 of 75 min (16%)"}]})
        self.assertTrue(body["late"])
        listed = next(s for s in self.week()["sessions"]
                      if s["id"] == self.math)
        self.assertEqual(listed["variances"], body["variances"])

    def test_no_meeting_and_no_evidence(self):
        self.flagged_week()
        sessions = {s["id"]: s for s in self.week()["sessions"]}
        self.assertEqual(sessions[self.science]["variances"], [
            {"code": "no_meeting", "label": "No meeting", "minutes": None,
             "text": "No Zoom meeting during the session"}])
        self.assertEqual(sessions[self.unknown]["variances"], [])
        self.assertEqual(sessions[self.english]["variances"], [])
        self.assertEqual(sessions[self.english]["end_early_min"], -1)

    def test_variance_filter(self):
        self.flagged_week()
        self.assertEqual(self.ids_of(self.week(variance="late_start")),
                         [self.math])
        self.assertEqual(self.ids_of(self.week(variance="NO_MEETING")),
                         [self.science])
        self.assertEqual(sorted(self.ids_of(self.week(variance="any"))),
                         sorted([self.math, self.science]))
        body = self.week(variance="early_end, short_together")
        self.assertEqual(self.ids_of(body), [self.math])
        self.assertEqual(body["variance_filter"],
                         ["early_end", "short_together"])
        # "any" already includes every code.
        body = self.week(variance="any,late_start")
        self.assertEqual(body["variance_filter"], ["any"])
        self.assertEqual(len(body["sessions"]), 2)
        # An empty value is no filter.
        self.assertEqual(len(self.week(variance=",")["sessions"]), 15)
        # With status, both must match.
        self.assertEqual(self.ids_of(self.week(status="not_started",
                                               variance="any")),
                         [self.science])
        self.assertEqual(self.week(status="completed",
                                   variance="any")["sessions"], [])
        # A day narrows the same way.
        day = self.client.get("/api/tutoring/sessions", query_string={
            "date": "2026-10-06", "variance": "any"}).get_json()
        self.assertEqual(self.ids_of(day), [self.science])

    def test_an_unknown_variance_is_a_400_naming_the_valid_ones(self):
        response = self.client.get("/api/tutoring/sessions",
                                   query_string={"variance": "late,any"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["description"],
                         "Unknown variance: late. Valid values are "
                         "no_meeting, late_start, early_end, short_together, "
                         "or any.")

    def test_the_thresholds_are_the_config_and_reported(self):
        self.flagged_week()
        monitor = self.week()["monitor"]
        self.assertEqual((monitor["late_start_grace_min"],
                          monitor["early_end_grace_min"],
                          monitor["min_together_pct"]), (5, 5, 75))
        self.service.config.tutoring.min_together_pct = 0
        self.service.config.tutoring.early_end_grace_min = 10
        self.service.config.tutoring.late_start_grace_min = 8
        body = self.week()
        self.assertEqual(body["monitor"]["min_together_pct"], 0)
        self.assertEqual(self.ids_of(self.week(variance="any")),
                         [self.science])


class ServiceWiringTests(TutoringRoutesTestCase):
    def test_start_and_stop_run_the_monitor_thread(self):
        self.service.poller.start = lambda: None
        self.service.poller.stop = lambda: None
        self.service.config.scheduling_enabled = False
        self.service.start()
        try:
            self.assertTrue(self.service.tutoring_monitor.is_alive())
        finally:
            self.service.stop()
        self.assertFalse(self.service.tutoring_monitor.is_alive())

    def test_a_disabled_monitor_is_not_started(self):
        self.service.poller.start = lambda: None
        self.service.poller.stop = lambda: None
        self.service.config.scheduling_enabled = False
        self.service.config.tutoring.enabled = False
        self.service.start()
        try:
            self.assertFalse(self.service.tutoring_monitor.is_alive())
        finally:
            self.service.stop()


if __name__ == "__main__":
    unittest.main()
