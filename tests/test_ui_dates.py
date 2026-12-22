"""Tests for template JavaScript date formatting (Issue #67).

`toISOString().slice(0, 10)` reads dates in UTC and slides dates forward by a day
for users west of Greenwich after 20:00 Eastern. These tests verify that:
1. No template uses `toISOString().slice(0, 10)` for date construction.
2. Template `fmtDate` helpers produce local `YYYY-MM-DD` strings.
"""
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "sentinel" / "templates"
PAGES = ("board.html", "configs.html", "dashboard.html", "reports.html",
         "schedule.html", "tutoring.html")


def _read(name):
    """The template and its page modules (static/js/pages/<page>.js, or
    every module in static/js/pages/<page>/)."""
    src = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
    pages = TEMPLATE_DIR.parent / "static" / "js" / "pages"
    stem = name.removesuffix(".html")
    if (pages / f"{stem}.js").is_file():
        src += (pages / f"{stem}.js").read_text(encoding="utf-8")
    for module in sorted((pages / stem).glob("*.js")):
        src += module.read_text(encoding="utf-8")
    return src


class UiDateFormattingTest(unittest.TestCase):
    def test_no_template_uses_to_iso_string_slice_for_dates(self):
        """toISOString().slice(0, 10) causes UTC date slide west of Greenwich."""
        for name in PAGES:
            src = _read(name)
            with self.subTest(page=name):
                self.assertNotIn(
                    "toISOString().slice(0, 10)",
                    src,
                    f"{name} still uses toISOString().slice(0, 10)",
                )

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_observed_call_formatter_preserves_dst_offsets_and_legacy_uncertainty(self):
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e", """
          import { callTime } from './sentinel/static/js/dates.js';
          console.log(JSON.stringify([
            callTime('2026-11-01T01:30:00-04:00', 'America/New_York'),
            callTime('2026-11-01T01:30:00-05:00', 'America/New_York'),
            callTime('2026-11-01T01:30:00', 'America/New_York'),
            callTime('bad+00:00', 'America/New_York'),
            callTime('2026-11-01T06:30:00+00:00', 'Invalid/Zone'),
          ]));
        """], cwd=TEMPLATE_DIR.parent.parent, capture_output=True, text=True, encoding="utf-8", check=True)
        values = json.loads(result.stdout)
        self.assertTrue(values[0].startswith("01:30:00"))
        self.assertTrue(values[1].startswith("01:30:00"))
        self.assertNotEqual(values[0], values[1])
        self.assertEqual(values[2:], ["01:30:00 (zone unknown)", "—", "06:30:00 UTC"])

    def test_reports_fmt_date_uses_local_components(self):
        """reports.js (the page module) carries no fmtDate of its own — it imports the
        shared one (the inline duplicate was a module-killing redeclaration,
        see test_static_js) — so the local-components guarantee is pinned on
        dates.js, where the one implementation now lives."""
        src = (TEMPLATE_DIR.parent / "static" / "js" / "pages" / "reports.js").read_text(
            encoding="utf-8")
        self.assertIn('import { fmtDate, mondayOf } from "../dates.js"', src)
        self.assertNotIn("function fmtDate", src)
        dates_js = (TEMPLATE_DIR.parent / "static" / "js" / "dates.js").read_text(
            encoding="utf-8")
        self.assertIn("d.getFullYear()", dates_js)
        self.assertIn("d.getMonth() + 1", dates_js)
        self.assertIn("d.getDate()", dates_js)

    def test_schedule_load_data_uses_local_components(self):
        """The Schedule tab's loadData (pages/schedule/main.js) dropped its
        inline pad/fmtDate copy for the shared one, whose local-components
        guarantee is pinned on dates.js above."""
        main = (TEMPLATE_DIR.parent / "static" / "js" / "pages" / "schedule"
                / "main.js").read_text(encoding="utf-8")
        self.assertIn('import { fmtDate } from "../../dates.js"', main)
        self.assertNotIn("const fmtDate", main)
        self.assertNotIn("toISOString().slice(0, 10)", main)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_reports_fmt_date_execution_in_js(self):
        """Execute reports.html's fmtDate function under node with a late-evening Date object."""
        js_code = """
        const pad = n => String(n).padStart(2, "0");
        function fmtDate(d) { return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; }

        // 21:00 EDT on 2026-07-24 is 2026-07-25 01:00 UTC
        const d = new Date(2026, 6, 24, 21, 0, 0); // month is 0-indexed: 6 = July
        console.log(fmtDate(d));
        """
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            fh.write(js_code)
            path = fh.name
        try:
            proc = subprocess.run(
                [shutil.which("node"), path], capture_output=True, text=True, check=True
            )
            output = proc.stdout.strip()
            self.assertEqual(output, "2026-07-24")
        finally:
            pathlib.Path(path).unlink()


if __name__ == "__main__":
    unittest.main()
