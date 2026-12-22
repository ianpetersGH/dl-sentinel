"""The "data as of" indicator and the lost-contact banner.

A wall display whose backend died at 08:30 must not still read as a plausible
board at 14:00. These tests pin the parts of that promise that can be checked
without a browser: every page carries the component, every page's copy of the
shared helper is identical, and no page swallows a failed fetch in silence.
"""
import pathlib
import re
import shutil
import subprocess
import unittest

from fixtures import WebTestCase

TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "sentinel" / "templates"
JS_DIR = TEMPLATE_DIR.parent / "static" / "js"
PAGES = ("board.html", "dashboard.html", "reports.html", "schedule.html",
         "tutoring.html")
# Pages that poll. A report is a snapshot the reader asked for and does not
# rot while they read it, so it must not escalate to stale/dead on age alone.
LIVE_PAGES = ("board.html", "dashboard.html", "schedule.html",
              "tutoring.html")

SHARED_START = "// -- freshness ---"
SHARED_END = "setInterval(paintFreshness, 1000);"


def _read(name):
    """What the page is made of: the template, the base template and
    stylesheet it extends (the header, banner and their styles live there),
    and its page modules: static/js/pages/<page>.js, or every module in
    static/js/pages/<page>/."""
    src = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
    if src.startswith('{% extends "base.html" %}'):
        src += (TEMPLATE_DIR / "base.html").read_text(encoding="utf-8")
        src += (TEMPLATE_DIR.parent / "static" / "css" / "sentinel.css").read_text(
            encoding="utf-8")
    for page in sorted(set(re.findall(r'"/static/js/pages/(\w+)/', src))):
        for module in sorted((JS_DIR / "pages" / page).glob("*.js")):
            src += module.read_text(encoding="utf-8")
    for page in sorted(set(re.findall(r'"/static/js/pages/(\w+)\.js"', src))):
        src += (JS_DIR / "pages" / f"{page}.js").read_text(encoding="utf-8")
    return src


def _shared_block(name):
    """The copy of the shared freshness helper this template carries."""
    src = _read(name)
    start = src.index(SHARED_START)
    end = src.index(SHARED_END, start) + len(SHARED_END)
    return src[start:end]


class FreshnessMarkupTest(unittest.TestCase):
    def test_every_page_has_the_component(self):
        for name in PAGES:
            src = _read(name)
            with self.subTest(page=name):
                self.assertIn('id="freshness"', src)
                self.assertIn('id="fresh-label"', src)
                self.assertIn('id="asof"', src)
                self.assertIn('id="conn-error"', src)

    def test_the_banner_is_announced_and_hidden_until_needed(self):
        for name in PAGES:
            src = _read(name)
            with self.subTest(page=name):
                self.assertRegex(src, r'<div id="conn-error" role="alert">')
                self.assertIn("#conn-error { color: var(--down); display: none;", src)

    def test_every_page_styles_both_degraded_states(self):
        for name in PAGES:
            src = _read(name)
            with self.subTest(page=name):
                self.assertIn(".freshness.stale", src)
                self.assertIn(".freshness.dead", src)



class SharedHelperTest(unittest.TestCase):
    def test_shared_module_exists_and_contains_freshness_tracker(self):
        api_js = (JS_DIR / "api.js").read_text(encoding="utf-8")
        self.assertIn("class FreshnessTracker", api_js)
        self.assertIn("STALE_SEC = 90", api_js)
        self.assertIn("DEAD_SEC = 300", api_js)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_api_js_module_parses(self):
        path = JS_DIR / "api.js"
        proc = subprocess.run([shutil.which("node"), "--check", str(path)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class FailedFetchTest(unittest.TestCase):
    def test_no_page_swallows_a_failed_fetch(self):
        """`catch (e) { return; }` around the main poll is the exact bug: it
        leaves the previous render up forever with a clock still ticking."""
        for name in PAGES:
            src = _read(name)
            with self.subTest(page=name):
                self.assertIn("markDead(", src)
                self.assertIn("markFresh(", src)

    def test_the_polling_pages_check_the_response_status(self):
        """A 500 that parses as JSON must not be rendered as good data."""
        for name in LIVE_PAGES:
            with self.subTest(page=name):
                self.assertRegex(_read(name), r'if \(!r\.ok\) throw new Error\("HTTP "')


class GeneratedAtTest(WebTestCase):
    """The payloads the indicator reads. Without these it can only ever show
    the browser's own clock, which is what made the old behaviour a lie."""

    def _assert_iso(self, value, where):
        from datetime import datetime
        self.assertIsInstance(value, str, where)
        datetime.fromisoformat(value)  # raises if it is not a real timestamp

    def test_status_and_board_carry_it(self):
        for path in ("/api/status", "/api/board"):
            with self.subTest(path=path):
                body = self.client.get(path).get_json()
                self._assert_iso(body.get("generated_at"), path)

    def test_occurrences_carries_it(self):
        body = self.client.get(
            "/api/schedule/occurrences?from=2026-01-01&to=2026-01-01").get_json()
        self._assert_iso(body.get("generated_at"), "occurrences")

    def test_reports_json_carries_it(self):
        body = self.client.get(
            "/api/reports/endpoint_uptime?from=2026-01-01&to=2026-01-02").get_json()
        self._assert_iso(body.get("generated_at"), "uptime report")

    def test_the_csv_export_does_not_grow_a_column(self):
        """The CSV is the report's own columns; `generated_at` is page chrome."""
        resp = self.client.get(
            "/api/reports/endpoint_uptime?from=2026-01-01&to=2026-01-02&format=csv")
        self.assertEqual(resp.status_code, 200)
        header = resp.get_data(as_text=True).splitlines()[0]
        self.assertNotIn("generated_at", header)


if __name__ == "__main__":
    unittest.main()
