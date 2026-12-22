"""Web roles (#446, interim): the admin account keeps everything, the office's
tutoring-only account reaches the Tutoring tab and nothing else, enforced on
the server and mirrored in the navigation."""

import io
import unittest
from pathlib import Path

from sentinel.auth import (ALWAYS_PERMITTED, ROLE_ADMIN, ROLE_TUTORING,
                           ROLES, session_role)

from fixtures import WebTestCase
from helpers import (TEST_ADMIN_PASSWORD, TEST_ADMIN_USER, TEST_API_TOKEN,
                     TEST_CSRF_TOKEN, TEST_TUTORING_PASSWORD,
                     TEST_TUTORING_USER, authenticated_client,
                     make_test_web_config)

FIXTURE = (Path(__file__).resolve().parent / "fixtures"
           / "tutoring_schedule_sample.csv")
CSRF = {"X-CSRF-Token": TEST_CSRF_TOKEN}
REFUSED = {"description": "This account is not permitted to use this route."}
TUTORING_HOME = "/tutoring"
NON_TUTORING_PAGES = ("/", "/board", "/schedule", "/reports", "/room/Room%20A")
NAV_LINKS = ('href="/"', 'href="/board"', 'href="/schedule"',
             'href="/reports"')


def _example_url(rule):
    samples = {}
    for name in rule.arguments:
        converter = rule._converters[name].__class__.__name__.lower()
        samples[name] = 1 if "integer" in converter else "2026-01-01"
    return rule.build(samples, append_unknown=False)[1]


def _is_api(url):
    return url == "/api" or url.startswith("/api/")


def _upload(token=None):
    form = {"file": (io.BytesIO(FIXTURE.read_bytes()), "schedule.csv")}
    if token is not None:
        form["confirm_token"] = token
    return form


class RoleTestCase(WebTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.client
        self.tutor = authenticated_client(
            self.app, username=TEST_TUTORING_USER,
            password=TEST_TUTORING_PASSWORD)
        self.anon = self.app.test_client()


class PermissionDefinitionTests(unittest.TestCase):
    def test_the_accounts_carry_known_roles(self):
        self.assertEqual(
            [(u.username, u.role) for u in make_test_web_config().users],
            [(TEST_ADMIN_USER, ROLE_ADMIN),
             (TEST_TUTORING_USER, ROLE_TUTORING)])

    def test_admin_permits_everything(self):
        admin = ROLES[ROLE_ADMIN]
        for endpoint in ("fleet.dashboard", "schedule.api_post_series",
                         "tutoring.tutoring_ui", None):
            self.assertTrue(admin.permits(endpoint))

    def test_tutoring_without_explicit_permissions_permits_only_the_basics(self):
        tutoring = ROLES[ROLE_TUTORING]
        for endpoint in ALWAYS_PERMITTED:
            self.assertTrue(tutoring.permits(endpoint), endpoint)
        for endpoint in ("tutoring.tutoring_ui", "tutoring.api_delete_week",
                         "fleet.dashboard", "fleet.api_status",
                         "board.board_ui", "tutoring",
                         "tutoringx.api", "other.tutoring_ui", "", None):
            self.assertFalse(tutoring.permits(endpoint), endpoint)

    def test_session_role(self):
        self.assertIsNone(session_role({}))
        self.assertIsNone(session_role({"authenticated": "yes"}))
        self.assertIsNone(session_role({"authenticated": True}))
        self.assertEqual(session_role({"authenticated": True,
                                    "role": ROLE_TUTORING}),
                      ROLES[ROLE_TUTORING])
        self.assertIsNone(session_role({"authenticated": True,
                                        "role": "superuser"}))
        self.assertIsNone(session_role({"authenticated": True, "role": None}))


class AdminAccessTests(RoleTestCase):
    def test_admin_reaches_every_page_and_api(self):
        for url in (*NON_TUTORING_PAGES, TUTORING_HOME, "/api/status",
                    "/api/board", "/api/schedule/series",
                    "/api/tutoring/sessions", "/api/tutoring/weeks"):
            with self.subTest(url=url):
                self.assertEqual(self.admin.get(url).status_code, 200)

    def test_admin_login_records_its_role_and_keeps_next(self):
        client = self.app.test_client()
        response = client.post(
            "/login?next=/schedule",
            data={"username": TEST_ADMIN_USER,
                  "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.headers["Location"], "/schedule")
        with client.session_transaction() as state:
            self.assertEqual(state["role"], ROLE_ADMIN)
            self.assertEqual(state["username"], TEST_ADMIN_USER)

    def test_admin_wrong_credentials_are_refused(self):
        response = self.app.test_client().post(
            "/login", data={"username": TEST_ADMIN_USER,
                            "password": TEST_TUTORING_PASSWORD})
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"Invalid username or password.", response.data)

    def test_admin_sees_every_nav_link(self):
        body = self.admin.get(TUTORING_HOME).get_data(as_text=True)
        for link in NAV_LINKS:
            self.assertIn(link, body)
        dashboard = self.admin.get("/").get_data(as_text=True)
        for link in ('href="/board"', 'href="/schedule"', 'href="/reports"',
                     'href="/tutoring"'):
            self.assertIn(link, dashboard)

    def test_a_session_from_before_roles_must_sign_in_again(self):
        with self.admin.session_transaction() as state:
            del state["role"]
            del state["username"]
        self.assertEqual(self.admin.get("/api/status").status_code, 401)
        response = self.admin.post("/api/alerts/ack", json={"ids": [1]},
                                   headers=CSRF)
        self.assertEqual(response.status_code, 401)
        response = self.admin.post("/login", data={"username": TEST_ADMIN_USER,
                                                   "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.admin.get("/api/status").status_code, 200)

    def test_an_unknown_role_is_signed_out(self):
        with self.admin.session_transaction() as state:
            state["role"] = "superuser"
        response = self.admin.get("/api/status")
        self.assertEqual(response.status_code, 401)
        with self.admin.session_transaction() as state:
            self.assertNotIn("authenticated", state)
        page = self.admin.get("/")
        self.assertEqual(page.status_code, 302)
        self.assertIn("/login?next=", page.headers["Location"])


class TutoringLoginTests(RoleTestCase):
    def login(self, client, next_url=None, json=False):
        payload = {"username": TEST_TUTORING_USER,
                   "password": TEST_TUTORING_PASSWORD}
        if next_url is not None:
            payload["next"] = next_url
        if json:
            return client.post("/login", json=payload)
        return client.post("/login", data=payload)

    def test_form_login_lands_on_tutoring(self):
        client = self.app.test_client()
        response = self.login(client)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], TUTORING_HOME)
        with client.session_transaction() as state:
            self.assertIs(state["authenticated"], True)
            self.assertEqual(state["role"], ROLE_TUTORING)
            self.assertEqual(state["username"], TEST_TUTORING_USER)
            self.assertNotIn("password", state)

    def test_json_login_lands_on_tutoring(self):
        client = self.app.test_client()
        response = self.login(client, next_url="/schedule", json=True)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual((body["ok"], body["role"], body["next"]),
                         (True, ROLE_TUTORING, TUTORING_HOME))
        self.assertEqual(client.get("/api/tutoring/weeks",
                                    headers={"X-CSRF-Token": body["csrf_token"]}
                                    ).status_code, 200)
        self.assertEqual(client.get("/api/status").status_code, 403)

    def test_a_crafted_next_cannot_leave_tutoring(self):
        for target in ("/schedule", "/", "/board", "/reports?from=2026-01-01",
                       "/api/status", "/not-a-route",
                       "https://evil.example/tutoring"):
            with self.subTest(target=target):
                response = self.login(self.app.test_client(), next_url=target)
                self.assertEqual(response.headers["Location"], TUTORING_HOME)
        via_query = self.app.test_client().post(
            "/login?next=/schedule",
            data={"username": TEST_TUTORING_USER,
                  "password": TEST_TUTORING_PASSWORD})
        self.assertEqual(via_query.headers["Location"], TUTORING_HOME)

    def test_a_permitted_next_is_kept(self):
        response = self.login(self.app.test_client(),
                              next_url="/tutoring?week=2026-10-05")
        self.assertEqual(response.headers["Location"],
                         "/tutoring?week=2026-10-05")

    def test_revisiting_login_while_signed_in_stays_in_tutoring(self):
        response = self.tutor.get("/login?next=/schedule")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], TUTORING_HOME)

    def test_wrong_password_is_the_generic_failure(self):
        response = self.app.test_client().post(
            "/login", data={"username": TEST_TUTORING_USER,
                            "password": TEST_ADMIN_PASSWORD})
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"Invalid username or password.", response.data)

    def test_the_tutoring_password_is_not_a_bearer_token(self):
        response = self.anon.get(
            "/api/tutoring/sessions",
            headers={"Authorization": f"Bearer {TEST_TUTORING_PASSWORD}"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"description": "Login required."})
        # The one API token is unchanged.
        self.assertEqual(self.anon.get(
            "/api/status",
            headers={"Authorization": f"Bearer {TEST_API_TOKEN}"}
        ).status_code, 200)

    def test_logout(self):
        response = self.tutor.post("/logout",
                                   data={"csrf_token": TEST_CSRF_TOKEN})
        self.assertEqual(response.headers["Location"], "/login")
        self.assertEqual(self.tutor.get("/api/tutoring/weeks").status_code,
                         401)


class TutoringAccessTests(RoleTestCase):
    def test_the_tutoring_page_and_reads(self):
        page = self.tutor.get(TUTORING_HOME)
        self.assertEqual(page.status_code, 200)
        self.assertIn("/static/js/pages/tutoring.js", page.get_data(as_text=True))
        for url in ("/api/tutoring/sessions",
                    "/api/tutoring/sessions?date=2026-10-05",
                    "/api/tutoring/weeks"):
            with self.subTest(url=url):
                self.assertEqual(self.tutor.get(url).status_code, 200)

    def test_import_and_remove_a_week(self):
        dry = self.tutor.post("/api/tutoring/import/dry-run", data=_upload(),
                              headers=CSRF, content_type="multipart/form-data")
        self.assertEqual(dry.status_code, 200)
        token = dry.get_json()["confirm_token"]
        commit = self.tutor.post("/api/tutoring/import/commit",
                                 data=_upload(token), headers=CSRF,
                                 content_type="multipart/form-data")
        self.assertEqual(commit.status_code, 201)
        sessions = self.tutor.get(
            "/api/tutoring/sessions?week=2026-10-05").get_json()["sessions"]
        self.assertEqual(len(sessions), 15)
        detail = self.tutor.get(f"/api/tutoring/sessions/{sessions[0]['id']}")
        self.assertEqual(detail.status_code, 200)

        removed = self.tutor.delete("/api/tutoring/weeks/2026-10-05",
                                    headers=CSRF)
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.get_json()["removed"], 15)

    def test_csrf_still_applies(self):
        self.assertEqual(self.tutor.post(
            "/api/tutoring/import/dry-run", data=_upload(),
            content_type="multipart/form-data").status_code, 403)
        self.assertEqual(self.tutor.delete(
            "/api/tutoring/weeks/2026-10-05").status_code, 403)

    def test_no_nav_link_leaves_tutoring(self):
        body = self.tutor.get(TUTORING_HOME).get_data(as_text=True)
        for link in NAV_LINKS:
            self.assertNotIn(link, body)
        self.assertIn('action="/logout"', body)


class TutoringRefusalTests(RoleTestCase):
    def test_other_pages_redirect_to_tutoring_without_rendering(self):
        for url in (*NON_TUTORING_PAGES, "/not-a-route"):
            with self.subTest(url=url):
                response = self.tutor.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], TUTORING_HOME)
                self.assertNotIn(b"DL SENTINEL", response.data)

    def test_other_apis_are_refused_without_data(self):
        attempts = (
            ("GET", "/api/status", None),
            ("GET", "/api/device/Room%20A", None),
            ("GET", "/api/schedule/series", None),
            ("GET", "/api/board", None),
            ("GET", "/api/not-a-route", None),
            ("POST", "/api/schedule/series", {"name": "Tutoring class"}),
            ("POST", "/api/board/occurrences/1/end", {}),
            ("POST", "/api/board/occurrences/1/extend", {"minutes": 10}),
            ("POST", "/api/alerts/ack", {"ids": [1]}),
        )
        for method, url, body in attempts:
            with self.subTest(method=method, url=url):
                response = self.tutor.open(url, method=method, json=body,
                                           headers=CSRF)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.get_json(), REFUSED)
        # The refused write did not happen.
        self.assertNotIn("Tutoring class",
                         self.admin.get("/api/schedule/series").get_data(
                             as_text=True))

    def test_every_route_follows_the_role(self):
        """The sweep: every registered route, every method, as tutoring."""
        checked = 0
        for rule in self.app.url_map.iter_rules():
            # Deploy routes take no session at all (tests/test_web.py).
            if (rule.endpoint in ALWAYS_PERMITTED
                    or rule.endpoint.startswith(("upgrade.",
                                                 "config_change."))):
                continue
            url = _example_url(rule)
            tutoring = rule.endpoint.startswith("tutoring.")
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                response = self.tutor.open(url, method=method, json={},
                                           headers=CSRF)
                label = f"{method} {rule} ({rule.endpoint})"
                if tutoring:
                    self.assertNotIn(response.status_code, (302, 401, 403),
                                     f"{label} was refused to tutoring")
                elif _is_api(url):
                    self.assertEqual(response.status_code, 403,
                                     f"{label} escaped the tutoring role")
                    self.assertEqual(response.get_json(), REFUSED, label)
                else:
                    self.assertEqual(response.status_code, 302,
                                     f"{label} escaped the tutoring role")
                    self.assertEqual(response.headers["Location"],
                                     TUTORING_HOME, label)
                checked += 1
        self.assertGreater(checked, 60)
        # Still signed in: refusals do not end the session.
        self.assertEqual(self.tutor.get(TUTORING_HOME).status_code, 200)


if __name__ == "__main__":
    unittest.main()
