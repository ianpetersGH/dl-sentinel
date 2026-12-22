"""The tab bar every page shares (templates/base.html, sentinel/web/nav.py).

The same tabs, in the one order, in the same place on every page, the
current one marked. A role sees only the tabs it may open, and `/api/nav`
gives badge counts only for those, by the same Role the request gate uses.
"""
import re
from unittest import mock

from sentinel.constants import SESSION_ACTIVE, SESSION_PARTIAL, SEV_CRITICAL
from sentinel.web.nav import TABS

from fixtures import WebTestCase
from helpers import (TEST_API_TOKEN, TEST_TUTORING_PASSWORD,
                     TEST_TUTORING_USER, authenticated_client)

PAGES = {"/": "dashboard", "/board": "board", "/schedule": "schedule",
         "/reports": "reports", "/configs": "configs",
         "/tutoring": "tutoring",
         "/room/Room%20A": "dashboard"}
TAB_LINK = re.compile(r'<a class="tab" href="([^"]+)" data-tab="(\w+)"( aria-current="page")?>')


def tabs_on(body):
    """[(href, key, current)] for each tab link, in page order."""
    return [(href, key, bool(cur)) for href, key, cur in TAB_LINK.findall(body)]


class TabBarTest(WebTestCase):
    def test_every_tab_names_a_registered_endpoint(self):
        unknown = [t.endpoint for t in TABS
                   if t.endpoint not in self.app.view_functions]
        self.assertFalse(unknown, f"tabs name no endpoint: {unknown}")

    def test_every_page_has_every_tab_in_one_order_with_its_own_lit(self):
        expected = [(f"/{'' if t.key == 'dashboard' else t.key}", t.key)
                    for t in TABS]
        for url, current in PAGES.items():
            with self.subTest(url=url):
                body = self.client.get(url).get_data(as_text=True)
                tabs = tabs_on(body)
                self.assertEqual([(h, k) for h, k, _ in tabs], expected)
                self.assertEqual([k for _, k, cur in tabs if cur], [current])
                self.assertNotIn("← Dashboard", body)

    def test_every_page_shares_one_clock_and_the_account(self):
        for url in PAGES:
            with self.subTest(url=url):
                body = self.client.get(url).get_data(as_text=True)
                self.assertEqual(body.count('id="nav-clock"'), 1)
                self.assertNotIn('id="clock"', body)
                self.assertIn('import { start } from "/static/js/nav.js";', body)
                self.assertIn('action="/logout"', body)

    def test_the_tutoring_role_sees_its_one_tab(self):
        tutor = authenticated_client(self.app, username=TEST_TUTORING_USER,
                                     password=TEST_TUTORING_PASSWORD)
        body = tutor.get("/tutoring").get_data(as_text=True)
        self.assertEqual(tabs_on(body), [("/tutoring", "tutoring", True)])
        self.assertIn(f">{TEST_TUTORING_USER}</span>", body)

    def test_the_login_page_has_no_tab_bar(self):
        body = self.app.test_client().get("/login").get_data(as_text=True)
        self.assertEqual(tabs_on(body), [])
        self.assertNotIn("/static/js/nav.js", body)


class NavApiTest(WebTestCase):
    def test_admin_gets_every_tabs_counts(self):
        self.service.db.alerts.insert_alert(
            "2026-11-10T08:00:00", SEV_CRITICAL, "Device DOWN", "Room A is down",
            device_name="Room A")
        rows = [{"state": "live"}, {"state": "completed"}, {"state": "live"}]
        with mock.patch.object(self.service.orchestrator, "live_class_states",
                               return_value=[SESSION_ACTIVE, SESSION_PARTIAL]), \
             mock.patch.object(self.service.tutoring_store, "sessions_between",
                               return_value=rows):
            body = self.client.get("/api/nav").get_json()
        self.assertEqual(body["alerts"], {"critical": 1, "warning": 0, "info": 0})
        self.assertEqual(body["classes"], {"live": 2, "partial": 1})
        self.assertEqual(body["tutoring"], {"live": 2})

    def test_a_quiet_fleet_counts_zero(self):
        body = self.client.get("/api/nav").get_json()
        self.assertEqual(body["alerts"], {"critical": 0, "warning": 0, "info": 0})
        self.assertEqual(body["classes"], {"live": 0, "partial": 0})
        self.assertEqual(body["tutoring"], {"live": 0})

    def test_the_tutoring_role_gets_only_its_own_tabs_counts(self):
        tutor = authenticated_client(self.app, username=TEST_TUTORING_USER,
                                     password=TEST_TUTORING_PASSWORD)
        response = tutor.get("/api/nav")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.get_json()), {"generated_at", "tutoring"})

    def test_the_bearer_token_reads_every_part(self):
        body = self.app.test_client().get(
            "/api/nav", headers={"Authorization": f"Bearer {TEST_API_TOKEN}"}
        ).get_json()
        self.assertEqual(set(body),
                         {"generated_at", "alerts", "classes", "tutoring"})

    def test_signed_out_is_refused(self):
        response = self.app.test_client().get("/api/nav")
        self.assertEqual(response.status_code, 401)
