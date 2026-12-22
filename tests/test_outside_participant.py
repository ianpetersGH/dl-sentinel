"""A meeting bridge is not itself a second school site (#569)."""

import io
import tempfile
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from fixtures import make_config, make_service
from helpers import TEST_API_TOKEN
from sentinel import closures, csv_import, reports, schedule_apply, schedule_export
from sentinel import schedule_files as sf
from sentinel.closings import decide, parse
from sentinel.db import DB
from sentinel.materialize import Materializer
from sentinel.mcp_adapter import APIError, MCPServer, SentinelAPI
from sentinel.web import create_app


class OutsideParticipantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "scratch.db"
        self.db = DB(self.path)
        self.addCleanup(lambda: self.db.close())
        self.config = make_config()
        self.dest = self.db.schedule.create_external_destination("Our Zoom", "81234567890@zoomcrc.com")
        self.day = "2026-12-07"

    def series(self, expected=None, **overrides):
        options = dict(destination_kind="external", external_destination_id=self.dest,
                       external_mode="direct", outside_participant_expected=expected)
        options.update(overrides)
        return self.db.schedule.insert_series("Class", "", "09:00", "09:45", "0,1,2,3,4",
                                              self.day, "2026-12-11", '["Room A", "Room B"]', **options)

    def materialize(self):
        with patch("sentinel.materialize.local_today_in", return_value=self.day):
            Materializer(self.db, devices=self.config.devices).run()

    def test_two_owned_rooms_cancel_without_a_phantom_zoom_site(self):
        self.series(False)
        before = closures.preview_day(self.db, self.config.devices, self.day, "School A", "Snow")
        self.assertEqual(len(before["cancelled"]), 1)
        self.assertEqual(before["trimmed"], [])
        self.db.schedule.add_district_closure(self.day, "School A", "Snow")
        self.materialize()
        occ = self.db.schedule.get_occurrences(self.day, self.day)[0]
        self.assertEqual(occ["status"], "cancelled")
        self.assertFalse(occ["outside_participant_expected"])
        self.assertEqual(reports.cancelled_by_closure(self.db, self.day, self.day, self.config), 1)

    def test_real_far_end_counts_and_delay_boundary_is_exact(self):
        sid = self.series(True)
        row = self.db.schedule.get_series(sid)
        schools = closures.school_map(self.config.devices)
        for until, affected in (("09:00", False), ("09:01", True), ("10:00", True)):
            with self.subTest(until=until):
                result = closures.closure_plan(row, {"School A": {"until": until}}, schools)
                self.assertEqual(result is not None, affected)
                if result:
                    self.assertFalse(result["cancel"])
                    self.assertEqual(result["open_rooms"], ["Room B"])
        result = closures.closure_plan(row, {"School A": "Snow", "School B": "Snow"}, schools)
        self.assertTrue(result["cancel"])

    def test_shadow_impact_and_materialized_preview_use_same_rule(self):
        self.series(False)
        self.materialize()
        rows = decide.schedule_rows(self.db, self.day)
        shadow = decide.impact(rows, "School A", parse.WOULD_DELAY, "10:00",
                               closures.school_map(self.config.devices))
        self.assertEqual(len(shadow["cancelled"]), 1)
        self.assertEqual(shadow["trimmed"], [])
        preview = closures.preview_day(self.db, self.config.devices, self.day, "School A", "Delay", "10:00")
        self.assertEqual(len(preview["cancelled"]), 1)

    def test_occurrence_retains_meaning_after_series_edit(self):
        sid = self.series(False)
        self.materialize()
        occ = self.db.schedule.get_occurrences(self.day, self.day)[0]
        self.db.schedule.update_occurrence_status(occ["occurrence_id"], "completed", ended_at="2026-12-07T10:00:00")
        self.db.schedule.update_series(sid, "Class", "", "09:00", "09:45", "0,1,2,3,4",
                                       self.day, "2026-12-11", '["Room A", "Room B"]', self.day,
                                       outside_participant_expected=True)
        self.assertTrue(self.db.schedule.get_series(sid)["outside_participant_expected"])
        self.assertFalse(self.db.calls.occurrence_detail(occ["occurrence_id"])["outside_participant_expected"])

    def test_old_database_backfill_and_repeat_startup_are_deliberate(self):
        self.db.close()
        self.path = Path(self.tmp.name) / "legacy.db"
        with closing(sqlite3.connect(self.path)) as old, old:
            old.executescript((Path(__file__).parent / "fixtures/schema_2_15.sql").read_text())
            for sid, kind, sites in ((1, "external", None), (2, "vmr", None),
                                     (3, "vmr", '[{"site":"Partner"}]')):
                old.execute("INSERT INTO series (id, name, vmr_alias, start_time, end_time, "
                            "days_of_week, start_date, end_date, participants, destination_kind, external_sites) "
                            "VALUES (?, 'Legacy', '60001', '09:00', '10:00', '0', ?, ?, '[]', ?, ?)",
                            (sid, self.day, self.day, kind, sites))
                old.execute("INSERT INTO occurrences (series_id, date) VALUES (?, ?)", (sid, self.day))
        external, vmr, dialin = 1, 2, 3
        self.db = DB(self.path)
        self.assertEqual([self.db.schedule.get_series(i)["outside_participant_expected"]
                          for i in (external, vmr, dialin)], [1, 0, 1])
        self.assertEqual(sorted(o["outside_participant_expected"] for o in
                                self.db.schedule.get_occurrences(self.day, self.day)), [0, 1, 1])
        before = list(self.db.conn.iterdump())
        self.db.close()
        self.db = DB(self.path)
        self.assertEqual(list(self.db.conn.iterdump()), before)
        self.assertEqual(self.db.conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_csv_round_trip_and_fingerprint_include_explicit_false(self):
        sid = self.series(False)
        files = schedule_export.export_files(self.db)
        row = sf.read_schedule_csv(sf.CLASSES_FILE, files[sf.CLASSES_FILE])[0]
        self.assertEqual(row["outside_participant_expected"], "no")
        plan = schedule_apply.plan_apply(self.db, self.config, files, self.day)
        self.assertTrue(plan.is_noop(), schedule_apply.render_plan(plan))
        fingerprint = sf.schedule_fingerprint(files)
        row["outside_participant_expected"] = "yes"
        files[sf.CLASSES_FILE] = sf.write_csv(sf.CLASS_COLUMNS, [row])
        self.assertNotEqual(fingerprint, sf.schedule_fingerprint(files))
        plan = schedule_apply.plan_apply(self.db, self.config, files, self.day)
        schedule_apply.apply_plan(self.db, plan, self.day)
        self.assertTrue(self.db.schedule.get_series(sid)["outside_participant_expected"])

    def test_legacy_or_blank_column_keeps_each_stored_flag(self):
        # A VMR class with an outside site and an external class without one:
        # both differ from their kind's default, so a default would flip them.
        vmr = self.db.schedule.insert_series("VMR class", "12345", "10:00", "10:45", "0,1,2,3,4",
                                             self.day, "2026-12-11", '["Room A", "Room B"]',
                                             outside_participant_expected=True)
        ext = self.series(False)
        files = schedule_export.export_files(self.db)
        rows = sf.read_schedule_csv(sf.CLASSES_FILE, files[sf.CLASSES_FILE])
        legacy = sf.write_csv(sf.CLASS_COLUMNS[:-1], rows)
        blank = sf.write_csv(sf.CLASS_COLUMNS, [{**r, "outside_participant_expected": ""} for r in rows])
        for label, text in (("legacy header", legacy), ("blank cells", blank)):
            with self.subTest(label):
                plan = schedule_apply.plan_apply(self.db, self.config,
                                                 {**files, sf.CLASSES_FILE: text}, self.day)
                self.assertTrue(plan.is_noop(), schedule_apply.render_plan(plan))
        self.assertTrue(self.db.schedule.get_series(vmr)["outside_participant_expected"])
        self.assertFalse(self.db.schedule.get_series(ext)["outside_participant_expected"])

    def test_interrupted_legacy_backfill_leaves_no_partial_schema(self):
        from sentinel.destinations import expects_outside_participant
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                path = Path(self.tmp.name) / f"interrupted-{fail_at}.db"
                with closing(sqlite3.connect(path)) as old, old:
                    old.executescript((Path(__file__).parent / "fixtures/schema_2_15.sql").read_text())
                    for sid in (1, 2):
                        old.execute("INSERT INTO series (id, name, vmr_alias, start_time, end_time, "
                                    "days_of_week, start_date, end_date, participants, destination_kind) "
                                    "VALUES (?, 'Legacy', '', '09:00', '10:00', '0', ?, ?, '[]', 'external')",
                                    (sid, self.day, self.day))
                        old.execute("INSERT INTO occurrences (series_id, date) VALUES (?, ?)", (sid, self.day))
                calls = 0

                def interrupt(row, fail_at=fail_at):
                    nonlocal calls
                    calls += 1
                    if calls == fail_at:
                        raise RuntimeError("interrupted migration")
                    return expects_outside_participant(row)

                with patch("sentinel.db.expects_outside_participant", side_effect=interrupt):
                    with self.assertRaisesRegex(RuntimeError, "interrupted migration"):
                        DB(path)
                with closing(sqlite3.connect(path)) as check:
                    for table in ("series", "occurrences"):
                        self.assertNotIn("outside_participant_expected",
                                         [r[1] for r in check.execute(f"PRAGMA table_info({table})")])
                reopened = DB(path)
                try:
                    self.assertEqual([r[0] for r in reopened.conn.execute(
                        "SELECT outside_participant_expected FROM series ORDER BY id")], [1, 1])
                    self.assertEqual([r[0] for r in reopened.conn.execute(
                        "SELECT outside_participant_expected FROM occurrences ORDER BY id")], [1, 1])
                finally:
                    reopened.close()

    def test_legacy_csv_and_new_import_default_and_validate(self):
        header = ["name", "vmr_alias", "destination", "start_time", "end_time",
                  "days_of_week", "start_date", "end_date", "participants"]
        row = dict(name="Class", vmr_alias="", destination="Our Zoom", start_time="09:00",
                   end_time="09:45", days_of_week="0", start_date=self.day,
                   end_date=self.day, participants="Room A;Room B")
        for value, expected in ((None, True), ("no", False), ("yes", True)):
            with self.subTest(value=value):
                cols = header if value is None else header + ["outside_participant_expected"]
                text = sf.write_csv(cols, [{**row, "outside_participant_expected": value}])
                result = csv_import.commit_import(self.db, self.config, text, trigger_materialize=lambda: None)
                self.assertTrue(result["valid"], result)
                sid = result["created_series_ids"][0]
                self.assertEqual(bool(self.db.schedule.get_series(sid)["outside_participant_expected"]), expected)
                self.db.schedule.deactivate_series(sid, self.day)
        bad = sf.write_csv(header + ["outside_participant_expected"], [{**row, "outside_participant_expected": "maybe"}])
        self.assertFalse(csv_import.dry_run(self.db, self.config, bad)["valid"])

    def test_mcp_flask_round_trip_false_copy_and_invalid_field(self):
        service = make_service(self.config, self.db)
        service.trigger_materialize = Mock()
        client = create_app(service).test_client()

        def transport(method, url, headers, data, **_):
            response = client.open(urlsplit(url).path, method=method, data=data, headers=headers)
            if response.status_code >= 400:
                raise HTTPError(url, response.status_code, "error", response.headers, io.BytesIO(response.data))
            return response.status_code, dict(response.headers), response.data

        server = MCPServer(SentinelAPI("http://sandbox.invalid", TEST_API_TOKEN, transport=transport))
        body = dict(name="Class", external_destination_id=self.dest, start_time="09:00", end_time="09:45",
                    start_date=self.day, end_date="2026-12-11", days_of_week="0,1,2,3,4",
                    participants=["Room A", "Room B"], outside_participant_expected=False)
        sid = server.call_tool("create_series", body)["id"]
        self.assertIs(server.call_tool("get_series", {"series_id": sid})["outside_participant_expected"], False)
        self.assertIs(server.call_tool("copy_series", {"series_id": sid})["outside_participant_expected"], False)
        update = {**body, "series_id": sid, "name": "Edited"}
        del update["outside_participant_expected"]
        server.call_tool("update_series", update)
        self.assertIs(server.call_tool("get_series", {"series_id": sid})["outside_participant_expected"], False)
        with self.assertRaisesRegex(APIError, "HTTP 400"):
            server.call_tool("update_series", {**update, "outside_participant_expected": "false"})
        with self.assertRaisesRegex(APIError, "HTTP 401"):
            MCPServer(SentinelAPI("http://sandbox.invalid", "invalid", transport=transport)).call_tool("list_series", {})
