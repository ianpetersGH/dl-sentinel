"""Scoped credentials exercise the real gate, projections and MCP transport."""

import io
import json
import unittest
from urllib.error import HTTPError
from urllib.parse import urlsplit
from unittest.mock import patch

from sentinel.config import ConfigError, WebAPITokenConfig, _load_web, require_web_config
from sentinel.diagnostic_targets import approved_target
from sentinel.mcp_adapter import APIError, MCPServer, SentinelAPI
from sentinel.web import create_app
from fixtures import WebTestCase, make_config
from helpers import TEST_API_TOKEN, make_test_web_config

SCOPED_TOKEN = "synthetic-tutoring-token-0123456789abcdef"


class CredentialTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.credential = WebAPITokenConfig("office-reader", SCOPED_TOKEN, ("tutoring.view",))
        self.service.config.web.api_tokens = [self.credential]
        self.bearer = self.app.test_client()
        self.headers = {"Authorization": f"Bearer {SCOPED_TOKEN}"}

    def test_scoped_read_has_no_fleet_schedule_or_diagnostic_data(self):
        response = self.bearer.get("/api/tutoring/sessions", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sessions"], [])
        for url in ("/api/status", "/api/agent/jobs", "/api/schedule/series", "/api/log"):
            response = self.bearer.get(url, headers=self.headers)
            self.assertEqual(response.status_code, 403, url)
            self.assertEqual(set(response.json), {"description"})
        nav = self.bearer.get("/api/nav", headers=self.headers)
        self.assertEqual(set(nav.json), {"generated_at", "tutoring"})

    def test_no_scope_and_disable_are_immediate(self):
        self.credential.scopes = ()
        self.assertEqual(self.bearer.get("/api/tutoring/sessions", headers=self.headers).status_code, 403)
        self.credential.enabled = False
        self.assertEqual(self.bearer.get("/api/tutoring/sessions", headers=self.headers).status_code, 401)

    def test_rotation_can_overlap_then_revoke_old_token(self):
        new_token = SCOPED_TOKEN + "-replacement"
        self.service.config.web.api_tokens.append(WebAPITokenConfig("replacement", new_token, ("tutoring.view",)))
        for token in (SCOPED_TOKEN, new_token):
            self.assertEqual(self.bearer.get("/api/tutoring/sessions", headers={"Authorization": "Bearer " + token}).status_code, 200)
        self.credential.enabled = False
        self.assertEqual(self.bearer.get("/api/tutoring/sessions", headers=self.headers).status_code, 401)
        self.assertEqual(self.bearer.get("/api/tutoring/sessions", headers={"Authorization": "Bearer " + new_token}).status_code, 200)

    def test_operator_scope_preserves_live_control_and_deploy_boundaries(self):
        self.credential.scopes = ("operator",)
        self.assertEqual(self.bearer.get("/api/status", headers=self.headers).status_code, 200)
        self.assertEqual(self.bearer.post("/api/connect", headers=self.headers, json={}).status_code, 403)
        self.service.config.web.deploy_token = "deploy-" + "x" * 32
        self.assertEqual(self.bearer.get("/api/admin/upgrade/status", headers=self.headers).status_code, 401)
        self.assertEqual(self.bearer.get("/api/status", headers={"Authorization": "Bearer " + self.service.config.web.deploy_token}).status_code, 401)

    def test_scopes_do_not_skip_method_allowlist_or_request_validation(self):
        self.credential.scopes = ("schedule.write",)
        self.assertEqual(self.bearer.post("/api/schedule/series", headers=self.headers, json={}).status_code, 400)
        self.assertEqual(self.bearer.get("/api/schedule/series", headers=self.headers).status_code, 403)
        self.assertEqual(self.bearer.post("/api/agent/codec/reboot/prepare", headers=self.headers, json={}).status_code, 403)

    def test_named_credentials_are_masked_in_effective_config_and_audit(self):
        effective = self.service.config.effective_dict()
        self.assertEqual(effective["web"]["api_tokens"][0]["token"], "***")
        self.bearer.post("/api/tutoring/import/commit", headers=self.headers, json={})
        rows = self.service.db.conn.execute("SELECT detail FROM events WHERE kind='access_audit'").fetchall()
        text = json.dumps(rows)
        self.assertIn("api:office-reader", text)
        self.assertNotIn(SCOPED_TOKEN, text)

    def test_typed_mcp_drives_real_flask_scope_and_validator_contracts(self):
        client = self.bearer

        def transport(method, url, *, data=None, headers=None, **kwargs):
            parsed = urlsplit(url)
            response = client.open(parsed.path + ("?" + parsed.query if parsed.query else ""),
                                   method=method, data=data, headers=headers)
            if response.status_code >= 400:
                raise HTTPError(url, response.status_code, "refused", response.headers, io.BytesIO(response.data))
            return response.status_code, dict(response.headers), response.data

        mcp = MCPServer(SentinelAPI("http://sentinel.invalid", SCOPED_TOKEN, transport=transport))
        self.assertEqual(mcp.call_tool("list_tutoring_sessions", {"date": "2026-12-04"})["sessions"], [])
        with self.assertRaisesRegex(APIError, "HTTP 403"):
            mcp.call_tool("get_fleet_status", {})
        with self.assertRaisesRegex(APIError, "HTTP 400"):
            mcp.call_tool("list_tutoring_sessions", {"date": "2026-99-99"})
        self.credential.enabled = False
        with self.assertRaisesRegex(APIError, "HTTP 401"):
            mcp.call_tool("list_tutoring_sessions", {})


class ConfigPolicyTests(unittest.TestCase):
    def test_short_credential_can_be_read_offline_but_runtime_refuses(self):
        for token in ("a", "a" * 31):
            web = make_test_web_config(api_token=token)
            with self.assertRaisesRegex(ConfigError, "rotate the live token"):
                require_web_config(web)
            self.assertEqual(_load_web({"api_token": token}, []).api_token, token)
        self.assertIsNotNone(require_web_config(make_test_web_config(api_token="x" * 32)))

    def test_named_only_tokens_work_and_none_are_granted_implicit_scope(self):
        web = make_test_web_config(api_token="")
        web.api_tokens = [WebAPITokenConfig("reader", SCOPED_TOKEN)]
        self.assertIs(require_web_config(web), web)
        web.api_tokens[0].token = "short"
        with self.assertRaises(ConfigError):
            require_web_config(web)

    def test_credential_and_target_configuration_rejects_ambiguity(self):
        good = {"name": "reader", "token": SCOPED_TOKEN, "scopes": ["tutoring.view"]}
        for bad in ({"api_tokens": "bad"}, {"api_tokens": [good, good]},
                    {"api_tokens": [{**good, "scopes": ["everything"]}]},
                    {"api_tokens": [{**good, "enabled": "yes"}]},
                    {"api_tokens": [{**good, "token": ""}]},
                    {"api_token": SCOPED_TOKEN, "api_tokens": [good]},
                    {"api_token": SCOPED_TOKEN, "deploy_token": SCOPED_TOKEN},
                    {"deploy_token": SCOPED_TOKEN, "api_tokens": [good]},
                    {"diagnostic_targets": ["controller.example.org"]}):
            with self.subTest(config=bad), self.assertRaises(ConfigError):
                _load_web(bad, [])
        self.assertEqual(_load_web({"api_tokens": [good]}, []).api_tokens[0].scopes, ("tutoring.view",))

    def test_token_minimum_is_enforced_before_web_app_is_created(self):
        from fixtures import make_service
        service = make_service(make_config(web=make_test_web_config(api_token="short")))
        self.addCleanup(service.db.close)
        with self.assertRaises(ConfigError):
            create_app(service)


class DiagnosticTargetTests(WebTestCase):
    def test_targets_are_explicit_not_all_private_addresses(self):
        config = self.service.config
        config.devices[0].ip = "198.51.100.10"
        config.web.diagnostic_targets = ["192.0.2.0/28"]
        for address in ("198.51.100.10", "192.0.2.5"):
            self.assertTrue(approved_target(address, config))
        for address in ("198.51.100.102", "127.0.0.1", "169.254.169.254", "192.0.2.25", "host.example", None):
            self.assertFalse(approved_target(address, config), address)

    def test_probe_refuses_before_starting_a_network_job(self):
        controller = {"asset_id": "fixture", "school": "Scratch", "room": "Fixture", "model": "Fake", "ip": "198.51.100.102"}
        with patch.object(self.service.agent_jobs, "start", return_value={"id": "fake"}) as start:
            response = self.app.test_client().post("/api/agent/crestron/probe", json={"controllers": [controller]},
                                                   headers={"Authorization": "Bearer " + TEST_API_TOKEN})
            self.assertEqual(response.status_code, 403)
            start.assert_not_called()
            self.service.config.web.diagnostic_targets = ["198.51.100.102"]
            response = self.app.test_client().post("/api/agent/crestron/probe", json={"controllers": [controller]},
                                                   headers={"Authorization": "Bearer " + TEST_API_TOKEN})
            self.assertEqual(response.status_code, 202)
            start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
