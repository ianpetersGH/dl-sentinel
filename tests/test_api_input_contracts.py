"""Malformed requests must fail before jobs, calls or reviewed tokens change."""

import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from fixtures import WebTestCase
from sentinel.upgrade import signing
from sentinel.web import upgrade


class InputContractTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app.config["INSTALL_DIR"] = self.temp.name
        self.service.config.web.deploy_token = "synthetic-deploy-secret-" * 3
        self.series_id = self.service.db.schedule.insert_series(
            "Synthetic class", "60001", "09:00", "10:00", "0,1,2,3,4",
            "2026-01-01", "2099-12-31", '["Room A"]')

    def post(self, path, raw=b"", *, signed=False, content_type="application/json"):
        headers = {"X-CSRF-Token": self.csrf_token}
        if signed:
            headers[signing.HEADER] = signing.make_header(
                self.service.config.web.deploy_token, "POST", path, raw)
        return self.client.post(path, data=raw, content_type=content_type,
                                headers=headers)

    def test_nonobject_and_malformed_bodies_never_start_work(self):
        paths = [
            "/api/alerts/ack", "/api/connect",
            f"/api/schedule/series/{self.series_id}/pause",
            "/api/schedule/occurrences/1/cancel",
            "/api/sessions/1/legs/Room%20A/redial",
            "/api/agent/codec/config-snapshot", "/api/codec-configs/check",
        ]
        with patch.object(self.service.agent_jobs, "start") as job, \
                patch.object(self.service.orchestrator, "connect_now") as connect, \
                patch.object(self.service.orchestrator, "redial_leg") as redial:
            for path in paths:
                for raw in (b"[]", b"[1]", b"null", b"false", b"0", b'"text"', b"{bad"):
                    with self.subTest(path=path, raw=raw):
                        response = self.post(path, raw)
                        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
                        self.assertIn("JSON object", response.get_json()["description"])
            job.assert_not_called()
            connect.assert_not_called()
            redial.assert_not_called()
        self.assertFalse(self.service.db.schedule.get_series(self.series_id)["paused"])

    def test_empty_optional_body_preserves_default_but_non_json_does_not(self):
        path = f"/api/schedule/series/{self.series_id}/pause"
        refused = self.post(path, b"paused=false", content_type="application/x-www-form-urlencoded")
        self.assertEqual(refused.status_code, 400)
        self.assertFalse(self.service.db.schedule.get_series(self.series_id)["paused"])
        accepted = self.post(path)
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.get_json()["paused"])
        with patch.object(self.service.agent_jobs, "start", return_value={"id": "job"}) as start:
            accepted = self.post("/api/agent/codec/config-snapshot")
        self.assertEqual(accepted.status_code, 202)
        start.assert_called_once()

    def test_boolean_alert_id_does_not_acknowledge_alert_one(self):
        alert = self.service.db.alerts.insert_alert(
            "2026-12-04T12:00:00", "warning", "Synthetic", "Keep open")
        self.assertEqual(alert, 1)
        for ids in ([True], [False], [0], [-1], ["1"], [2**63], [1, 2**100]):
            response = self.post("/api/alerts/ack", json.dumps({"ids": ids}).encode())
            self.assertEqual(response.status_code, 400)
            self.assertEqual(len(self.service.db.alerts.active_alerts()), 1)
        self.assertEqual(self.post("/api/alerts/ack", b'{"ids":[1]}').get_json(), {"resolved": 1})

    def test_signed_mutations_reject_nonobjects_before_reading_config_or_launching(self):
        for path in ("/api/admin/config/prepare", "/api/admin/config/apply",
                     "/api/admin/upgrade/apply", "/api/admin/upgrade/rollback"):
            for raw in (b"[]", b"[1]", b"null", b"false", b"{bad", b""):
                with self.subTest(path=path, raw=raw), patch.object(upgrade, "_start_updater") as start:
                    response = self.post(path, raw, signed=True)
                    self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
                    start.assert_not_called()
        self.assertFalse((Path(self.temp.name) / "sentinel_config.json").exists())

    def test_invalid_upgrade_flags_do_not_consume_reviewed_token(self):
        with self.app.app_context():
            table, _lock = upgrade._tokens()
        table["reviewed"] = {"expires": time.time() + 300}
        for field in ("allow_outside_window", "simulate_health_failure", "allow_test_failure"):
            for invalid in ("false", "true", 1, [], {}):
                with self.subTest(field=field, value=invalid), patch.object(upgrade, "_start_updater") as start:
                    raw = json.dumps({"token": "reviewed", field: invalid}).encode()
                    response = self.post("/api/admin/upgrade/apply", raw, signed=True)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("reviewed", table)
                    start.assert_not_called()

    def test_rollback_unhashable_identifier_is_a_clean_refusal(self):
        response = self.post("/api/admin/upgrade/rollback", b'{"backup_id":[]}', signed=True)
        self.assertEqual(response.status_code, 404)
