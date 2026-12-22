"""The sync tool: export, diff, plan and apply (#312 C1).

Two tests here are the specification.

`test_a_plan_on_an_untouched_export_is_a_noop` is the round trip: export a
server, apply the result back, and nothing may change. If that is not true
the diff an operator reviews is full of phantom edits and the whole feature
is decoration.

`ForgottenChangeTests` is the scenario the stale check exists for. Somebody
retires a class on the server after the export was taken; applying the old
files would retire it again and, worse, silently discard whatever else
moved. The tool must refuse, name the class, and write nothing.

Every apply test patches `service_is_running` — the real one probes port
8090 on the machine running the tests, and a developer with a Sentinel up
would otherwise see these fail for the right reason at the wrong time.
"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from sentinel import schedule_export, schedule_files       # noqa: E402
from sentinel.db import DB                                 # noqa: E402
from sentinel.schedule_apply import ApplyError             # noqa: E402

import schedule_sync                                       # noqa: E402
from sentinel import http                                  # noqa: E402
from test_upgrade_install import make_package              # noqa: E402

DEVICES = [
    {"name": "Room A", "school": "Brookside", "ip": "10.0.0.1",
     "sip_uri": "18101@example.org"},
    {"name": "Room B", "school": "Cedarwood", "ip": "10.0.0.2",
     "sip_uri": "18102@example.org"},
]


class FakeResponse(io.BytesIO):
    """Just enough of an HTTP response for `urlopen` in a `with` block."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class SyncTestCase(unittest.TestCase):
    """A temp install with a real database holding two classes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = make_package(Path(self.tmp.name) / "install",
                                   devices=DEVICES,
                                   extra={"timezone": "America/New_York"})
        self.directory = self.target / "schedule"

        db = DB(self.target / "sentinel_history.db")
        db.schedule.create_external_destination("OAKMERE SOC 150A",
                                                "12345678901@zoomcrc.com")
        db.schedule.insert_vmr("Algebra 2", "60001")
        db.schedule.insert_vmr("Spanish II", "60002")
        self.algebra_id = db.schedule.insert_series(
            "Algebra 2", "60001", "09:00", "09:45", "0,1,2,3,4",
            "2026-09-01", "2027-06-01", json.dumps(["Room A", "Room B"]))
        self.spanish_id = db.schedule.insert_series(
            "Spanish II", "60002", "10:00", "10:45", "1,3",
            "2026-09-01", "2027-06-01", json.dumps(["Room A"]))
        db.schedule.add_exception_day("2026-11-26", "Thanksgiving")
        db.schedule.add_cancellation(self.algebra_id, "2026-10-13", "Teacher out")
        db.close()

    def open_db(self):
        db = DB(self.target / "sentinel_history.db")
        self.addCleanup(db.close)
        return db

    def run_tool(self, *argv):
        """Run main() with --target bound, returning (result, stdout)."""
        out = io.StringIO()
        with redirect_stdout(out):
            result = schedule_sync.main(
                list(argv) + ["--target", str(self.target)])
        return result, out.getvalue()

    def export(self):
        result, _ = self.run_tool("--export")
        self.assertEqual(result, 0)

    def files_on_disk(self):
        return schedule_sync.read_directory(self.directory)

    def live_files(self):
        db = self.open_db()
        return schedule_export.export_files(db, persist_keys=False)

    def series_by_key(self, key):
        db = self.open_db()
        for row in db.schedule.list_series(include_inactive=True):
            if row.get("source_key") == key:
                return row
        return None


class ExportTests(SyncTestCase):
    def test_export_writes_the_six_files(self):
        result, output = self.run_tool("--export")

        self.assertEqual(result, 0)
        for filename in (schedule_files.CSV_FILES
                         + (schedule_files.METADATA_FILE,)):
            self.assertTrue((self.directory / filename).is_file(), filename)
            self.assertIn(filename, output)

    def test_a_second_export_is_byte_identical(self):
        self.export()
        first = self.files_on_disk()
        self.export()
        second = self.files_on_disk()

        for filename in schedule_files.CSV_FILES:
            self.assertEqual(first[filename], second[filename], filename)
        # EXPORTED_FROM.json carries the clock, so only its fingerprint has
        # to hold still -- that is the value the drift check compares.
        self.assertEqual(json.loads(first[schedule_files.METADATA_FILE])
                         ["fingerprint"],
                         json.loads(second[schedule_files.METADATA_FILE])
                         ["fingerprint"])

    def test_export_backfills_and_keeps_the_class_keys(self):
        # Without persistence every class would come back keyless and the
        # next plan would retire and recreate the lot.
        self.export()
        self.assertIsNotNone(self.series_by_key("algebra-2"))
        self.assertIsNotNone(self.series_by_key("spanish-ii"))

    def test_a_missing_database_is_refused(self):
        (self.target / "sentinel_history.db").unlink()
        result, _ = self.run_tool("--export")
        self.assertIn("does not exist", result)

    def test_an_explicit_directory_is_used(self):
        elsewhere = Path(self.tmp.name) / "somewhere" / "else"
        result, _ = self.run_tool(str(elsewhere), "--export")

        self.assertEqual(result, 0)
        self.assertTrue((elsewhere / schedule_files.CLASSES_FILE).is_file())


class PlanTests(SyncTestCase):
    def test_a_plan_on_an_untouched_export_is_a_noop(self):
        """The round trip. Export, plan the result back, change nothing."""
        self.export()

        result, output = self.run_tool()

        self.assertEqual(result, 0)
        self.assertIn("Nothing to do", output)
        self.assertIn("[DRY RUN]", output)

    def test_a_plan_reports_an_edit_without_writing_it(self):
        self.export()
        path = self.directory / schedule_files.NO_SCHOOL_FILE
        path.write_text(path.read_text(encoding="utf-8")
                        + "2027-01-15,snow day\n", encoding="utf-8")

        result, output = self.run_tool()

        self.assertEqual(result, 0)
        self.assertIn("2027-01-15", output)
        self.assertIn("[DRY RUN]", output)
        self.assertNotIn("2027-01-15", self.open_db().schedule.get_exception_days())

    def test_a_directory_missing_a_csv_is_refused(self):
        self.export()
        (self.directory / schedule_files.ROOMS_FILE).unlink()

        result, _ = self.run_tool()

        self.assertIn(schedule_files.ROOMS_FILE, result)
        self.assertIn("missing", result)

    def test_a_plan_without_the_metadata_file_warns_and_continues(self):
        self.export()
        (self.directory / schedule_files.METADATA_FILE).unlink()

        result, output = self.run_tool()

        self.assertEqual(result, 0)
        self.assertIn("[WARN]", output)
        self.assertIn("Nothing to do", output)

    def test_a_broken_config_is_named(self):
        self.export()
        (self.target / "sentinel_config.json").write_text("{oops",
                                                          encoding="utf-8")

        result, _ = self.run_tool()

        self.assertIn("sentinel_config.json", result)


class DiffTests(SyncTestCase):
    def test_no_difference_exits_zero(self):
        self.export()

        result, output = self.run_tool("--diff")

        self.assertEqual(result, 0)
        self.assertIn("matches the live schedule", output)

    def test_a_difference_prints_a_unified_diff_and_exits_one(self):
        self.export()
        self.open_db().schedule.deactivate_series(self.spanish_id, "2026-09-05")

        result, output = self.run_tool("--diff")

        self.assertEqual(result, 1)
        self.assertIn("-spanish-ii,Spanish II", output)
        self.assertIn(schedule_files.CLASSES_FILE, output)


class ForgottenChangeTests(SyncTestCase):
    """The scenario the whole stale check exists for."""

    def setUp(self):
        super().setUp()
        self.export()
        # The change nobody wrote down: a class retired on the server after
        # the export was taken. The files still carry it.
        self.open_db().schedule.deactivate_series(self.spanish_id, "2026-09-05")

    def apply(self, *extra):
        with patch.object(schedule_sync, "service_is_running",
                          return_value=False):
            return self.run_tool("--apply", *extra)

    def test_apply_refuses_names_the_class_and_writes_nothing(self):
        result, output = self.apply()

        self.assertIn("Refusing to continue", result)
        self.assertIn("re-export", result.lower())
        self.assertIn("Spanish II", output)
        self.assertIn("[STALE]", output)
        # Nothing was written: the class stays retired and no backup ran.
        self.assertEqual(self.series_by_key("spanish-ii")["active"], 0)
        self.assertFalse((self.target / "backups").exists())

    def test_a_dry_run_refuses_the_same_way(self):
        result, output = self.run_tool()

        self.assertIn("Refusing to continue", result)
        self.assertIn("Spanish II", output)

    def test_force_applies_anyway(self):
        result, output = self.apply("--force")

        self.assertEqual(result, 0)
        self.assertIn("[FORCE]", output)
        # The file said the class was active, so --force put it back.
        self.assertEqual(self.series_by_key("spanish-ii")["active"], 1)


class ApplyTests(SyncTestCase):
    def apply(self, *extra):
        with patch.object(schedule_sync, "service_is_running",
                          return_value=False):
            return self.run_tool("--apply", *extra)

    def add_snow_day(self):
        path = self.directory / schedule_files.NO_SCHOOL_FILE
        path.write_text(path.read_text(encoding="utf-8")
                        + "2027-01-15,snow day\n", encoding="utf-8")

    def test_apply_writes_the_change_and_reports_it(self):
        self.export()
        self.add_snow_day()

        result, output = self.apply()

        self.assertEqual(result, 0)
        self.assertIn("[OK] no_school:", output)
        self.assertIn("START_DLSENTINEL.bat", output)
        self.assertEqual(self.open_db().schedule.get_exception_days()["2027-01-15"],
                         "snow day")

    def test_the_backup_and_report_land_before_the_first_write(self):
        self.export()
        self.add_snow_day()

        with patch.object(schedule_sync, "apply_plan",
                          side_effect=ApplyError("boom")):
            result, _ = self.apply()

        self.assertIn("boom", result)
        backups = list((self.target / "backups").glob("schedule_apply_*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "sentinel_history.db").is_file())
        report = (backups[0] / "apply_report.txt").read_text(encoding="utf-8")
        self.assertIn("NO-SCHOOL DAYS", report)
        # The write never happened, so the plan was not applied.
        self.assertNotIn("2027-01-15", self.open_db().schedule.get_exception_days())

    def test_no_backup_db_still_writes_the_report(self):
        self.export()
        self.add_snow_day()

        result, _ = self.apply("--no-backup-db")

        self.assertEqual(result, 0)
        backups = list((self.target / "backups").glob("schedule_apply_*"))
        self.assertFalse((backups[0] / "sentinel_history.db").exists())
        self.assertTrue((backups[0] / "apply_report.txt").is_file())

    def test_apply_restamps_the_metadata_to_the_applied_schedule(self):
        self.export()
        before = json.loads(
            (self.directory / schedule_files.METADATA_FILE)
            .read_text(encoding="utf-8"))["fingerprint"]
        self.add_snow_day()

        result, output = self.apply()

        self.assertEqual(result, 0)
        self.assertIn("[OK] Restamped", output)
        after = json.loads(
            (self.directory / schedule_files.METADATA_FILE)
            .read_text(encoding="utf-8"))["fingerprint"]
        self.assertNotEqual(after, before)
        # The stamp describes the server, so it is the fingerprint of what
        # the database now holds -- not of what the files asked for.
        self.assertEqual(
            after, schedule_files.schedule_fingerprint(self.live_files()))

    def test_a_second_apply_is_not_refused_as_stale(self):
        """The regression: an apply used to poison the apply after it.

        `EXPORTED_FROM.json` kept the pre-apply fingerprint, so the next run
        compared a stale record against a database the apply itself had
        moved and refused with [STALE] over an empty diff -- nobody having
        touched the server. The only way past was `--force`.
        """
        self.export()
        self.add_snow_day()
        self.assertEqual(self.apply()[0], 0)

        result, output = self.apply()

        self.assertEqual(result, 0)
        self.assertNotIn("[STALE]", output)

    def test_a_real_server_change_is_still_refused_after_an_apply(self):
        """Restamping must not blunt the check it is keeping honest."""
        self.export()
        self.add_snow_day()
        self.assertEqual(self.apply()[0], 0)
        # Somebody adds a class in the web UI after the apply.
        db = self.open_db()
        db.schedule.insert_vmr("Chemistry", "60003")
        db.schedule.insert_series("Chemistry", "60003", "11:00", "11:45", "0,2",
                                  "2026-09-01", "2027-06-01", json.dumps(["Room A"]))

        result, output = self.apply()

        self.assertIn("[STALE]", output)
        self.assertIn("Refusing to continue", result)

    def test_a_failed_apply_leaves_the_metadata_alone(self):
        self.export()
        before = (self.directory / schedule_files.METADATA_FILE).read_text(
            encoding="utf-8")
        self.add_snow_day()

        with patch.object(schedule_sync, "apply_plan",
                          side_effect=ApplyError("boom")):
            result, output = self.apply()

        self.assertIn("boom", result)
        self.assertNotIn("[OK] Restamped", output)
        self.assertEqual(
            (self.directory / schedule_files.METADATA_FILE).read_text(
                encoding="utf-8"), before)

    def test_apply_is_refused_while_the_service_is_listening(self):
        self.export()
        with patch.object(schedule_sync, "service_is_running",
                          return_value=True):
            result, _ = self.run_tool("--apply")

        self.assertIn(str(schedule_sync.SERVICE_PORT), result)
        self.assertIn("STOP_DLSENTINEL", result)

    def test_apply_without_the_metadata_file_is_refused(self):
        self.export()
        (self.directory / schedule_files.METADATA_FILE).unlink()

        result, _ = self.apply()

        self.assertIn(schedule_files.METADATA_FILE, result)
        self.assertFalse((self.target / "backups").exists())

    def test_a_plan_with_errors_writes_nothing(self):
        self.export()
        path = self.directory / schedule_files.CLASSES_FILE
        path.write_text(path.read_text(encoding="utf-8").replace(
            "Room A;Room B", "Room A;Nowhere"), encoding="utf-8")

        result, output = self.apply()

        self.assertIn("Nothing was written", result)
        self.assertIn("Nowhere", output)
        self.assertFalse((self.target / "backups").exists())


class UrlModeTests(SyncTestCase):
    """The laptop path: read a running server over HTTP."""

    def payload(self):
        db = self.open_db()
        files = schedule_export.export_files(db)
        metadata = schedule_export.export_metadata(
            schedule_files.schedule_fingerprint(files), "DLSENTINEL01",
            "2.3.0")
        body = dict(files)
        body[schedule_files.METADATA_FILE] = \
            schedule_export.metadata_text(metadata)
        return {"files": body, "metadata": metadata}

    def fake_urlopen(self, payload=None, requests=None):
        payload = self.payload() if payload is None else payload

        def opener(request, data=None, timeout=None, context=None):
            if requests is not None:
                requests.append(request)
            return FakeResponse(json.dumps(payload).encode("utf-8"))
        return opener

    def test_export_over_http_writes_the_servers_files(self):
        requests = []
        payload = self.payload()
        with patch.object(http, "urlopen",
                          self.fake_urlopen(payload, requests)):
            result, _ = self.run_tool("--url", "http://198.51.100.117:8090/",
                                      "--token", "flag-tok", "--export")

        self.assertEqual(result, 0)
        self.assertEqual(
            (self.directory / schedule_files.CLASSES_FILE).read_text(
                encoding="utf-8"),
            payload["files"][schedule_files.CLASSES_FILE])
        self.assertEqual(
            requests[0].full_url,
            "http://198.51.100.117:8090/api/schedule/export?format=json")
        self.assertEqual(requests[0].get_header("Authorization"),
                         "Bearer flag-tok")

    def test_diff_over_http_uses_env_token_and_compares(self):
        self.export()
        requests = []
        with patch.dict("os.environ", {"DL_SENTINEL_TOKEN": "env-tok"}), \
             patch.object(http, "urlopen",
                          self.fake_urlopen(requests=requests)):
            result, output = self.run_tool("--url", "http://host:8090",
                                           "--diff")

        self.assertEqual(result, 0)
        self.assertIn("matches the live schedule", output)
        self.assertEqual(requests[0].get_header("Authorization"),
                         "Bearer env-tok")

    def test_url_mode_without_token_fails_naming_flag_and_env_var(self):
        env = {"DL_SENTINEL_TOKEN": ""}
        with patch.dict("os.environ", env):
            result, _ = self.run_tool("--url", "http://host:8090", "--export")
        self.assertIn("--token", result)
        self.assertIn("DL_SENTINEL_TOKEN", result)

    def test_a_short_payload_is_reported_not_raised(self):
        with patch.object(http, "urlopen",
                          self.fake_urlopen({"files": {}})):
            result, _ = self.run_tool("--url", "http://host:8090",
                                      "--token", "tok", "--export")

        self.assertIn(schedule_files.CLASSES_FILE, result)
        self.assertIn("Could not read", result)

    def test_a_refused_connection_is_reported_not_raised(self):
        def boom(request, data=None, timeout=None, context=None):
            raise OSError("connection refused")

        with patch.object(http, "urlopen", boom):
            result, _ = self.run_tool("--url", "http://host:8090",
                                      "--token", "tok", "--export")

        self.assertIn("connection refused", result)

    def test_apply_over_http_is_refused(self):
        result, _ = self.run_tool("--url", "http://host:8090", "--apply")

        self.assertIn("--url", result)
        self.assertIn("own database", result)


if __name__ == "__main__":
    unittest.main()
