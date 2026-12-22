"""Web API endpoints via the Flask test client (no server, no network)."""

import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sentinel import build as build_module
from sentinel.config import ConfigError, WebConfig
from sentinel.constants import STATUS_OK
from sentinel.status import PollResult
from sentinel.web import SAFE_METHODS, create_app
from fixtures import (WebTestCase, finished_jobs, make_config, make_service,
                      room, seed_session)
from helpers import (TEST_ADMIN_PASSWORD, TEST_ADMIN_USER, TEST_API_TOKEN,
                     authenticated_client, make_test_web_config)

TOKEN = "sekrit"

# Every write the bearer token reaches, named here rather than read from the
# views' @bearer_allowed marks, so admitting a new one changes this list.
# Never a URL prefix: the board's end and extend routes are the reason.
# Agent-driven upgrade routes (#551): outside the session/bearer gate on
# purpose, each checking its own deploy signature (sentinel/web/upgrade.py,
# tests/test_upgrade_routes.py). Adding a route here is a security decision.
DEPLOY_SIGNED = frozenset({
    "upgrade.api_stage", "upgrade.api_apply", "upgrade.api_status",
    "upgrade.api_backups", "upgrade.api_rollback", "upgrade.api_clear",
    # Config-only changes (#583 C2): same signature, same token.
    "config_change.api_prepare", "config_change.api_apply",
})

BEARER_WRITES = frozenset({
    "schedule.api_post_series", "schedule.api_copy_series",
    "schedule.api_delete_series", "schedule.api_pause_series",
    "schedule.api_post_exception", "schedule.api_delete_exception",
    "schedule.api_preview_exception", "schedule.api_cancel_occurrence",
    "schedule.api_uncancel_occurrence", "schedule.api_schedule_apply",
    "destinations.api_post_vmr", "destinations.api_delete_vmr",
    "destinations.api_post_external_destination",
    "destinations.api_patch_external_destination",
    "destinations.api_parse_external_destination",
    "destinations.api_delete_external_destination",
    "imports.api_import_dry_run", "imports.api_import_commit",
    "imports.api_junction_save_site", "imports.api_junction_dry_run",
    "imports.api_junction_commit",
    "fleet.api_set_dial_direction",
    "agent.api_agent_codec_snapshot", "agent.api_agent_auto_answer_survey",
    "agent.api_agent_pexip_routing_report", "agent.api_agent_pexip_capture",
    "agent.api_agent_pexip_smoke_check",
    "agent.api_agent_pexip_smoke_check_write",
    "agent.api_agent_crestron_probe", "agent.api_agent_listenport_prepare",
    "agent.api_agent_listenport_apply",
    "agent.api_agent_http_feedback_prepare",
    "agent.api_agent_http_feedback_apply", "agent.api_agent_reboot_prepare",
    "agent.api_agent_reboot_apply", "agent.api_agent_hangup_prepare",
    "agent.api_agent_hangup_apply",
    "agent.api_agent_codec_config_prepare",
    "agent.api_agent_codec_config_apply",
    "tutoring.api_import_dry_run", "tutoring.api_import_commit",
    "zoom.api_post_zoom_meeting",
    "zoom_migration.prepare", "zoom_migration.apply", "zoom_migration.reconcile",
    "zoom_migration.refresh_plan", "zoom_migration.prepare_rollback", "zoom_migration.rollback",
    "zoom_migration.abandon",
    "closings.api_fetch_now", "closings.api_truth",
    "configs.api_codec_config_check",
})


def _example_url(rule):
    """A concrete URL for a Flask rule, filling any converters with sample
    values so the rule can actually be called."""
    samples = {}
    for name in rule.arguments:
        converter = rule._converters[name].__class__.__name__.lower()
        samples[name] = 1 if "integer" in converter else "2026-01-01"
    return rule.build(samples, append_unknown=False)[1]


class AuthenticationTests(WebTestCase):
    logged_in = False

    def test_login_screen_and_generic_failure(self):
        page = self.client.get("/login")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'DL SENTINEL', page.data)
        self.assertIn(b'type="password"', page.data)

        for username, password in (("wrong", TEST_ADMIN_PASSWORD),
                                   (TEST_ADMIN_USER, "wrong")):
            response = self.client.post(
                "/login", data={"username": username, "password": password})
            self.assertEqual(response.status_code, 401)
            self.assertIn(b"Invalid username or password.", response.data)
            self.assertNotIn(password.encode(), response.data)
        self.assertFalse(any("wrong" in line for line in self.service.log_lines()))

    def test_successful_login_sets_a_browser_session_cookie(self):
        response = self.client.post(
            "/login", data={"username": TEST_ADMIN_USER,
                             "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("; Secure", cookie)
        self.assertNotIn("Max-Age=", cookie)
        self.assertNotIn("Expires=", cookie)
        self.assertNotIn(TEST_ADMIN_PASSWORD, cookie)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        with self.client.session_transaction() as state:
            self.assertIs(state["authenticated"], True)
            self.assertGreaterEqual(len(state["csrf_token"]), 32)
            self.assertNotIn("password", state)

    def test_unicode_login_names_fail_normally_in_forms_and_json(self):
        for mode in ("data", "json"):
            names = ("café", "教師") + (("\ud800",) if mode == "json" else ())
            for username in names:
                with self.subTest(mode=mode, username=username):
                    response = self.client.post("/login", **{mode: {
                        "username": username, "password": TEST_ADMIN_PASSWORD}})
                    self.assertEqual(response.status_code, 401)
                    self.assertIn(b"Invalid username or password.", response.data)
                    with self.client.session_transaction() as state:
                        self.assertNotIn("authenticated", state)

    def test_configured_unicode_login_name_can_sign_in(self):
        self.service.config.web.users[0].username = "café"
        response = self.client.post("/login", json={
            "username": "café", "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as state:
            self.assertEqual(state["username"], "café")

    def test_json_login_returns_the_csrf_value_for_direct_clients(self):
        response = self.client.post(
            "/login", json={"username": TEST_ADMIN_USER,
                            "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])
        with self.client.session_transaction() as state:
            self.assertEqual(response.get_json()["csrf_token"],
                             state["csrf_token"])

    def test_safe_next_is_preserved_and_external_redirects_are_rejected(self):
        response = self.client.post(
            "/login?next=/reports?from=2026-01-01",
            data={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.headers["Location"],
                         "/reports?from=2026-01-01")

        for target in ("https://evil.example/path", "//evil.example/path",
                       "/\\evil.example/path", "relative/path"):
            client = self.app.test_client()
            response = client.post(
                "/login", data={"username": TEST_ADMIN_USER,
                                "password": TEST_ADMIN_PASSWORD,
                                "next": target})
            self.assertEqual(response.headers["Location"], "/")

    def test_every_non_public_route_is_gated_by_default(self):
        public = {"auth.login", "fleet.healthz", "static"}
        checked = 0
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint in public or rule.endpoint in DEPLOY_SIGNED:
                continue
            url = _example_url(rule)
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                response = self.client.open(url, method=method, json={})
                if url == "/api" or url.startswith("/api/"):
                    self.assertEqual(
                        response.status_code, 401,
                        f"{method} {rule} was accessible without login")
                    self.assertEqual(response.get_json(),
                                     {"description": "Login required."})
                else:
                    self.assertEqual(response.status_code, 302,
                                     f"{method} {rule} did not redirect to login")
                    self.assertIn("/login?next=", response.headers["Location"])
                checked += 1
        self.assertGreater(checked, 40)

        self.assertEqual(self.client.get("/api/not-a-route").status_code, 401)
        unknown_page = self.client.get("/not-a-route")
        self.assertEqual(unknown_page.status_code, 302)
        self.assertIn("/login?next=", unknown_page.headers["Location"])

    def test_health_and_static_assets_remain_public(self):
        self.assertIn(self.client.get("/healthz").status_code, (200, 503))
        response = self.client.get("/static/js/api.js")
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_csrf_is_required_for_authenticated_mutations(self):
        client = authenticated_client(self.app, "expected-csrf")
        missing = client.post("/api/alerts/ack", json={"ids": [1]})
        wrong = client.post("/api/alerts/ack", json={"ids": [1]},
                            headers={"X-CSRF-Token": "wrong"})
        valid = client.post("/api/alerts/ack", json={"ids": [1]},
                            headers={"X-CSRF-Token": "expected-csrf"})
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(valid.status_code, 200)

    def test_logout_clears_the_session(self):
        client = authenticated_client(self.app, "logout-csrf")
        response = client.post(
            "/logout", data={"csrf_token": "logout-csrf"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        self.assertEqual(client.get("/api/status").status_code, 401)

    def test_session_survives_restart_with_same_secret_key(self):
        first = authenticated_client(self.app, "restart-csrf")
        old_cookie = first.get_cookie("session")
        self.assertIsNotNone(old_cookie)

        restarted = create_app(self.service).test_client()
        restarted.set_cookie("session", old_cookie.value)
        self.assertEqual(restarted.get("/api/status").status_code, 200)

        # A rotated secret_key invalidates older session cookies.
        self.service.config.web = make_test_web_config(
            secret_key="different-secret-key-0123456789abcdef0123456789")
        rotated = create_app(self.service).test_client()
        rotated.set_cookie("session", old_cookie.value)
        self.assertEqual(rotated.get("/api/status").status_code, 401)

    def test_create_app_refuses_to_start_when_web_config_is_incomplete(self):
        cases = (
            (WebConfig(), ["web.secret_key", "web.api_token", "web.users"]),
            (make_test_web_config(secret_key=""), ["web.secret_key"]),
            (make_test_web_config(api_token=""), ["web.api_token"]),
            (make_test_web_config(users=[]), ["web.users"]),
        )
        for web, missing in cases:
            with self.subTest(missing=missing):
                service = make_service(make_config([room()], web=web))
                self.addCleanup(service.db.close)
                with self.assertRaises(ConfigError) as ctx:
                    create_app(service)
                msg = str(ctx.exception)
                for field in missing:
                    self.assertIn(field, msg)
                self.assertIn("tools/hash_password.py", msg)
                self.assertIn("UPGRADE_WITH_CONFIG_CHANGE.txt", msg)

    def test_bearer_read_is_stateless_and_survives_a_restart(self):
        headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}

        response = self.client.get("/api/status", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIsNone(self.client.get_cookie("session"))

        restarted = create_app(self.service).test_client()
        response = restarted.get("/api/status", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIsNone(restarted.get_cookie("session"))

    def test_invalid_bearer_uses_the_ordinary_api_401(self):
        for value in ("Bearer wrong", "Bearer café", "Bearer 教師",
                      "Basic wrong", "Bearer", ""):
            headers = {"Authorization": value} if value else {}
            response = self.client.get("/api/status", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.get_json(),
                             {"description": "Login required."})
            self.assertNotIn("Set-Cookie", response.headers)

    def test_configured_unicode_bearer_token_can_authenticate(self):
        self.service.config.web.api_token = "café-test-token"
        response = self.client.get("/api/status", headers={
            "Authorization": "Bearer café-test-token"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Set-Cookie", response.headers)

    def test_only_the_declared_routes_skip_the_login_gate_for_a_signature(self):
        marked = {rule.endpoint for rule in self.app.url_map.iter_rules()
                  if getattr(self.app.view_functions[rule.endpoint],
                             "deploy_signed", False)}
        self.assertEqual(marked, DEPLOY_SIGNED)

    def test_deploy_routes_are_off_without_a_deploy_token(self):
        # The test config has no web.deploy_token: every route 404s, to a
        # session and to the API bearer token alike.
        admin = authenticated_client(self.app, "csrf")
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint not in DEPLOY_SIGNED:
                continue
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                for client, headers in (
                        (self.client, {}),
                        (self.client, {"Authorization": f"Bearer {TEST_API_TOKEN}"}),
                        (admin, {"X-CSRF-Token": "csrf"})):
                    response = client.open(rule.rule, method=method, json={},
                                           headers=headers)
                    self.assertEqual(response.status_code, 404,
                                     f"{method} {rule.rule}")

    def test_bearer_never_opens_html(self):
        response = self.client.get(
            "/", headers={"Authorization": f"Bearer {TEST_API_TOKEN}"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login?next=", response.headers["Location"])
        self.assertNotIn("Set-Cookie", response.headers)

    def test_session_auth_takes_precedence_over_an_invalid_bearer(self):
        client = authenticated_client(self.app, "expected-csrf")
        response = client.post(
            "/api/alerts/ack", json={"ids": [1]},
            headers={"Authorization": "Bearer wrong",
                     "X-CSRF-Token": "expected-csrf"})
        self.assertEqual(response.status_code, 200)

    def test_every_api_route_has_an_explicit_bearer_policy(self):
        headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        checked = 0
        for rule in self.app.url_map.iter_rules():
            url = _example_url(rule)
            if not (url == "/api" or url.startswith("/api/")):
                continue
            if rule.endpoint in DEPLOY_SIGNED:
                continue
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                response = self.client.open(
                    url, method=method, json={}, headers=headers)
                allowed = (method in SAFE_METHODS
                           or rule.endpoint in BEARER_WRITES)
                if allowed:
                    self.assertNotIn(
                        response.status_code, (401, 403),
                        f"{method} {rule} was rejected for bearer access")
                else:
                    self.assertEqual(
                        response.status_code, 403,
                        f"{method} {rule} escaped the session-only boundary")
                    self.assertEqual(response.get_json(), {
                        "description": "This route requires an operator session."
                    })
                checked += 1
        self.assertGreater(checked, 35)

    def test_bearer_can_flip_the_dial_direction_without_a_restart(self):
        # #338: the runtime rollback for the global default. Read, set,
        # observe on the live config (what the scheduler reads at the bell),
        # on /api/status and /healthz, then clear back to the file.
        headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        state = self.client.get("/api/settings/dial-direction",
                                headers=headers).get_json()
        self.assertEqual(state, {"effective": "pexip", "source": "config",
                                 "config": "pexip", "override": None,
                                 "pexip_configured": False})

        response = self.client.post("/api/settings/dial-direction",
                                    json={"direction": "codec"}, headers=headers)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual((body["effective"], body["source"], body["config"]),
                         ("codec", "override", "pexip"))
        self.assertIn("next class", body["note"])
        self.assertEqual(self.service.config.dial_direction, "codec")
        self.assertEqual(
            self.client.get("/api/status", headers=headers)
                .get_json()["dial_direction"]["source"], "override")
        self.assertEqual(
            self.client.get("/healthz", headers=headers)
                .get_json()["dial_direction"]["effective"], "codec")

        # Persisted: a fresh service on the same database starts overridden.
        again = make_service(make_config([room()]), db=self.service.db)
        self.assertEqual(again.config.dial_direction, "codec")

        response = self.client.post("/api/settings/dial-direction",
                                    json={"direction": None}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["source"], "config")
        self.assertEqual(self.service.config.dial_direction, "pexip")

    def test_dial_direction_rejects_anything_but_the_two_directions(self):
        headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        for body in ({"direction": "sideways"}, {"direction": 1}, {}, [], None):
            response = self.client.post("/api/settings/dial-direction",
                                        json=body, headers=headers)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(self.service.config.dial_direction, "pexip")

    def test_bearer_can_complete_the_schedule_and_vmr_round_trip(self):
        headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        series = {
            "name": "Agent-created class",
            "vmr_alias": "60099",
            "start_time": "09:00",
            "end_time": "09:45",
            "start_date": "2099-09-01",
            "end_date": "2099-12-31",
            "days_of_week": [0, 2, 4],
            "participants": ["Room A"],
        }

        created = self.client.post(
            "/api/schedule/series", json=series, headers=headers)
        self.assertEqual(created.status_code, 201)
        series_id = created.get_json()["id"]

        listed = self.client.get(
            "/api/schedule/series", headers=headers).get_json()["series"]
        self.assertEqual([row["id"] for row in listed], [series_id])

        edited = {**series, "id": series_id, "name": "Agent-edited class"}
        response = self.client.post(
            "/api/schedule/series", json=edited, headers=headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["id"], series_id)

        copied = self.client.post(
            f"/api/schedule/series/{series_id}/copy", headers=headers)
        self.assertEqual(copied.status_code, 200)
        self.assertEqual(copied.get_json()["name"], "Agent-edited class (copy)")

        conflict = self.client.post(
            "/api/schedule/series", json=series, headers=headers)
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("Agent-edited class", conflict.get_json()["description"])

        added_exception = self.client.post(
            "/api/schedule/exceptions",
            json={"date": "2099-10-01", "reason": "test"},
            headers=headers)
        self.assertEqual(added_exception.status_code, 201)
        removed_exception = self.client.delete(
            "/api/schedule/exceptions/2099-10-01", headers=headers)
        self.assertEqual(removed_exception.status_code, 200)

        # The MCP pause_series / resume_series / unpause_series tools.
        for path, body, want in (("pause", {"paused": True}, True),
                                 ("pause", {"paused": False}, False),
                                 ("pause", {"paused": True}, True)):
            response = self.client.post(
                f"/api/schedule/series/{series_id}/{path}", json=body,
                headers=headers)
            self.assertEqual(response.status_code, 200, path)
            self.assertIs(response.get_json()["paused"], want, path)

        retired = self.client.delete(
            f"/api/schedule/series/{series_id}", headers=headers)
        self.assertEqual(retired.status_code, 200)

        vmr = self.client.post(
            "/api/vmrs", json={"name": "Agent VMR", "alias": "60099"},
            headers=headers)
        self.assertEqual(vmr.status_code, 201)
        vmr_id = vmr.get_json()["id"]
        deleted_vmr = self.client.delete(
            f"/api/vmrs/{vmr_id}", headers=headers)
        self.assertEqual(deleted_vmr.status_code, 200)


class ListenPortApplyWebTests(WebTestCase):
    logged_in = False

    def devices(self):
        return []

    def setUp(self):
        super().setUp()
        self.service.orchestrator.pexip = object()
        self.headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}

    def test_verify_requires_explicit_alias_before_starting_a_job(self):
        for fields in ({}, {"conference": None}, {"conference": ""},
                       {"conference": "  "}, {"conference": 123},
                       {"conference": "test-vmr", "verify_dial": "false"}):
            with self.subTest(fields=fields):
                with patch.object(self.service.agent_jobs, "start") as start, \
                     patch("sentinel.codec_fixes.apply_listenport") as apply:
                    response = self.client.post("/api/agent/codec/listenport/apply",
                                                json={"plan": {}, **fields}, headers=self.headers)
                    self.assertEqual(response.status_code, 400)
                    start.assert_not_called()
                    apply.assert_not_called()

    def test_explicit_alias_is_used_and_skipped_verification_needs_none(self):
        for fields in ({"conference": " test-vmr "}, {"verify_dial": False}):
            with self.subTest(fields=fields):
                with patch.object(self.service.agent_jobs, "start", return_value={"id": "job"}) as start, \
                     patch("sentinel.dialout_probe.DialoutProbe") as probe, \
                     patch("sentinel.codec_fixes.apply_listenport") as apply:
                    response = self.client.post("/api/agent/codec/listenport/apply",
                                                json={"plan": {}, **fields}, headers=self.headers)
                    self.assertEqual(response.status_code, 202)
                    start.call_args.args[1]()
                    verify = apply.call_args.kwargs["verify_fn"]
                    if fields.get("verify_dial", True):
                        device = object()
                        verify(device)
                        probe.return_value.run.assert_called_once_with(device, "test-vmr")
                    else:
                        self.assertIsNone(verify)
                        probe.return_value.run.assert_not_called()


class AgentJobsListWebTests(WebTestCase):
    """GET /api/agent/jobs: unchanged without parameters; summary, limit
    and filters on request (a full listing reached 1.2M characters)."""

    logged_in = False

    def setUp(self):
        super().setUp()
        self.headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        self.service.agent_jobs = finished_jobs(
            ("codec_config_snapshot",
             {"devices": [{"room": f"Room {n}", "raw": "x" * 20000}
                          for n in range(10)],
              "history": {"summary": {"read": 10, "drifted": 0}}}),
            ("listenport_apply", RuntimeError("codec refused")),
            ("codec_config_apply",
             {"ok": True, "counts": {"applied": 2}, "results": [{}, {}]}),
            ("pexip_routing_report", {"rules": [1, 2, 3]}))

    def get(self, query=""):
        response = self.client.get("/api/agent/jobs" + query,
                                   headers=self.headers)
        return response.status_code, response.get_json()

    def job(self, operation):
        return next(job for job in self.service.agent_jobs.list()["completed"]
                    if job["operation"] == operation)

    def get_job(self, operation, query=""):
        response = self.client.get(
            f"/api/agent/jobs/{self.job(operation)['id']}{query}",
            headers=self.headers)
        return response.status_code, response.get_json()

    def test_one_job_is_whole_unless_asked_otherwise(self):
        whole = json.loads(json.dumps(self.job("codec_config_snapshot")))
        status, body = self.get_job("codec_config_snapshot")
        self.assertEqual((status, body), (200, whole))
        self.assertGreater(len(json.dumps(body)), 200000)

    def test_one_job_as_a_summary_or_for_some_rooms(self):
        _, body = self.get_job("codec_config_snapshot", "?summary=1")
        self.assertNotIn("result", body)
        self.assertEqual(body["result_lengths"]["devices"], 10)
        self.assertLess(len(json.dumps(body)), 1000)

        _, body = self.get_job("codec_config_snapshot",
                               "?room=Room%203&room=room%207&room=Nowhere")
        self.assertEqual([row["room"] for row in body["result"]["devices"]],
                         ["Room 3", "Room 7"])
        # Everything that is not a list of room rows is as it was.
        self.assertEqual(body["result"]["history"],
                         {"summary": {"read": 10, "drifted": 0}})
        self.assertEqual(body["result_filter"]["kept"], {"devices": 2})
        self.assertEqual(body["result_filter"]["dropped"], {"devices": 8})
        self.assertEqual(body["result_filter"]["not_found"], ["Nowhere"])
        self.assertIn("apply tool", body["result_filter"]["note"])

        _, body = self.get_job("codec_config_snapshot",
                               "?summary=true&room=Room%203")
        self.assertNotIn("result", body)
        self.assertEqual(body["result_lengths"]["devices"], 1)
        self.assertEqual(body["result_filter"]["kept"], {"devices": 1})

    def test_a_failed_job_and_a_bad_summary_value(self):
        _, body = self.get_job("listenport_apply", "?summary=1&room=Room%201")
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["error"]["message"], "codec refused")
        self.assertEqual(body["result_filter"]["not_found"], ["Room 1"])
        status, _ = self.get_job("listenport_apply", "?summary=maybe")
        self.assertEqual(status, 400)

    def test_without_parameters_the_listing_is_unchanged(self):
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body, json.loads(json.dumps(
            self.service.agent_jobs.list())))
        self.assertEqual(set(body), {"active", "completed", "retention"})
        self.assertEqual(len(body["completed"][-1]["result"]["devices"]), 10)

    def test_summary_drops_result_bodies_newest_first(self):
        status, body = self.get("?summary=1")
        self.assertEqual(status, 200)
        self.assertEqual([job["operation"] for job in body["completed"]],
                         ["pexip_routing_report", "codec_config_apply",
                          "listenport_apply", "codec_config_snapshot"])
        for job in body["completed"]:
            self.assertNotIn("result", job)
        snapshot = body["completed"][-1]
        self.assertGreater(snapshot["result_size"], 200000)
        self.assertEqual(snapshot["result_lengths"],
                         {"devices": 10, "history": 1})
        applied = body["completed"][1]
        self.assertIs(applied["result_ok"], True)
        self.assertEqual(applied["result_counts"], {"applied": 2})
        failed = body["completed"][2]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], {"type": "RuntimeError",
                                           "message": "codec refused"})
        self.assertEqual(failed["result_size"], 0)
        self.assertEqual(body["total_completed"], 4)
        self.assertEqual(body["limit"], 20)
        self.assertIn("get_job", body["note"])
        self.assertLess(len(json.dumps(body)), 3000)

    def test_limit_and_filters(self):
        _, body = self.get("?summary=1&limit=2")
        self.assertEqual(len(body["completed"]), 2)
        self.assertEqual((body["total_completed"], body["matched"]), (4, 4))

        _, body = self.get("?summary=1&status=failed")
        self.assertEqual([job["operation"] for job in body["completed"]],
                         ["listenport_apply"])
        self.assertEqual(body["matched"], 1)

        _, body = self.get("?summary=1&operation=codec_config_snapshot")
        self.assertEqual(len(body["completed"]), 1)
        self.assertEqual(body["total_completed"], 4)

        # Without summary=1 the narrowed jobs keep their results.
        _, body = self.get("?limit=1&operation=codec_config_snapshot")
        self.assertEqual(len(body["completed"][0]["result"]["devices"]), 10)
        self.assertIs(body["full"], True)

    def test_bad_parameters_are_400(self):
        for query in ("?limit=0", "?limit=x", "?limit=1001", "?status=running",
                      "?summary=maybe"):
            with self.subTest(query=query):
                self.assertEqual(self.get(query)[0], 400)


class WebTests(WebTestCase):
    csrf_token = TOKEN

    def devices(self):
        return [room("Northview DL Room", "198.51.100.104", "Northview",
                     sip_uri="18101@example.org"),
                room("WDV Room 1", "198.51.100.105", "Woodside",
                     sip_uri="18102@example.org")]

    def test_dashboard_html(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"DL SENTINEL", resp.data)
        self.assertIn(b"/static/js/pages/dashboard.js", resp.data)

    def test_every_application_page_has_logout_and_csrf_metadata(self):
        for path in ("/", "/board", "/schedule", "/reports",
                     "/room/Northview%20DL%20Room"):
            with self.subTest(path=path):
                response = self.client.get(path)
                text = response.get_data(as_text=True)
                self.assertIn('meta name="csrf-token"', text)
                self.assertIn('action="/logout"', text)
                self.assertIn('>Log out</button>', text)
                self.assertNotIn("API token", text)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_static_js_modules(self):
        modules = ["alerts.js", "api.js", "board.js", "calendar.js", "dashboard.js", "dates.js", "dom.js", "schedule.js"]
        for mod in modules:
            resp = self.client.get(f"/static/js/{mod}")
            self.assertEqual(resp.status_code, 200, f"Failed for /static/js/{mod}")
            self.assertTrue("javascript" in resp.content_type or "text/plain" in resp.content_type)
            self.assertGreater(len(resp.data), 50)
            resp.close()

    def test_api_status(self):
        resp = self.client.get("/api/status")
        self.assertEqual(resp.status_code, 200)
        snap = resp.get_json()
        self.assertEqual(snap["summary"]["total"], 2)
        names = [d["name"] for d in snap["devices"]]
        self.assertIn("Northview DL Room", names)

    def test_api_status_reflects_poll_outcomes(self):
        dev = self.service.config.devices[0]
        self.service.process_result(PollResult(device=dev, reachable=False))
        snap = self.client.get("/api/status").get_json()
        row = next(d for d in snap["devices"] if d["name"] == dev.name)
        self.assertEqual(row["status"], "DOWN")
        self.assertEqual(snap["summary"]["down"], 1)

    def test_api_device_detail_and_404(self):
        dev = self.service.config.devices[0]
        self.service.process_result(PollResult(device=dev, reachable=False))
        resp = self.client.get("/api/device/Northview%20DL%20Room")
        self.assertEqual(resp.status_code, 200)
        detail = resp.get_json()
        self.assertEqual(detail["status"], "DOWN")
        self.assertIn("events", detail)
        self.assertEqual(self.client.get("/api/device/No%20Such%20Room").status_code, 404)

    def test_api_device_detail_carries_asset_fields(self):
        """Model, firmware and codec uptime reach the info panel (#133)."""
        dev = self.service.config.devices[0]
        self.service.process_result(PollResult(
            device=dev, reachable=True, latency_ms=12,
            parsed={"model": "Cisco Codec Pro", "sw_version": "ce11.5.1.8",
                    "uptime_sec": 1051200, "calls": [], "sip_registered": True,
                    "h323_registered": None, "diagnostics_warning": False,
                    "diagnostics_messages": []}))
        detail = self.client.get("/api/device/Northview%20DL%20Room").get_json()
        self.assertEqual(detail["model"], "Cisco Codec Pro")
        self.assertEqual(detail["sw_version"], "ce11.5.1.8")
        self.assertEqual(detail["uptime_sec"], 1051200)
        self.assertEqual(detail["asset_seen_at"], detail["last_poll"])

    def test_asset_fields_survive_an_unreachable_poll(self):
        """A codec that stops answering keeps its last-known asset values
        (#133) — the panel goes stale, not blank — and asset_seen_at stops
        tracking last_poll so the age can be shown."""
        dev = self.service.config.devices[0]
        first_poll = datetime(2026, 8, 20, 9, 0)
        second_poll = first_poll + timedelta(minutes=1)
        # Pin the alert gate: it consults the real wall clock, so leaving it
        # free made this test pass or fail by the hour it was run at — inside
        # school hours the DOWN transition also raises an alert, whose log
        # line drew a fifth now() the side_effect list did not have.
        self.service.config.in_school_hours = lambda *a, **kw: True
        with patch("sentinel.service.datetime") as service_datetime:
            # Each transition also timestamps its log line, and the DOWN
            # transition additionally timestamps its alert line, so supply
            # the poll time and log time(s) for both process_result calls.
            service_datetime.now.side_effect = [
                first_poll, first_poll, second_poll, second_poll, second_poll]
            self.service.process_result(PollResult(
                device=dev, reachable=True, latency_ms=12,
                parsed={"model": "Cisco Codec Pro", "sw_version": "ce11.5.1.8",
                        "uptime_sec": 900, "calls": [], "sip_registered": True,
                        "h323_registered": None, "diagnostics_warning": False,
                        "diagnostics_messages": []}))
            seen_at = self.client.get("/api/device/Northview%20DL%20Room").get_json()["asset_seen_at"]

            self.service.process_result(PollResult(device=dev, reachable=False))
        detail = self.client.get("/api/device/Northview%20DL%20Room").get_json()
        self.assertEqual(detail["status"], "DOWN")
        self.assertEqual(detail["model"], "Cisco Codec Pro")
        self.assertEqual(detail["sw_version"], "ce11.5.1.8")
        self.assertEqual(detail["uptime_sec"], 900)
        self.assertEqual(detail["asset_seen_at"], seen_at)
        self.assertNotEqual(detail["asset_seen_at"], detail["last_poll"])

    def test_asset_fields_absent_until_a_codec_answers(self):
        """Never-polled and never-parsed devices report null, not a missing
        key — the panel renders n/a rather than undefined."""
        detail = self.client.get("/api/device/WDV%20Room%201").get_json()
        for field in ("model", "sw_version", "uptime_sec", "asset_seen_at"):
            self.assertIn(field, detail)
            self.assertIsNone(detail[field])

    def test_board_columns_unchanged_by_asset_fields(self):
        """#133 is drill-down detail only: the board's own column set is
        whatever the template declares, and this must not have grown it."""
        html = self.client.get("/").get_data(as_text=True)
        for label in ("Model", "Firmware", "Codec uptime"):
            self.assertNotIn(f'data-sort="{label.lower()}"', html)

    def test_api_sweep(self):
        dev = self.service.config.devices[0]
        self.service.process_result(PollResult(device=dev, reachable=False))
        sweep = self.client.get("/api/sweep").get_json()
        self.assertFalse(sweep["all_green"])
        self.assertIn("Northview", sweep["problems_by_school"])

    def test_api_log(self):
        log = self.client.get("/api/log").get_json()
        self.assertTrue(any("Service initialized" in line for line in log["lines"]))

    def test_healthz(self):
        # This service's background threads were never started, so /healthz
        # correctly refuses to call it healthy — the ok/503 contract itself
        # is covered in test_health.py. What is pinned here is the payload.
        resp = self.client.get("/healthz")
        health = resp.get_json()
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(health["ok"])
        self.assertEqual(health["devices"], 2)
        self.assertIsNone(health["seconds_since_last_poll_outcome"])
        dev = self.service.config.devices[0]
        self.service.process_result(PollResult(device=dev, reachable=False))
        health = self.client.get("/healthz").get_json()
        self.assertIsNotNone(health["seconds_since_last_poll_outcome"])

    def test_sessions_listing_has_no_token_derived_enablement_flag(self):
        data = self.client.get("/api/sessions").get_json()
        self.assertEqual(data["sessions"], [])
        self.assertNotIn("orchestration_enabled", data)


class OrchestrationWebTests(WebTestCase):
    """Authenticated endpoints with a fake orchestrator behind the service."""

    class FakeOrchestrator:
        def __init__(self):
            self.connects = []
            self.disconnects = []

        def connect_now(self, devices, destination, destination_kind=None):
            if not destination:
                raise ValueError("destination is required")
            self.connects.append((devices, destination))
            return 1

        def disconnect(self, session_id):
            if session_id != 1:
                raise ValueError("unknown session")
            self.disconnects.append(session_id)
            return True

        def sessions_snapshot(self):
            return [{"id": 1, "state": "active", "destination": "x@y", "legs": []}]

        def redial_leg(self, session_id, device_name, direction=None):
            if session_id != 1:
                raise ValueError("unknown session")
            if device_name == "Broken":
                raise RuntimeError("leg table is corrupt")

    csrf_token = TOKEN

    def devices(self):
        return [room("Northview DL Room", "198.51.100.104", "Northview")]

    def setUp(self):
        super().setUp()
        self.fake = self.FakeOrchestrator()
        self.service.orchestrator = self.fake

    def _connect(self, token=None, body=None):
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post("/api/connect", json=body or
                                {"devices": ["Northview DL Room"], "destination": "dl@x"},
                                headers=headers)

    def test_wrong_or_missing_token_is_403(self):
        self.assertEqual(self._connect(token=None).status_code, 403)
        self.assertEqual(self._connect(token="wrong").status_code, 403)
        self.assertEqual(self.fake.connects, [])

    def test_connect_with_token_returns_session_id(self):
        resp = self._connect(token="sekrit")
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["session_id"], 1)
        self.assertEqual(self.fake.connects, [(["Northview DL Room"], "dl@x")])

    def test_connect_validation_error_is_400(self):
        resp = self._connect(token="sekrit", body={"devices": [], "destination": ""})
        self.assertEqual(resp.status_code, 400)

    def test_disconnect_paths(self):
        ok = self.client.post("/api/sessions/1/disconnect",
                              headers={"X-CSRF-Token": "sekrit"})
        self.assertEqual(ok.status_code, 202)
        missing = self.client.post("/api/sessions/99/disconnect",
                                   headers={"X-CSRF-Token": "sekrit"})
        self.assertEqual(missing.status_code, 404)

    def test_a_leg_action_fault_is_a_500_not_the_callers_400(self):
        """#484: an unknown session or room is the caller's 404; anything
        else the orchestrator raises is the server's fault, answered as
        JSON with its cause."""
        def redial(sid, room):
            return self.client.post(f"/api/sessions/{sid}/legs/{room}/redial",
                                    json={}, headers={"X-CSRF-Token": TOKEN})

        self.assertEqual(redial(1, "Northview").status_code, 202)
        self.assertEqual(redial(99, "Northview").status_code, 404)
        fault = redial(1, "Broken")
        self.assertEqual(fault.status_code, 500)
        self.assertEqual(fault.get_json(),
                         {"description": "Server error. Check the server log."})

class AlertsWebTests(WebTestCase):
    """/api/alerts and /api/alerts/ack (in-app alerting spec §5)."""

    csrf_token = TOKEN

    def devices(self):
        return [room("Northview DL Room", "198.51.100.104", "Northview")]

    def _raise_alert(self, title="Device DOWN", severity="critical", **kw):
        self.service.alerter.notify(title, f"{title} happened",
                                    severity=severity, **kw)
        return self.service.db.alerts.active_alerts()[0]["id"]

    def _ack(self, ids, token="sekrit"):
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post("/api/alerts/ack", json={"ids": ids},
                                headers=headers)

    def test_alerts_shape(self):
        self._raise_alert()
        body = self.client.get("/api/alerts").get_json()
        self.assertIn("generated_at", body)
        self.assertEqual(body["counts"],
                         {"critical": 1, "warning": 0, "info": 0})
        self.assertEqual(body["recent_resolved"], [])
        (alert,) = body["active"]
        self.assertEqual(alert["title"], "Device DOWN")
        self.assertEqual(alert["severity"], "critical")
        self.assertIsNone(alert["resolved_at"])

    def test_ack_requires_token(self):
        alert_id = self._raise_alert()
        self.assertEqual(self._ack([alert_id], token=None).status_code, 403)
        self.assertEqual(self._ack([alert_id], token="wrong").status_code, 403)
        self.assertEqual(len(self.service.db.alerts.active_alerts()), 1)

    def test_ack_resolves_and_moves_to_recent(self):
        alert_id = self._raise_alert()
        resp = self._ack([alert_id])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["resolved"], 1)
        body = self.client.get("/api/alerts").get_json()
        self.assertEqual(body["active"], [])
        self.assertEqual(body["recent_resolved"][0]["resolved_how"], "ack")

    def test_ack_is_idempotent(self):
        alert_id = self._raise_alert()
        self._ack([alert_id])
        # Re-click racing an auto-resolve: quiet no-op, not an error.
        resp = self._ack([alert_id, 9999])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["resolved"], 0)

    def test_ack_rejects_malformed_ids(self):
        for bad in ({}, {"ids": []}, {"ids": "1"}, {"ids": [1, "two"]}):
            resp = self.client.post("/api/alerts/ack", json=bad,
                                    headers={"X-CSRF-Token": "sekrit"})
            self.assertEqual(resp.status_code, 400, bad)

    # -- unalerted_failing (#281 Stage 1) --------------------------------

    def _fail_device(self):
        """Poll the configured device as unreachable — a real DOWN row, no
        alert raised.

        The school-hours gate is held closed explicitly: the alerter pages
        a DOWN transition only inside school hours, so without this the
        poll raised an alert whenever the suite happened to run on a
        school day between 07:30 and 15:30 and these tests failed by
        wall clock."""
        with patch.object(self.service.config, "in_school_hours",
                          return_value=False):
            self.service.process_result(PollResult(
                device=self.service.config.devices[0], reachable=False))

    def test_down_device_without_an_open_alert_is_listed(self):
        self._fail_device()
        body = self.client.get("/api/alerts").get_json()
        self.assertEqual(body["counts"],
                         {"critical": 0, "warning": 0, "info": 0})
        self.assertEqual(body["unalerted_failing"], ["Northview DL Room"])

    def test_device_with_an_open_alert_is_not_listed(self):
        self._raise_alert(device_name="Northview DL Room")
        self._fail_device()
        body = self.client.get("/api/alerts").get_json()
        self.assertEqual(body["unalerted_failing"], [])

    def test_acked_alert_puts_the_failing_device_back_on_the_list(self):
        # The point of the field: after the 08:17 ack, the panel must not
        # read as all-clear while the room is still down.
        self._raise_alert(device_name="Northview DL Room")
        self._fail_device()
        alert_id = self.service.db.alerts.active_alerts()[0]["id"]
        self._ack([alert_id])
        body = self.client.get("/api/alerts").get_json()
        self.assertEqual(body["active"], [])
        self.assertEqual(body["unalerted_failing"], ["Northview DL Room"])

    def test_paused_device_never_appears(self):
        # A paused room is switched off, not failing.
        self.service.set_device_monitor("Northview DL Room", False)
        body = self.client.get("/api/alerts").get_json()
        self.assertEqual(body["unalerted_failing"], [])


class ReportsWebTests(WebTestCase):
    """One endpoint shape for every report (spec §6.2): JSON and CSV must
    come from the same query so they cannot disagree, and reads stay open
    like the rest of the dashboard — no token required."""

    csrf_token = TOKEN

    def test_json_report_needs_no_token(self):
        resp = self.client.get("/api/reports/class_delivery"
                               "?from=2026-01-01&to=2026-01-31")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("totals", resp.get_json())

    def test_csv_export_sets_content_disposition(self):
        resp = self.client.get("/api/reports/class_delivery"
                               "?from=2026-01-01&to=2026-01-31&format=csv")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/csv")
        self.assertIn("attachment", resp.headers["Content-Disposition"])
        self.assertIn("class_delivery", resp.headers["Content-Disposition"])

    def test_unknown_report_is_404(self):
        resp = self.client.get("/api/reports/no_such_report"
                               "?from=2026-01-01&to=2026-01-31")
        self.assertEqual(resp.status_code, 404)

    def test_missing_range_is_400(self):
        resp = self.client.get("/api/reports/class_delivery")
        self.assertEqual(resp.status_code, 400)

    def test_range_over_400_days_is_400(self):
        resp = self.client.get("/api/reports/class_delivery"
                               "?from=2025-01-01&to=2026-06-01")
        self.assertEqual(resp.status_code, 400)

    def test_scope_needs_a_colon(self):
        resp = self.client.get("/api/reports/class_delivery"
                               "?from=2026-01-01&to=2026-01-31&scope=bogus")
        self.assertEqual(resp.status_code, 400)

    def test_scope_with_an_unknown_kind_is_400(self):
        resp = self.client.get("/api/reports/class_delivery"
                               "?from=2026-01-01&to=2026-01-31&scope=building:x")
        self.assertEqual(resp.status_code, 400)

    def test_a_valid_scope_filters_the_result(self):
        resp = self.client.get("/api/reports/room_reliability"
                               "?from=2026-01-01&to=2026-01-31&scope=room:Room+A")
        self.assertEqual(resp.status_code, 200)

    def test_bad_format_is_400(self):
        resp = self.client.get("/api/reports/class_delivery"
                               "?from=2026-01-01&to=2026-01-31&format=xml")
        self.assertEqual(resp.status_code, 400)

    def test_reports_page_serves(self):
        resp = self.client.get("/reports")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"DL SENTINEL", resp.data)
        self.assertIn(b"/static/js/pages/reports.js", resp.data)


class MonitorToggleWebTests(WebTestCase):
    """POST /api/device/<name>/monitor (#104). The service-level behaviour
    (persistence, auto-resume sweep) lives in test_monitor_toggle.py — this
    is the HTTP contract."""

    csrf_token = TOKEN

    def devices(self):
        return [room("Northview DL Room", "198.51.100.104", "Northview")]

    def _toggle(self, name="Northview DL Room", monitor=False, token="sekrit",
                body=...):
        headers = {"X-CSRF-Token": token} if token else {}
        if body is ...:
            body = {"monitor": monitor}
        return self.client.post(
            "/api/device/" + name.replace(" ", "%20") + "/monitor",
            json=body, headers=headers)

    def test_pause_and_resume_round_trip(self):
        resp = self._toggle(monitor=False)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(),
                         {"name": "Northview DL Room", "monitor": False,
                          "persisted": True})
        self.assertFalse(self.service.config.devices[0].monitor)
        row = self.client.get("/api/status").get_json()["devices"][0]
        self.assertEqual(row["status"], "PAUSED")
        self.assertFalse(row["monitor"])

        resp = self._toggle(monitor=True)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.service.config.devices[0].monitor)

    def test_requires_token(self):
        self.assertEqual(self._toggle(token=None).status_code, 403)
        self.assertEqual(self._toggle(token="wrong").status_code, 403)
        self.assertTrue(self.service.config.devices[0].monitor)

    def test_unknown_device_is_404(self):
        self.assertEqual(self._toggle(name="No Such Room").status_code, 404)

    def test_non_boolean_monitor_is_400(self):
        for bad in ({"monitor": "false"}, {"monitor": 0}, {}, None):
            resp = self._toggle(body=bad)
            self.assertEqual(resp.status_code, 400, f"body {bad!r}")
        self.assertTrue(self.service.config.devices[0].monitor)


class LastSeenTests(WebTestCase):
    """#212: "last seen" must mean the device answered, everywhere it is
    printed — the API, the Details pane's field, and the Morning Sweep text
    that gets pasted into a ticket."""

    csrf_token = TOKEN

    def devices(self):
        return [room("Northview DL Room", "198.51.100.104", "Northview")]

    def setUp(self):
        super().setUp()
        self.dev = self.service.config.devices[0]

    def _poll(self, reachable):
        self.service.process_result(PollResult(
            device=self.dev, reachable=reachable, latency_ms=12,
            parsed={"calls": [], "sip_registered": True, "h323_registered": None,
                    "diagnostics_warning": False, "diagnostics_messages": []}
            if reachable else None))

    def _backdate_seen(self, minutes):
        """Move the room's recorded timestamps `minutes` into the past.

        Written through upsert_seen, the same store helper a poll writes
        through, rather than by mocking the clock (as
        test_alerter.ReRaiseTests backdates its alert rows). Without it, two
        back-to-back polls can share a timestamp: process_result stamps each
        one from datetime.now(), and on Windows the clock only advances every
        ~16 ms, so both ISO strings come out byte-identical and "the later
        poll is later" cannot be asserted.
        """
        then = (datetime.now() - timedelta(minutes=minutes)).isoformat()
        self.service.db.fleet.upsert_seen(self.dev.name, then, STATUS_OK)

    def test_a_room_that_went_down_keeps_when_it_was_last_up(self):
        self._poll(reachable=True)
        self._backdate_seen(minutes=5)
        detail = self.client.get("/api/device/Northview%20DL%20Room").get_json()
        seen_while_up = detail["last_seen"]
        self.assertIsNotNone(seen_while_up)

        self._poll(reachable=False)
        detail = self.client.get("/api/device/Northview%20DL%20Room").get_json()
        self.assertEqual(detail["status"], "DOWN")
        self.assertEqual(detail["last_seen"], seen_while_up)
        self.assertGreater(detail["last_polled"], detail["last_seen"])

    def test_a_room_that_never_answered_reports_never(self):
        self._poll(reachable=False)
        detail = self.client.get("/api/device/Northview%20DL%20Room").get_json()
        self.assertIsNone(detail["last_seen"])
        self.assertIsNotNone(detail["last_polled"])

    def test_the_morning_sweep_does_not_claim_a_dead_room_was_just_seen(self):
        self._poll(reachable=False)
        sweep = self.client.get("/api/sweep").get_json()
        room = sweep["problems_by_school"]["Northview"][0]
        self.assertEqual(room["status"], "DOWN")
        self.assertIsNone(room["last_seen"])
        self.assertIsNotNone(room["last_polled"])


class RoomPageTests(WebTestCase):
    """The single-room troubleshooting page (#99): one fetch that composes
    status, the room's own legs, and the config block that appears nowhere
    else in the UI."""

    csrf_token = TOKEN

    def devices(self):
        return [room("Northview DL Room", "198.51.100.104", "Northview",
                     sip_uri="18101@example.org", auto_answer=True,
                     protocol="https"),
                room("WDV Room 1", "198.51.100.105", "Woodside")]

    def _leg(self, session_id, device_name, when, **fields):
        """A session created `when` (an ISO string) with one leg on it."""
        seed_session(self.service.db, session_id, "60001@example.org",
                     when, "active", None)
        self.service.db.calls.record_leg(session_id, device_name, "pending")
        if fields:
            self.service.db.calls.update_leg(session_id, device_name, **fields)

    def test_page_renders_for_any_name(self):
        """The HTML is name-agnostic — an unknown room reports itself in the
        page rather than as a bare 404 on a pasted link."""
        resp = self.client.get("/room/No%20Such%20Room")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"/static/js/pages/room.js", resp.data)
        self.assertIn(b"No Such Room", resp.data)

    def test_api_composes_status_config_and_legs(self):
        dev = self.service.config.devices[0]
        self.service.process_result(PollResult(device=dev, reachable=False))
        now = datetime.now()
        self._leg(1, dev.name, (now - timedelta(days=1)).isoformat(),
                  state="failed", attempts=2, last_error="486 Busy")
        self._leg(2, "WDV Room 1", now.isoformat(), state="connected")

        data = self.client.get("/api/room/Northview%20DL%20Room").get_json()
        self.assertEqual(data["device"]["status"], "DOWN")
        self.assertIn("sparkline_24h", data["device"])
        self.assertIn("scorecard_30d", data["device"])
        self.assertEqual(data["window_days"], 30)
        self.assertEqual(data["config"], {
            "sip_uri": "18101@example.org", "auto_answer": True,
            "mute_on_connect": False,
            "monitor": True, "port": 443, "protocol": "https",
            "type": "codec",
        })
        # Only this room's legs, and the leg's outcome travels with it.
        self.assertEqual([leg["session_id"] for leg in data["legs"]], [1])
        self.assertEqual(data["legs"][0]["state"], "failed")
        self.assertEqual(data["legs"][0]["last_error"], "486 Busy")

    def test_legs_are_newest_first_and_window_bounded(self):
        dev = self.service.config.devices[0]
        now = datetime.now()
        self._leg(1, dev.name, (now - timedelta(days=60)).isoformat())
        self._leg(2, dev.name, (now - timedelta(days=5)).isoformat())
        self._leg(3, dev.name, (now - timedelta(days=2)).isoformat())
        legs = self.client.get("/api/room/Northview%20DL%20Room").get_json()["legs"]
        self.assertEqual([leg["session_id"] for leg in legs], [3, 2])

    def test_history_uses_configured_day_at_dst_boundary_and_marks_legacy(self):
        dev = self.service.config.devices[0]
        self._leg(1, dev.name, "2026-11-01T03:59:59+00:00")
        self._leg(2, dev.name, "2026-11-02T04:59:59+00:00")
        self._leg(3, dev.name, "2026-11-01T01:30:00")
        with patch("sentinel.service.local_today", return_value="2026-11-01"):
            data = self.service.room_detail(dev.name, days=1)
        self.assertEqual(data["timezone"], "America/New_York")
        self.assertEqual(datetime.fromisoformat(data["generated_at"]).utcoffset(), timedelta(0))
        self.assertEqual({row["session_id"] for row in data["legs"]}, {2, 3})
        by_id = {row["session_id"]: row for row in data["legs"]}
        self.assertEqual(by_id[2]["session_date"], "2026-11-01")
        self.assertEqual(by_id[2]["session_time_basis"], "offset_recorded")
        self.assertEqual(by_id[3]["session_time_basis"], "legacy_local_unknown")

    def test_config_block_reports_a_room_that_cannot_be_pulled_in(self):
        """The whole point of the block: WDV Room 1 has no sip_uri and does
        not auto-answer, so “Pull room in” cannot work for it — a fact no
        other surface shows."""
        data = self.client.get("/api/room/WDV%20Room%201").get_json()
        self.assertEqual(data["config"]["sip_uri"], "")
        self.assertFalse(data["config"]["auto_answer"])

    def test_unknown_room_api_is_404(self):
        resp = self.client.get("/api/room/No%20Such%20Room")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("No Such Room", resp.get_json()["description"])


if __name__ == "__main__":
    unittest.main()


class BuildChipTests(WebTestCase):
    """The dashboard must say which build is serving it (#270).

    An operator confirming an upgrade has no other in-app evidence: the
    files change on disk, the version string usually does not.
    """

    STAMP = {"version": "2.3.0", "commit": "abc1234", "dirty": False,
             "built_at": "2026-08-24T10:46:19Z"}

    def tearDown(self):
        build_module._cache = None

    def _pin_build(self, source, **fields):
        """Seat a build in the module cache.

        Set rather than patched: sentinel.web and sentinel.service each
        import `build_info` by name, so patching the attribute on one of
        them would leave the other reporting something else — and the point
        of these tests is that the page and /healthz agree.
        """
        info = {"version": "2.2.0", "commit": None, "dirty": False,
                "built_at": None, "source": source, **fields}
        info["label"] = build_module._label(info)
        build_module._cache = info
        return info

    def test_the_dashboard_header_carries_the_build(self):
        self._pin_build(build_module.SOURCE_PACKAGE, **self.STAMP)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="build"', page)
        self.assertIn("v2.3.0 · abc1234 · built 2026-08-24 10:46", page)

    def test_a_checkout_is_marked_so_it_cannot_pass_for_the_install(self):
        self._pin_build(build_module.SOURCE_CHECKOUT,
                        commit="f961895", dirty=True)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('class="checkout"', page)
        self.assertIn("source checkout", page)
        self.assertIn("uncommitted changes", page)

    def test_healthz_reports_the_build_without_affecting_the_status_code(self):
        self._pin_build(build_module.SOURCE_PACKAGE, **self.STAMP)
        response = self.client.get("/healthz")
        payload = response.get_json()
        self.assertEqual(payload["build"]["commit"], "abc1234")
        self.assertEqual(payload["build"]["built_at"], "2026-08-24T10:46:19Z")
        # An unstamped or odd build is not a health problem.
        self.assertNotIn("build", " ".join(payload["problems"]))
