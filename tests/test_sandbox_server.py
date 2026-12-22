"""tools/sandbox_server.py: the UI sandbox must be unable to reach the fleet.

dl_sentinel.py refuses to start from a checkout (2026-10-14), and points
here instead, so these tests pin what makes the sandbox safe — its own
config with no real device and no scheduler, its own database, and no
started threads — and that its demo data shows every tutoring variance.
"""

import ipaddress
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import sandbox_server                                  # noqa: E402

from sentinel.web import create_app                    # noqa: E402

TODAY = date(2026, 10, 14)                             # a Wednesday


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
        # RFC 5737 TEST-NET-1: documentation space, never routed.
        self.assertIn(ipaddress.ip_address(device["ip"]),
                      ipaddress.ip_network("192.0.2.0/24"))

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


if __name__ == "__main__":
    unittest.main()
