"""Failed imports and granular saves leave no half-written schedule."""

import json
import sqlite3
import threading
from unittest.mock import Mock, patch

from sentinel import csv_import, junction_import
from sentinel.closures import closure_plan, school_map
from sentinel.series import save_series
from sentinel.destinations import DestinationError
from sentinel.web import schedule as web_schedule
from test_csv_import import CsvImportTestCase, csv_text, row
from test_external_destinations_api import ExternalDestinationApiTestCase
from test_junction_import import JunctionTestCase, course, export_text


class AtomicCsvTests(CsvImportTestCase):
    def test_late_write_failure_restores_all_rows_and_skips_network(self):
        original = self.db.schedule.insert_series
        materialize = Mock()
        before = list(self.db.conn.iterdump())

        def write_then_fail(*args, **kwargs):
            original(*args, **kwargs)
            if args[0] == "Second":
                raise sqlite3.OperationalError("synthetic full disk")

        with patch.object(self.db.schedule, "insert_series", side_effect=write_then_fail):
            with self.assertRaises(sqlite3.OperationalError):
                csv_import.commit_import(
                    self.db, self.config,
                    csv_text(row(name="First"), row(name="Second", start="10:00", end="10:45")),
                    trigger_materialize=materialize)
        self.assertEqual(list(self.db.conn.iterdump()), before)
        materialize.assert_not_called()

    def test_concurrent_imports_validate_against_the_committed_winner(self):
        entered = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        original = csv_import._validate_file
        results = []
        errors = []

        def validation(*args):
            result = original(*args)
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError("writer was not released")
            return result

        def run(second=False):
            if second:
                second_started.set()
            try:
                results.append(csv_import.commit_import(
                    self.db, self.config, csv_text(row()),
                    trigger_materialize=lambda: None))
            except BaseException as error:
                errors.append(error)

        with patch.object(csv_import, "_validate_file", side_effect=validation):
            first = threading.Thread(target=run)
            second = threading.Thread(target=run, args=(True,))
            first.start()
            try:
                self.assertTrue(entered.wait(5))
                second.start()
                self.assertTrue(second_started.wait(5))
            finally:
                release.set()
                first.join(5)
                if second.ident:
                    second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sorted(r["valid"] for r in results), [False, True])
        self.assertEqual(len(self.db.schedule.list_series()), 1)

    def test_remote_failure_is_reported_as_committed_and_not_retryable(self):
        result = csv_import.commit_import(
            self.db, self.config, csv_text(row()),
            trigger_materialize=Mock(side_effect=RuntimeError("offline")))
        self.assertTrue(result["valid"])
        self.assertEqual(len(result["created_series_ids"]), 1)
        self.assertIn("Schedule committed", result["warnings"][0])

    def test_granular_save_rolls_back_the_claim_when_series_write_fails(self):
        fields = {"name": "Class", "vmr_alias": "60001", "start_time": "09:00",
                  "end_time": "09:45", "days_of_week": "0", "start_date": "2026-12-07",
                  "end_date": "2026-12-07", "participants": ["Room A", "Room B"],
                  "destination_kind": "external", "external_mode": "bridged",
                  "host_view": None}
        with patch.object(self.db.schedule, "save_series", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                save_series(self.db, fields, today="2026-12-04")
        self.assertEqual(self.db.schedule.list_vmrs(), [])
        self.assertEqual(self.db.schedule.list_series(), [])


class AtomicJunctionTests(JunctionTestCase):
    def test_changed_partner_sites_are_previewed_and_change_closure_meaning(self):
        junction_import.save_site_destination(self.db, "Partner", "81234567890@zoomcrc.com")
        plain = export_text(course())
        partner = export_text(course(receive=("WESTLAKE CART", "Partner")), receive_pairs=2)
        junction_import.commit_import(self.db, self.config, plain, trigger_materialize=lambda: None)
        for text, expected in ((partner, True), (plain, False)):
            preview = junction_import.dry_run(self.db, self.config, text)["rows"][0]
            self.assertIs(preview["outside_participant_expected"], expected)
            self.assertIs(preview["previous_outside_participant_expected"], not expected)
            junction_import.commit_import(self.db, self.config, text, trigger_materialize=lambda: None)
            series = self.db.schedule.list_series()[0]
            effect = closure_plan(series, {"Brookside": "Snow"}, school_map(self.config.devices))
            self.assertEqual(effect["cancel"], not expected)
        # An explicit override survives a reimport with the same sites.
        with self.db.transaction() as conn:
            conn.execute("UPDATE series SET outside_participant_expected = 1")
        preview = junction_import.dry_run(self.db, self.config, plain)["rows"][0]
        self.assertIs(preview["outside_participant_expected"], True)
        junction_import.commit_import(self.db, self.config, plain, trigger_materialize=lambda: None)
        self.assertEqual(self.db.schedule.list_series()[0]["outside_participant_expected"], 1)

    def test_import_bookkeeping_failure_restores_series_and_existing_history(self):
        text = export_text(course())
        result = junction_import.commit_import(
            self.db, self.config, text, trigger_materialize=lambda: None)
        series_id = result["created_series_ids"][0]
        self.db.schedule.add_occurrence(series_id, "2026-09-08")
        before = list(self.db.conn.iterdump())
        materialize = Mock()
        with patch.object(self.db.schedule, "record_imported_course", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                junction_import.commit_import(
                    self.db, self.config, export_text(course(start="8:08 am")),
                    today="2026-09-01", trigger_materialize=materialize)
        self.assertEqual(list(self.db.conn.iterdump()), before)
        self.assertEqual(json.loads(self.db.schedule.get_series(series_id)["participants"]),
                         ["Brookside DL Room", "Westlake CART"])
        materialize.assert_not_called()

    def test_remote_failure_reports_successful_commit(self):
        result = junction_import.commit_import(
            self.db, self.config, export_text(course()),
            trigger_materialize=Mock(side_effect=RuntimeError("offline")))
        self.assertTrue(result["valid"])
        self.assertEqual(len(result["created_series_ids"]), 1)
        self.assertIn("Schedule committed", result["warnings"][0])


class AtomicGranularApiTests(ExternalDestinationApiTestCase):
    def test_slow_layout_lookup_does_not_hold_the_database_lock(self):
        entered, release, read_complete = (threading.Event() for _ in range(3))
        results = []

        def layouts():
            entered.set()
            if not release.wait(5):
                raise AssertionError("layout lookup was not released")
            return []

        def read():
            self.service.db.schedule.list_series()
            read_complete.set()

        fake = Mock()
        fake.get_layout_options.side_effect = layouts
        with patch.object(self.service.orchestrator, "pexip", fake), \
                patch.object(self.service, "trigger_materialize"):
            writer = threading.Thread(target=lambda: results.append(self.post_series(vmr_alias="60001")))
            reader = threading.Thread(target=read)
            writer.start()
            try:
                self.assertTrue(entered.wait(5))
                reader.start()
                self.assertTrue(read_complete.wait(5), "layout I/O held the database lock")
            finally:
                release.set()
                writer.join(5)
                if reader.ident:
                    reader.join(5)
        self.assertFalse(writer.is_alive() or reader.is_alive())
        self.assertEqual(results[0].status_code, 201)

    def test_destination_delete_waits_for_validation_and_save_then_is_refused(self):
        dest_id = self.register()
        entered, release, deleting = (threading.Event() for _ in range(3))
        original = web_schedule.series_fields
        results, failures = [], []

        def validate(*args, **kwargs):
            fields = original(*args, **kwargs)
            entered.set()
            if not release.wait(5):
                raise AssertionError("save was not released")
            return fields

        def save():
            results.append(self.post_series(external_destination_id=dest_id))

        def delete():
            deleting.set()
            try:
                self.service.db.schedule.delete_external_destination(dest_id)
            except DestinationError as error:
                failures.append(str(error))

        with patch.object(web_schedule, "series_fields", side_effect=validate):
            writer = threading.Thread(target=save)
            deleter = threading.Thread(target=delete)
            writer.start()
            try:
                self.assertTrue(entered.wait(5))
                deleter.start()
                self.assertTrue(deleting.wait(5))
            finally:
                release.set()
                writer.join(5)
                if deleter.ident:
                    deleter.join(5)
        self.assertFalse(writer.is_alive() or deleter.is_alive())
        self.assertEqual(results[0].status_code, 201)
        self.assertIn("still used", failures[0])
        self.assertIsNotNone(self.service.db.schedule.get_external_destination(dest_id))

    def test_retired_series_is_rejected_and_postcommit_failure_returns_saved_id(self):
        dest_id = self.register()
        with patch.object(self.service, "trigger_materialize", side_effect=RuntimeError("offline")):
            response = self.post_series(external_destination_id=dest_id)
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertIn("Class saved", body["warnings"][0])
        sid = body["id"]
        self.service.db.schedule.deactivate_series(sid, self.start_date)
        response = self.post_series(id=sid, name="Stale edit", external_destination_id=dest_id)
        self.assertEqual(response.status_code, 404)
        self.assertNotEqual(self.service.db.schedule.get_series(sid)["name"], "Stale edit")
