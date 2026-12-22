"""Real Flask requests against synthetic users, with no external services."""

import io
import json
import unittest
from unittest.mock import patch

from sentinel.auth import LoginThrottle, TUTORING_PERMISSIONS
from sentinel.config import ConfigError, _load_web
from fixtures import WebTestCase
from helpers import (TEST_ADMIN_PASSWORD, TEST_ADMIN_USER, TEST_API_TOKEN,
                     TEST_CSRF_TOKEN, TEST_TUTORING_PASSWORD, TEST_TUTORING_USER,
                     authenticated_client)


class AccountRevocationTests(WebTestCase):
    def test_each_account_change_revokes_on_the_next_request(self):
        for change in ("deleted", "disabled", "password", "role", "permissions"):
            with self.subTest(change=change):
                user = self.service.config.web.users[0]
                original = (user.enabled, user.password_hash, user.role, user.permissions)
                client = authenticated_client(self.app)
                if change == "deleted":
                    self.service.config.web.users.remove(user)
                elif change == "disabled":
                    user.enabled = False
                elif change == "password":
                    user.password_hash += "changed"
                elif change == "role":
                    user.role = "tutoring"
                else:
                    user.permissions = ("tutoring.view",)
                self.assertEqual(client.get("/api/status").status_code, 401)
                with client.session_transaction() as state:
                    self.assertNotIn("authenticated", state)
                if change == "deleted":
                    self.service.config.web.users.insert(0, user)
                user.enabled, user.password_hash, user.role, user.permissions = original

    def test_expiry_and_idle_have_distinct_limits(self):
        for field, age in (("issued_at", 43200), ("last_seen", 7200)):
            client = authenticated_client(self.app)
            with client.session_transaction() as state:
                state["issued_at"] = state["last_seen"] = 100000
                state[field] = 100000 - age
            with patch("sentinel.auth.time.time", return_value=100000):
                self.assertEqual(client.get("/api/status").status_code, 401)

    def test_old_cookie_is_revoked_but_admin_can_log_in(self):
        with self.client.session_transaction() as state:
            state.pop("account_version")
        self.assertEqual(self.client.get("/api/status").status_code, 401)
        logged_in = authenticated_client(self.app)
        self.assertEqual(logged_in.get("/api/status").status_code, 200)

    def test_revisiting_login_does_not_resurrect_deleted_account(self):
        self.service.config.web.users.clear()
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_cookie_has_no_password_hash_or_unkeyed_hash_prefix(self):
        with self.client.session_transaction() as state:
            user = self.service.config.web.users[0]
            encoded = json.dumps(dict(state))
            self.assertNotIn(user.password_hash, encoded)
            self.assertEqual(len(state["account_version"]), 64)


class TutoringPermissionTests(WebTestCase):
    def client_with(self, *permissions):
        self.service.config.web.users[1].permissions = permissions
        return authenticated_client(self.app, username=TEST_TUTORING_USER,
                                    password=TEST_TUTORING_PASSWORD)

    def test_no_permissions_means_no_data_and_no_module_links(self):
        client = self.client_with()
        self.assertEqual(client.get("/tutoring").headers["Location"], "/account")
        self.assertEqual(client.get("/api/tutoring/sessions").status_code, 403)
        self.assertEqual(set(client.get("/api/nav").get_json()), {"generated_at"})
        body = client.get("/account").get_data(as_text=True)
        self.assertIn("No module access", body)
        self.assertNotIn('href="/tutoring"', body)

    def test_view_only_cannot_import_delete_or_receive_other_module_data(self):
        client = self.client_with("tutoring.view")
        self.assertEqual(client.get("/api/tutoring/sessions").status_code, 200)
        self.assertEqual(client.get("/api/status").status_code, 403)
        body = client.get("/tutoring").get_data(as_text=True)
        self.assertNotIn('id="import-file"', body)
        self.assertIn("canDelete: false", body)
        headers = {"X-CSRF-Token": TEST_CSRF_TOKEN}
        for url in ("/api/tutoring/import/dry-run", "/api/tutoring/import/commit"):
            self.assertEqual(client.post(url, headers=headers).status_code, 403)
        self.assertEqual(client.delete("/api/tutoring/weeks/2026-10-05",
                                       headers=headers).status_code, 403)

    def test_replacement_import_requires_each_destructive_permission(self):
        for missing in ("tutoring.view", "tutoring.create", "tutoring.edit", "tutoring.delete"):
            client = self.client_with(*(TUTORING_PERMISSIONS - {missing}))
            response = client.post("/api/tutoring/import/commit",
                                   headers={"X-CSRF-Token": TEST_CSRF_TOKEN})
            self.assertEqual(response.status_code, 403, missing)

    def test_revoked_permissions_cannot_survive_in_cookie(self):
        client = self.client_with("tutoring.view", "tutoring.delete")
        self.service.config.web.users[1].permissions = ("tutoring.view",)
        self.assertEqual(client.get("/api/tutoring/sessions").status_code, 401)


class MalformedAndAuditTests(WebTestCase):
    def test_audit_failure_does_not_misreport_a_completed_operation(self):
        with patch.object(self.service.db.fleet, "record_event", side_effect=OSError("disk full")), \
                self.assertLogs("sentinel", level="ERROR") as captured:
            response = self.client.post("/api/alerts/ack", json={"ids": [999]},
                                        headers={"X-CSRF-Token": TEST_CSRF_TOKEN})
        self.assertEqual(response.status_code, 200)
        self.assertIn("fleet.api_alerts_ack", captured.output[0])
        self.assertNotIn(TEST_CSRF_TOKEN, captured.output[0])

    def test_login_throttle_is_a_real_429_and_ignores_forwarded_addresses(self):
        self.app.extensions["login_throttle"] = LoginThrottle(limit=2)
        for i in range(2):
            response = self.app.test_client().post("/login", json={
                "username": "unknown", "password": "bad"},
                headers={"X-Forwarded-For": f"192.0.2.{i}"})
            self.assertEqual(response.status_code, 401)
        response = self.app.test_client().post("/login", json={
            "username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD},
            headers={"X-Forwarded-For": "192.0.2.200"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "300")

    def test_non_ascii_csrf_is_a_clean_refusal(self):
        for token in ("café", "教師"):
            self.assertEqual(self.client.post("/logout", data={"csrf_token": token}).status_code, 403)
            self.assertEqual(self.client.post("/api/alerts/ack", json={"ids": []},
                                             headers={"X-CSRF-Token": token}).status_code, 403)

    def test_broken_password_is_a_clean_refusal(self):
        response = self.app.test_client().post("/login", json={
            "username": TEST_ADMIN_USER, "password": "\ud800"})
        self.assertEqual(response.status_code, 401)

    def test_non_ascii_confirmation_is_a_clean_refusal(self):
        response = self.client.post("/api/tutoring/import/commit", data={
            "file": (io.BytesIO(b"synthetic"), "schedule.csv"),
            "confirm_token": "教師"}, headers={"X-CSRF-Token": TEST_CSRF_TOKEN})
        self.assertEqual(response.status_code, 400)

    def test_audit_records_actor_action_outcome_without_inputs(self):
        self.client.post("/api/alerts/ack", json={"ids": [999]},
                         headers={"X-CSRF-Token": TEST_CSRF_TOKEN})
        self.app.test_client().post("/login", json={
            "username": "untrusted-name-canary", "password": "secret-canary"})
        rows = self.service.db.conn.execute(
            "SELECT detail FROM events WHERE kind = 'access_audit'").fetchall()
        values = [json.loads(r[0]) for r in rows]
        self.assertIn({"actor": TEST_ADMIN_USER, "action": "fleet.api_alerts_ack",
                       "outcome": "200"}, values)
        encoded = json.dumps(values)
        for secret in ("untrusted-name-canary", "secret-canary", TEST_ADMIN_PASSWORD,
                       TEST_API_TOKEN, TEST_CSRF_TOKEN):
            self.assertNotIn(secret, encoded)

    def test_requests_refused_before_authentication_write_no_rows(self):
        def details():
            return [json.loads(r[0]) for r in self.service.db.conn.execute(
                "SELECT detail FROM events WHERE kind = 'access_audit'")]
        before = details()
        anonymous = self.app.test_client()
        for method, url in (("post", "/api/alerts/ack"), ("post", "/api/no-such-route"),
                            ("delete", "/no-such-page"), ("post", "/schedule")):
            for _ in range(3):
                self.assertIn(getattr(anonymous, method)(url).status_code, (302, 401))
        self.assertEqual(anonymous.post("/api/alerts/ack", headers={
            "Authorization": "Bearer not-the-token"}).status_code, 401)
        self.assertEqual(details(), before)
        # An authenticated refusal (no CSRF token) is still recorded.
        self.client.post("/api/alerts/ack", json={"ids": []})
        self.assertEqual(details()[len(before):], [
            {"actor": TEST_ADMIN_USER, "action": "fleet.api_alerts_ack", "outcome": "403"}])


class ThrottleTests(unittest.TestCase):
    def test_limits_memory_and_recovers_after_window(self):
        now = [0]
        throttle = LoginThrottle(limit=2, capacity=2, clock=lambda: now[0])
        self.assertTrue(throttle.admit("a"))
        self.assertTrue(throttle.admit("a"))
        self.assertFalse(throttle.admit("a"))
        self.assertTrue(throttle.admit("b"))
        self.assertFalse(throttle.admit("c"))
        self.assertEqual(len(throttle.entries), 2)
        now[0] = 300
        self.assertTrue(throttle.admit("c"))


class PermissionConfigTests(unittest.TestCase):
    def test_legacy_tutoring_config_gains_no_permissions(self):
        user = {"username": "office", "password_hash": "synthetic", "role": "tutoring"}
        web = _load_web({"users": [user]}, [])
        self.assertTrue(web.users[0].enabled)
        self.assertEqual(web.users[0].permissions, ())
        self.assertEqual((web.session_max_age_sec, web.session_idle_sec), (43200, 7200))

    def test_bad_permission_or_expiry_config_is_refused(self):
        user = {"username": "office", "password_hash": "synthetic", "role": "tutoring"}
        for field, value in (("enabled", "false"), ("permissions", "tutoring.view"),
                             ("permissions", ["fleet.view"]), ("permissions", [None])):
            with self.subTest(field=field, value=value), self.assertRaises(ConfigError):
                _load_web({"users": [{**user, field: value}]}, [])
        for key in ("session_max_age_sec", "session_idle_sec"):
            for value in (False, 0, 59, 2678401, "7200"):
                with self.subTest(key=key, value=value), self.assertRaises(ConfigError):
                    _load_web({key: value}, [])


if __name__ == "__main__":
    unittest.main()
