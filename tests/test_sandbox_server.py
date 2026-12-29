"""tools/sandbox_server.py: the UI sandbox must be unable to reach the fleet.

dl_sentinel.py refuses to start from a checkout (2026-10-14), and points
here instead, so these tests pin what makes the sandbox safe — its own
config with no real device and no scheduler, its own database, no started
threads and no outbound connection — and that its demo data shows a school
day in progress and every tutoring variance.
"""

import ipaddress
import json
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import sandbox_server                                  # noqa: E402
import sandbox_showcase                                # noqa: E402

from sentinel import reports                           # noqa: E402
from sentinel.timeutil import local_today              # noqa: E402
from sentinel.web import create_app                    # noqa: E402

TODAY = date(2026, 10, 14)                             # a Wednesday
TEST_NET = ipaddress.ip_network("192.0.2.0/24")        # RFC 5737: never routed


class SandboxSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_config_has_no_real_device_and_no_scheduler(self):
        cfg = json.loads(sandbox_server.sandbox_config(self.tmp.name)
                         .read_text())
        self.assertFalse(cfg["scheduling_enabled"])
        self.assertEqual(len(cfg["devices"]), 1)
        device = cfg["devices"][0]
        self.assertFalse(device["monitor"])
        self.assertIn(ipaddress.ip_address(device["ip"]), TEST_NET)

    def test_no_demo_is_one_dummy_room_and_an_empty_database(self):
        service = sandbox_server.build_service(self.tmp.name)
        self.addCleanup(service.db.close)
        self.assertEqual(service.snapshot()["summary"]["total"], 1)
        self.assertEqual(service.db.schedule.list_series(), [])
        self.assertEqual(service.class_board()["classes"], [])

    def test_codec_and_pexip_calls_fail_at_once_without_a_socket(self):
        from sentinel.pexip import PexipUnreachable
        service = sandbox_server.build_service(self.tmp.name)
        self.addCleanup(service.db.close)
        with patch("socket.create_connection",
                   side_effect=AssertionError("network forbidden")) as connect:
            with self.assertRaisesRegex(ConnectionRefusedError, "sandbox"):
                service.client.fetch_status_xml(service.config.devices[0])
            with self.assertRaisesRegex(PexipUnreachable, "sandbox"):
                service.orchestrator.pexip.get_conferences()
        connect.assert_not_called()

    def test_the_process_backstop_refuses_every_outbound_connection(self):
        with patch.object(socket, "create_connection"):     # put back afterwards
            sandbox_server.refuse_connections()
            with self.assertRaisesRegex(ConnectionRefusedError, "sandbox.*192.0.2.10"):
                socket.create_connection((sandbox_server.DUMMY_IP, 443), timeout=1)

    def test_zoom_credentials_sit_in_the_top_level_block(self):
        """tutoring.zoom is the deprecated location (#514); the sandbox
        config loads with no warning about it, configured or not."""
        for zoom in (True, False):
            with self.subTest(zoom=zoom):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                service = sandbox_server.build_service(tmp.name, zoom=zoom)
                self.addCleanup(service.db.conn.close)
                self.assertFalse([w for w in service.config.warnings if "zoom" in w])
                # Built on the example config, which names no dead keys.
                self.assertFalse([w for w in service.config.warnings
                                  if w.startswith("Unrecognised")])
                self.assertEqual(service.tutoring_monitor.zoom_configured(), zoom)

    def test_the_service_is_built_on_the_sandbox_files_and_never_started(self):
        service = sandbox_server.build_service(self.tmp.name)
        self.addCleanup(service.db.conn.close)
        self.assertEqual([d["ip"] if isinstance(d, dict) else d.ip
                          for d in service.config.devices],
                         [sandbox_server.DUMMY_IP])
        self.assertEqual(service.db.path.resolve().parent,
                         Path(self.tmp.name).resolve())
        self.assertFalse(service.scheduler_thread.is_alive())
        self.assertFalse(service.tutoring_monitor.is_alive())

    def test_meeting_controls_use_only_the_synthetic_transport(self):
        service = sandbox_server.build_service(self.tmp.name)
        self.addCleanup(service.db.close)
        app = create_app(service)
        sandbox_server.install_fake_zoom(app)
        with patch("sentinel.zoom.ZoomClient.from_config", side_effect=AssertionError("network forbidden")):
            meetings = app.extensions["zoom_meetings"]
            created = meetings.create({"host_email": "teacher@example.invalid", "topic": "Synthetic"})
            self.assertEqual(meetings.get(created["meeting_id"]), created)
            self.assertIs(app.extensions["zoom_migration"].meetings, meetings)


class SandboxDemoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = sandbox_server.build_service(tmp.name)
        self.addCleanup(self.service.db.conn.close)

    def client(self, role="tutoring"):
        # Auto-login must represent a real synthetic configured account.
        self.service.config.web.users[0].role = role
        app = create_app(self.service)
        app.wsgi_app = sandbox_server.wsgi_with_auto_login(app, role)
        return app.test_client()

    def test_last_week_is_observed_with_every_variance(self):
        monday = sandbox_server.seed_demo(self.service, today=TODAY)
        self.assertEqual(monday, date(2026, 10, 5))
        client = self.client()
        client.get("/tutoring")                        # signs in
        body = client.get(f"/api/tutoring/sessions?week={monday}").get_json()
        codes = {v["code"] for s in body["sessions"] for v in s["variances"]}
        self.assertEqual(codes, {"no_meeting", "late_start", "early_end",
                                 "short_together"})
        this_week = client.get("/api/tutoring/sessions?week=2026-10-12")
        self.assertTrue(this_week.get_json()["sessions"])

    def test_no_zoom_reads_as_production_does_today(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = sandbox_server.build_service(tmp.name, zoom=False)
        self.addCleanup(service.db.conn.close)
        monday = sandbox_server.seed_demo(service, today=TODAY, zoom=False)
        app = create_app(service)
        app.wsgi_app = sandbox_server.wsgi_with_auto_login(app, "admin")
        client = app.test_client()
        client.get("/tutoring")
        body = client.get(f"/api/tutoring/sessions?week={monday}").get_json()
        self.assertFalse(body["monitor"]["zoom_configured"])
        self.assertTrue(all(s["variances"] == [] for s in body["sessions"]))

    def test_auto_login_signs_in_pages_but_not_api_calls(self):
        client = self.client("tutoring")
        first = client.get("/tutoring")
        self.assertEqual(first.status_code, 302)
        self.assertEqual(client.get("/tutoring").status_code, 200)
        # The tutoring role is still the tutoring role (#446).
        self.assertEqual(client.get("/api/schedule/occurrences").status_code,
                         403)
        bare = self.client().get("/api/tutoring/sessions")
        self.assertNotEqual(bare.status_code, 200)


class SandboxShowcaseTests(unittest.TestCase):
    """The school day: seeded once, at the real clock, and only read. What
    is asserted holds at any time of day; the periods behind and ahead of
    the one on air move with the clock."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.network = cls.enterClassContext(patch(
            "socket.create_connection", side_effect=AssertionError("network forbidden")))
        cls.service = sandbox_server.build_service(
            tmp, devices=sandbox_showcase.devices())
        cls.addClassCleanup(cls.service.db.close)
        cls.today = sandbox_showcase.seed_showcase(cls.service).isoformat()
        sandbox_server.seed_config_demo(cls.service, tmp)
        app = create_app(cls.service)
        app.wsgi_app = sandbox_server.wsgi_with_auto_login(app, "admin")
        cls.client = app.test_client()
        cls.client.get("/")                                # signs in

    def test_the_fleet_is_invented_and_nothing_was_started(self):
        for device in self.service.config.devices:
            self.assertIn(ipaddress.ip_address(device.ip), TEST_NET)
            self.assertTrue(device.sip_uri.endswith("@video.example.org"))
        self.assertEqual(self.today, local_today(self.service.config.timezone))
        for thread in (self.service.poller, self.service.scheduler_thread,
                       self.service.maintenance_thread, self.service.tutoring_monitor):
            self.assertFalse(thread.is_alive())

    def test_the_dashboard_shows_every_status(self):
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["summary"], {"total": 10, "up": 7, "in_call": 3,
                                             "warn": 1, "down": 1, "paused": 1})
        rows = {row["name"]: row for row in status["devices"]}
        down, warn = rows[sandbox_showcase.DOWN_ROOM], rows[sandbox_showcase.WARN_ROOM]
        self.assertTrue(down["last_change"] and down["error"])
        self.assertLess(down["uptime_pct"], 100)
        self.assertIn("CameraDetected", warn["warn_reason"])
        for row in rows.values():
            if row["status"] == "IN_CALL":
                self.assertRegex(row["call_info"]["far_end"], r"^881\d\d@video.example.org$")
            if row["status"] != "PAUSED":
                self.assertTrue(row["model"] and row["sw_version"] and row["uptime_sec"])
        detail = self.client.get(f"/api/device/{sandbox_showcase.DOWN_ROOM}").get_json()
        self.assertTrue(detail["events"] and detail["uptime_7d"] and detail["last_seen"])
        alerts = self.client.get("/api/alerts").get_json()
        self.assertEqual({a["device_name"] for a in alerts["active"]},
                         {sandbox_showcase.DOWN_ROOM, sandbox_showcase.WARN_ROOM, None})
        self.assertEqual(alerts["unalerted_failing"], [])
        log = self.client.get("/api/log").get_json()["lines"]
        self.assertTrue(any("Started occurrence" in line for line in log))
        stamps = [line[:19] for line in log]
        self.assertEqual(stamps, sorted(stamps))           # told in order

    def test_the_board_has_two_classes_on_air(self):
        board = self.client.get("/api/board").get_json()["classes"]
        live = {c["name"]: c for c in board if c["session_id"] is not None}
        self.assertEqual({name: c["status"] for name, c in live.items()},
                         {"AP Calculus": "active", "Spanish II": "degraded"})
        clean = live["AP Calculus"]
        self.assertTrue(clean["running"] and clean["readiness"]["ready"])
        self.assertEqual(len(clean["readiness"]["connected_rooms"]), 2)
        for leg in clean["legs"]:
            self.assertEqual((leg["leg_state"], leg["device_status"], leg["pexip_verified"]),
                             ("connected", "IN_CALL", True))
            self.assertEqual(leg["suggested_action"]["label"], "Connected")
        failed = [leg for leg in live["Spanish II"]["legs"] if leg["leg_state"] == "failed"]
        self.assertEqual([leg["device_name"] for leg in failed], [sandbox_showcase.DOWN_ROOM])
        self.assertEqual(self.client.get("/api/nav").get_json()["classes"],
                         {"live": 2, "partial": 1})
        self.assertEqual(len(self.client.get("/api/sessions").get_json()["sessions"]), 2)

    def test_the_schedule_holds_today_and_the_weeks_behind_it(self):
        get = lambda path: self.client.get(path).get_json()  # noqa: E731
        today = get(f"/api/schedule/occurrences?from={self.today}&to={self.today}")
        statuses = [occ["status"] for occ in today["occurrences"]]
        self.assertEqual(len(statuses), len(sandbox_showcase.TIMETABLE))
        self.assertLessEqual({"active", "degraded", "paused"}, set(statuses))
        self.assertTrue(all(occ["start_min"] < occ["end_min"] for occ in today["occurrences"]))
        self.assertEqual(len(get("/api/schedule/series")["series"]), len(statuses))
        vmrs = get("/api/vmrs")["vmrs"]
        self.assertEqual(len(vmrs), 11)
        self.assertEqual({vmr["provision_state"] for vmr in vmrs}, {"created"})
        outside = get("/api/external-destinations")["external_destinations"]
        self.assertEqual({room["destination"].split("@")[1] for room in outside},
                         {"zoomcrc.com"})
        first = (date.fromisoformat(self.today)
                 - timedelta(days=sandbox_showcase.HISTORY_DAYS)).isoformat()
        past = get(f"/api/schedule/occurrences?from={first}&to={self.today}")
        self.assertLessEqual({"completed", "degraded", "failed", "missed"},
                             {occ["status"] for occ in past["occurrences"]})

    def test_reports_have_history_for_today_and_for_a_month(self):
        first = (date.fromisoformat(self.today) - timedelta(days=30)).isoformat()
        # These wait for a class to finish or a closure, which today may not
        # have yet; uptime is rolled up under the host's date, not the zone's.
        later_today = {"class_delivery", "series_reliability", "time_to_connect",
                       "media_quality", "exception_day_impact", "endpoint_uptime"}
        for name in reports.REPORTS:
            for start in (self.today, first):
                with self.subTest(report=name, start=start):
                    response = self.client.get(
                        f"/api/reports/{name}?from={start}&to={self.today}")
                    self.assertEqual(response.status_code, 200)
                    if start == first or name not in later_today:
                        self.assertTrue(response.get_json()["rows"])
        month = lambda name: self.client.get(  # noqa: E731
            f"/api/reports/{name}?from={first}&to={self.today}").get_json()
        delivery = month("class_delivery")["totals"]
        self.assertGreater(delivery["scheduled"], 150)
        self.assertGreater(delivery["clean_rate"], 80)
        for outcome in ("degraded", "failed", "missed", "cancelled"):
            self.assertGreater(delivery[outcome], 0, outcome)
        self.assertGreater(month("time_to_connect")["summary"]["pct_on_time"], 80)
        self.assertEqual(len(month("room_reliability")["rows"]), 9)    # not the paused spare
        self.assertEqual(len(month("endpoint_uptime")["rows"]), 9)
        usage = month("usage_minutes")["summary"]
        self.assertAlmostEqual(usage["observed_total_minutes"],
                               usage["delivered_total_minutes"],
                               delta=usage["delivered_total_minutes"] * 0.1)

    def test_the_other_demos_share_the_fleet(self):
        configs = {row["room"]: row["status"] for row in self.service.codec_history.rows()}
        self.assertEqual(configs, {
            device.name: sandbox_server.CONFIG_DEMO_ROOMS.get(device.name, "matches")
            for device in self.service.config.devices})
        for path in ("/", "/board", "/schedule", "/reports", "/configs",
                     f"/room/{sandbox_showcase.DOWN_ROOM}", "/api/sweep",
                     f"/api/room/{sandbox_showcase.DOWN_ROOM}", "/api/schedule/layouts"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_zz_nothing_above_opened_a_connection(self):
        self.network.assert_not_called()


class SandboxShowcaseActionTests(unittest.TestCase):
    """The buttons: each answers at once, from memory and the database."""

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.network = self.enterContext(patch(
            "socket.create_connection", side_effect=AssertionError("network forbidden")))
        self.service = sandbox_server.build_service(tmp, devices=sandbox_showcase.devices())
        self.addCleanup(self.service.db.close)
        self.addCleanup(self.service.orchestrator.join_workers, 5)
        sandbox_showcase.seed_showcase(self.service)
        app = create_app(self.service)
        app.wsgi_app = sandbox_server.wsgi_with_auto_login(app, "admin")
        self.client = app.test_client()
        self.client.get("/")

    def post(self, path, body=None):
        return self.client.post(path, json=body, headers={"X-CSRF-Token": "sandbox-csrf"})

    def test_calls_are_refused_by_the_sandbox_and_edits_stay_local(self):
        board = {c["name"]: c for c in self.client.get("/api/board").get_json()["classes"]}
        ended = self.post(f"/api/board/occurrences/{board['AP Calculus']['occurrence_id']}/end")
        self.assertEqual(ended.status_code, 207)
        self.assertTrue(all("sandbox" in f["error"] for f in ended.get_json()["failures"]))

        spanish = board["Spanish II"]
        redial = self.post(f"/api/sessions/{spanish['session_id']}/legs/"
                           f"{sandbox_showcase.DOWN_ROOM}/redial")
        self.assertEqual(redial.status_code, 202)
        dialled = self.post("/api/connect", {"devices": ["Applegate DL Room"],
                                             "destination": "88150"})
        self.assertEqual(dialled.status_code, 202)
        self.assertTrue(self.service.orchestrator.join_workers(5))
        leg = next(leg for leg in self.service.db.calls.session_legs(spanish["session_id"])
                   if leg["device_name"] == sandbox_showcase.DOWN_ROOM)
        self.assertIn("sandbox", leg["last_error"])
        placed = self.service.db.calls.session_legs(dialled.get_json()["session_id"])
        self.assertEqual([leg["state"] for leg in placed], ["failed"])
        self.assertIn("sandbox", placed[0]["last_error"])

        paused = self.post("/api/device/Applegate Studio/monitor", {"monitor": False})
        self.assertEqual(paused.get_json(), {"name": "Applegate Studio", "monitor": False,
                                             "persisted": True})
        saved = self.post("/api/vmrs", {"name": "Robotics", "alias": "88150"})
        self.assertEqual(saved.status_code, 201)             # and its Pexip sync is refused
        self.assertTrue(any("sandbox" in a["message"]
                            for a in self.service.db.alerts.active_alerts()))
        self.network.assert_not_called()

    def test_bell_times_always_make_a_seven_period_day(self):
        for minute in range(0, 24 * 60, 7):
            bells = sandbox_showcase.bell_times(minute)
            self.assertEqual(len({start for start, _end in bells.values()}), 7, minute)
            self.assertTrue(all(0 <= start < end < 24 * 60 for start, end in bells.values()))
            start, _end = bells[0]
            self.assertLessEqual(start, minute)              # period 0 has rung
            self.assertLess(minute - start, sandbox_showcase.PERIOD_MIN)
        self.assertEqual(sandbox_showcase.bell_times(10 * 60 + 37)[0], (615, 670))
        self.assertEqual(sorted(sandbox_showcase.bell_times(23 * 60 + 50)), list(range(-3, 4)))


if __name__ == "__main__":
    unittest.main()
