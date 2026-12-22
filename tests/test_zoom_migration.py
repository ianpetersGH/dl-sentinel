"""Only fake Zoom APIs: durable creation, exact plans and retained history."""

import io
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from fixtures import make_config, make_service
from helpers import TEST_API_TOKEN
from sentinel.db import DB
from sentinel.config import WebAPITokenConfig, ZoomConfig
from sentinel.mcp_adapter import APIError, MCPServer, SentinelAPI
from sentinel.web import create_app
from sentinel.zoom_migration import MigrationConflict, MigrationError, ZoomMigration
from sentinel.zoom_meetings import ZoomMeetings


class FakeZoom:
    def __init__(self):
        self.creates = 0
        self.reads = []
        self.meeting = {"meeting_id": "81234567890", "crc": "81234567890.1234@zoomcrc.com",
                        "recurring": True, "host_email": "teacher@example.invalid",
                        "join_url": "https://zoom.invalid/j/81234567890", "warnings": []}

    def create(self, body):
        self.creates += 1
        return dict(self.meeting)

    def get(self, meeting_id):
        self.reads.append(meeting_id)
        if str(meeting_id) != self.meeting["meeting_id"]:
            raise MigrationError("Unknown synthetic meeting")
        return dict(self.meeting)


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DB(Path(self.tmp.name) / "scratch.db")
        self.addCleanup(lambda: self.db.close())
        self.config = make_config()
        self.zoom = FakeZoom()
        self.materialize = Mock()
        self.manager = ZoomMigration(self.db, self.config, self.zoom, self.materialize)
        self.vmr = self.db.schedule.insert_vmr("Class", "60001")
        self.sid = self.db.schedule.insert_series(
            "Class", "60001", "09:00", "09:45", "0,1,2,3,4", "2026-09-01", "2099-06-30",
            '["Room A", "Room B"]', outside_participant_expected=False)
        self.before = self.db.schedule.get_series(self.sid)

    def prepare(self, **overrides):
        body = {"series_id": self.sid, "outside_participant_expected": False,
                "create": {"host_email": "teacher@example.invalid", "topic": "Class", "recurring": True}}
        body.update(overrides)
        return self.manager.prepare(body)

    def apply(self, record, **kwargs):
        return self.manager.apply(record["token"], record["plan"], **kwargs)

    def test_create_review_switch_repeat_and_rollback_preserve_history(self):
        self.db.schedule.add_occurrence(self.sid, "2026-10-01", status="completed")
        old_occ = self.db.schedule.get_occurrences("2026-10-01", "2026-10-01")[0]
        sid = self.db.calls.record_session("60001", "2026-10-01T13:00:00Z", "completed",
                                           occurrence_id=old_occ["occurrence_id"], destination_kind="vmr")
        self.db.calls.update_session_state(sid, "completed", ended_at="2026-10-01T13:45:00Z")
        plan = self.prepare()
        self.assertEqual(self.zoom.creates, 0)
        ready = self.apply(plan)
        self.assertEqual(ready["state"], "meeting_ready")
        self.assertEqual(self.db.schedule.get_series(self.sid), self.before)
        self.assertEqual(self.zoom.creates, 1)
        with self.assertRaises(MigrationConflict):
            self.apply(plan)  # old pre-create review cannot authorize the switch
        applied = self.apply(ready)
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(self.apply(ready), applied)
        after = self.db.schedule.get_series(self.sid)
        self.assertEqual((after["destination_kind"], after["external_mode"], after["vmr_alias"]),
                         ("external", "direct", ""))
        self.assertEqual(after["outside_participant_expected"], 0)
        self.db.schedule.add_occurrence(self.sid, "2026-10-02", status="completed")
        migrated_occ = self.db.schedule.get_occurrences("2026-10-02", "2026-10-02")[0]
        rolled = self.manager.rollback(applied["token"], applied["rollback_plan"])
        self.assertEqual(rolled["state"], "rolled_back")
        self.assertEqual(self.manager.rollback(applied["token"], applied["rollback_plan"]), rolled)
        self.assertEqual(self.db.schedule.get_series(self.sid), self.before)
        self.assertEqual(self.db.calls.occurrence_detail(old_occ["occurrence_id"])["vmr_alias"], "60001")
        old_detail = self.db.calls.occurrence_detail(old_occ["occurrence_id"])
        self.assertEqual(old_detail["destination_snapshot_source"], "materialized")
        self.assertEqual(old_detail["session"]["destination"], "60001")
        migrated_detail = self.db.calls.occurrence_detail(migrated_occ["occurrence_id"])
        self.assertEqual(migrated_detail["destination_kind"], "external")
        self.assertEqual(migrated_detail["external_destination_id"], after["external_destination_id"])
        self.assertEqual(len(self.db.schedule.list_external_destinations()), 1)
        self.assertEqual(self.zoom.creates, 1)

    def test_reuses_registered_meeting_and_preserves_registry_kind(self):
        dest = self.db.schedule.create_external_destination("Existing", self.zoom.meeting["crc"])
        plan = self.prepare(create=None, reuse_destination_id=dest)
        self.assertEqual(self.zoom.reads, ["81234567890"])
        self.assertEqual(plan["plan"]["destination"]["id"], dest)
        applied = self.apply(plan)
        self.assertEqual(self.db.schedule.get_series(self.sid)["external_destination_id"], dest)
        self.assertEqual(self.db.schedule.get_external_destination(dest)["kind"], "external")
        self.assertEqual(self.zoom.creates, 0)
        self.assertNotIn("created_destination", applied)

    def test_bridged_zoom_switch_and_rollback_restore_alias_and_real_far_end(self):
        dest = self.db.schedule.create_external_destination("Partner", self.zoom.meeting["crc"])
        self.db.schedule.update_series(self.sid, "Class", "60001", "09:00", "09:45", "0,1,2,3,4",
                                       "2026-09-01", "2099-06-30", '["Room A", "Room B"]', "2026-09-01",
                                       destination_kind="external", external_destination_id=dest,
                                       external_mode="bridged", outside_participant_expected=True)
        before = self.db.schedule.get_series(self.sid)
        plan = self.prepare(create=None, reuse_destination_id=dest, outside_participant_expected=True)
        applied = self.apply(plan)
        self.assertEqual(self.db.schedule.get_series(self.sid)["external_mode"], "direct")
        self.manager.rollback(applied["token"], applied["rollback_plan"])
        self.assertEqual(self.db.schedule.get_series(self.sid), before)

    def test_unknown_create_result_survives_restart_without_duplicate_post(self):
        original = self.zoom.create

        def lost(body):
            original(body)
            raise TimeoutError("response lost after remote acceptance")

        plan = self.prepare()
        with patch.object(self.zoom, "create", side_effect=lost):
            uncertain = self.apply(plan)
        self.assertEqual(uncertain["state"], "uncertain")
        self.db.close()
        self.db = DB(Path(self.tmp.name) / "scratch.db")
        self.manager = ZoomMigration(self.db, self.config, self.zoom, self.materialize)
        with self.assertRaises(MigrationConflict):
            self.apply(plan)
        with self.assertRaises(MigrationConflict):
            self.prepare()
        with self.assertRaises(MigrationConflict):
            self.manager.abandon(plan["token"])
        recovered = self.manager.reconcile(plan["token"], meeting_id="81234567890")
        applied = self.apply(recovered)
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(self.zoom.creates, 1)

    def test_lost_database_write_after_create_requires_reconciliation(self):
        plan = self.prepare()
        original = self.manager._write

        def fail_result(record, event):
            if event == "Zoom create result retained":
                raise sqlite3.OperationalError("synthetic disk full")
            return original(record, event)

        with patch.object(self.manager, "_write", side_effect=fail_result):
            with self.assertRaises(sqlite3.OperationalError):
                self.apply(plan)
        self.assertEqual(self.manager.get(plan["token"])["state"], "creating")
        with self.assertRaises(MigrationConflict):
            self.apply(plan)
        recovered = self.manager.reconcile(plan["token"], meeting_id="81234567890")
        self.assertEqual(self.apply(recovered)["state"], "applied")
        self.assertEqual(self.zoom.creates, 1)

    def test_late_local_failure_rolls_back_destination_and_series_but_keeps_meeting(self):
        ready = self.apply(self.prepare())
        before = self.db.schedule.get_series(self.sid)
        with patch.object(self.db.schedule, "save_series", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.apply(ready)
        self.assertEqual(self.db.schedule.get_series(self.sid), before)
        self.assertEqual(self.db.schedule.list_external_destinations(), {})
        self.assertEqual(self.manager.get(ready["token"])["meeting"]["meeting_id"], "81234567890")
        self.assertEqual(self.apply(ready)["state"], "applied")
        self.assertEqual(self.zoom.creates, 1)

    def test_stale_plan_before_and_after_create_never_repeats_creation(self):
        plan = self.prepare()
        self.db.schedule.add_exception_day("2099-01-01", "Changed")
        with self.assertRaises(MigrationConflict):
            self.apply(plan)
        self.assertEqual(self.zoom.creates, 0)
        plan = self.manager.refresh_plan(plan["token"])
        ready = self.apply(plan)
        self.db.schedule.add_exception_day("2099-01-02", "Changed again")
        with self.assertRaises(MigrationConflict):
            self.apply(ready)
        refreshed = self.manager.refresh_plan(ready["token"])
        with self.assertRaises(MigrationConflict):
            self.apply(ready)
        self.assertEqual(self.apply(refreshed)["state"], "applied")
        self.assertEqual(self.zoom.creates, 1)

    def test_active_and_owned_calls_refuse_switch_and_rollback(self):
        plan = self.prepare(create=None, meeting_id="81234567890")
        self.db.schedule.add_occurrence(self.sid, "2026-10-01", status="active")
        occ = self.db.schedule.get_occurrences("2026-10-01", "2026-10-01")[0]
        with self.assertRaises(MigrationConflict):
            self.apply(plan)
        self.db.schedule.update_occurrence_status(occ["occurrence_id"], "completed", ended_at="2026-10-01T15:00:00Z")
        session = self.db.calls.record_session("60001", "2026-10-01T13:00:00Z", "disconnect_failed",
                                               occurrence_id=occ["occurrence_id"])
        with self.assertRaises(MigrationConflict):
            self.apply(plan)
        self.db.calls.update_session_state(session, "completed", ended_at="2026-10-01T15:00:00Z")
        applied = self.apply(plan)
        self.db.schedule.add_occurrence(self.sid, "2026-10-02", status="starting")
        with self.assertRaises(MigrationConflict):
            self.manager.rollback(applied["token"], applied["rollback_plan"])

    def test_rollback_stale_refusal_and_explicit_new_review(self):
        applied = self.apply(self.prepare(create=None, meeting_id="81234567890"))
        self.db.schedule.add_exception_day("2099-01-01", "Changed")
        with self.assertRaises(MigrationConflict):
            self.manager.rollback(applied["token"], applied["rollback_plan"])
        refreshed = self.manager.prepare_rollback(applied["token"])
        self.assertEqual(self.manager.rollback(applied["token"], refreshed["rollback_plan"])["state"], "rolled_back")

    def test_warning_review_and_outside_dialout_acknowledgement(self):
        self.zoom.meeting["warnings"] = ["Waiting room is enabled"]
        with self.db.transaction() as conn:
            conn.execute("UPDATE series SET external_sites = ? WHERE id = ?",
                         ('[{"site":"Partner", "destination":"partner@example.invalid", "kind":"external"}]', self.sid))
        with self.assertRaises(MigrationError):
            self.prepare()
        plan = self.prepare(create=None, meeting_id="81234567890", outside_sites_ready=True,
                            outside_participant_expected=True)
        with self.assertRaises(MigrationError):
            self.apply(plan)
        applied = self.apply(plan, acknowledge_warnings=True)
        self.assertIsNone(self.db.schedule.get_series(self.sid)["external_sites"])
        self.assertEqual(self.db.schedule.get_series(self.sid)["outside_participant_expected"], 1)
        self.manager.rollback(applied["token"], applied["rollback_plan"])
        self.assertIsNotNone(self.db.schedule.get_series(self.sid)["external_sites"])

    def test_simultaneous_apply_or_reconcile_cannot_race_a_post(self):
        plan = self.prepare()
        entered, release = threading.Event(), threading.Event()
        result = []
        original = self.zoom.create

        def hold(body):
            entered.set()
            if not release.wait(5):
                raise AssertionError("create not released")
            return original(body)

        with patch.object(self.zoom, "create", side_effect=hold):
            thread = threading.Thread(target=lambda: result.append(self.apply(plan)))
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.manager.get(plan["token"])["state"], "creating")
                with self.assertRaises(MigrationConflict):
                    self.apply(plan)
                with self.assertRaises(MigrationConflict):
                    self.manager.reconcile(plan["token"], no_meeting_created=True)
            finally:
                release.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0]["state"], "meeting_ready")
        self.assertEqual(self.zoom.creates, 1)

    def test_postcommit_materialization_failure_does_not_undo_switch(self):
        self.materialize.side_effect = RuntimeError("offline")
        result = self.apply(self.prepare(create=None, meeting_id="81234567890"))
        self.assertEqual(result["state"], "applied")
        self.assertIn("Schedule committed", result["followup_warning"])
        self.assertEqual(self.db.schedule.get_series(self.sid)["destination_kind"], "external")

    def test_remote_settings_change_requires_new_review_without_creating_again(self):
        plan = self.prepare(create=None, meeting_id="81234567890")
        self.zoom.meeting["warnings"] = ["Waiting room changed"]
        with self.assertRaisesRegex(MigrationConflict, "Zoom meeting changed"):
            self.apply(plan)
        revised = self.manager.refresh_plan(plan["token"])
        self.assertEqual(revised["plan"]["warnings"], ["Waiting room changed"])
        with self.assertRaises(MigrationConflict):
            self.apply(plan, acknowledge_warnings=True)
        self.assertEqual(self.apply(revised, acknowledge_warnings=True)["state"], "applied")
        self.assertEqual(self.zoom.creates, 0)

    def test_no_meeting_attestation_and_known_resource_abandonment_are_explicit(self):
        plan = self.prepare()
        with patch.object(self.zoom, "create", side_effect=TimeoutError("unknown")):
            self.apply(plan)
        with self.assertRaises(MigrationError):
            self.manager.reconcile(plan["token"], no_meeting_created="yes")
        resolved = self.manager.reconcile(plan["token"], no_meeting_created=True)
        self.assertEqual(resolved["state"], "no_meeting")
        fresh = self.apply(self.prepare())
        abandoned = self.manager.abandon(fresh["token"])
        self.assertEqual(abandoned["state"], "abandoned")
        self.assertEqual(abandoned["remote_results"][0]["meeting_id"], "81234567890")
        self.assertEqual(self.db.schedule.get_series(self.sid), self.before)

    def test_vmr_provisioning_changes_do_not_prevent_safe_rollback(self):
        applied = self.apply(self.prepare(create=None, meeting_id="81234567890"))
        self.db.schedule.set_vmr_provision_state(self.vmr, "created")
        self.assertEqual(self.manager.rollback(applied["token"], applied["rollback_plan"])["state"], "rolled_back")

    def test_malformed_remote_result_is_retained_and_cannot_repeat_create(self):
        plan = self.prepare()
        self.zoom.meeting["crc"] = "not-a-zoom-address"
        result = self.apply(plan)
        self.assertEqual(result["state"], "uncertain")
        self.assertEqual(result["remote_results"][0]["meeting_id"], "81234567890")
        with self.assertRaises(MigrationConflict):
            self.apply(plan)
        self.assertEqual(self.zoom.creates, 1)

    def test_journal_paginates_retained_references_after_browser_loss(self):
        tokens = []
        for _ in range(3):
            record = self.prepare()
            tokens.append(record["token"])
            self.manager.abandon(record["token"])
        page = self.manager.journal(limit=2)
        self.assertEqual([r["token"] for r in page["migrations"]], list(reversed(tokens[1:])))
        older = self.manager.journal(limit=2, before=page["next_before"])
        self.assertEqual([r["token"] for r in older["migrations"]], tokens[:1])
        self.assertIsNone(older["next_before"])
        self.assertEqual(self.manager.get(tokens[0])["state"], "abandoned")
        for kwargs in ({"limit": 0}, {"limit": True}, {"before": -1}, {"before": "bad"}):
            with self.assertRaises(MigrationError):
                self.manager.journal(**kwargs)

    def test_every_mcp_route_requires_all_its_scopes_before_manager_access(self):
        credential = WebAPITokenConfig("migration", "synthetic-migration-token-0123456789", ())
        self.config.web.api_tokens = [credential]
        app = create_app(make_service(self.config, self.db))
        manager = Mock()
        app.extensions["zoom_migration"] = manager
        client = app.test_client()

        def transport(method, url, headers, data, **_):
            parsed = urlsplit(url)
            response = client.open(parsed.path + ("?" + parsed.query if parsed.query else ""),
                                   method=method, data=data, headers=headers)
            if response.status_code >= 400:
                raise HTTPError(url, response.status_code, "error", response.headers, io.BytesIO(response.data))
            return response.status_code, dict(response.headers), response.data

        server = MCPServer(SentinelAPI("http://sandbox.invalid", credential.token, transport=transport))
        cases = [
            ("list", "journal", {"limit": 2}, {"schedule.read", "zoom.read"}),
            ("status", "get", {"token": "synthetic"}, {"schedule.read", "zoom.read"}),
            ("prepare", "prepare", {"series_id": 1, "outside_participant_expected": False,
                                      "meeting_id": "81234567890"}, {"schedule.write", "zoom.read"}),
            ("apply", "apply", {"token": "synthetic", "plan": {}}, {"schedule.write", "zoom.read", "zoom.write"}),
            ("reconcile", "reconcile", {"token": "synthetic", "no_meeting_created": True}, {"schedule.write", "zoom.read"}),
            ("refresh_plan", "refresh_plan", {"token": "synthetic"}, {"schedule.write", "zoom.read"}),
            ("prepare_rollback", "prepare_rollback", {"token": "synthetic"}, {"schedule.write", "zoom.read"}),
            ("rollback", "rollback", {"token": "synthetic", "plan": {}}, {"schedule.write", "zoom.read"}),
            ("abandon", "abandon", {"token": "synthetic"}, {"schedule.write", "zoom.read"}),
        ]
        for tool, method, args, scopes in cases:
            getattr(manager, method).return_value = {"ok": tool}
            for granted in [scopes - {missing} for missing in scopes] + [{"tutoring.view", "tutoring.control"}]:
                credential.scopes = tuple(granted)
                manager.reset_mock()
                with self.subTest(tool=tool, scopes=granted), self.assertRaisesRegex(APIError, "HTTP 403"):
                    server.call_tool("zoom_migration_" + tool, args)
                self.assertEqual(manager.mock_calls, [])
            credential.scopes = tuple(scopes)
            self.assertEqual(server.call_tool("zoom_migration_" + tool, args), {"ok": tool})

    def test_schedule_scope_alone_never_exposes_retained_meeting_credentials(self):
        self.zoom.meeting["passcode"] = "synthetic-private-passcode"
        record = self.prepare(create=None, meeting_id="81234567890")
        credential = WebAPITokenConfig("schedule-only", "synthetic-migration-token-0123456789",
                                       ("schedule.read", "schedule.write"))
        self.config.web.api_tokens = [credential]
        app = create_app(make_service(self.config, self.db))
        app.extensions["zoom_migration"] = self.manager
        client = app.test_client()
        headers = {"Authorization": "Bearer " + credential.token}
        path = "/api/schedule/zoom-migrations/" + record["token"]
        for method, url in (("GET", path), ("GET", "/api/schedule/zoom-migrations"),
                            ("POST", path + "/rollback-plan"), ("POST", path + "/rollback"),
                            ("POST", path + "/abandon")):
            response = client.open(url, method=method, headers=headers, json={})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(set(response.json), {"description"})
            self.assertNotIn("synthetic-private-passcode", response.get_data(as_text=True))
        self.assertEqual(self.manager.get(record["token"])["state"], "meeting_ready")
        credential.scopes += ("zoom.read",)
        response = client.get(path, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["meeting"]["passcode"], "synthetic-private-passcode")

    def test_bad_sql_identifiers_are_refused_before_database_or_remote_work(self):
        app = create_app(make_service(self.config, self.db))
        app.extensions["zoom_migration"] = self.manager
        client = app.test_client()
        headers = {"Authorization": "Bearer " + TEST_API_TOKEN}
        base = {"series_id": self.sid, "outside_participant_expected": False, "meeting_id": "81234567890"}
        for key in ("series_id", "reuse_destination_id"):
            for value in (False, 0, -1, {}, [], "1", 2**100):
                body = {**base, key: value}
                if key == "reuse_destination_id":
                    del body["meeting_id"]
                with self.subTest(key=key, value=value), patch.object(
                        self.db, "transaction", side_effect=AssertionError("DB access before validation")):
                    response = client.post("/api/schedule/zoom-migrations/prepare", headers=headers, json=body)
                self.assertEqual(response.status_code, 400)
        for value in ("false", "0", "-1", str(2**100)):
            with patch.object(self.db, "locked", side_effect=AssertionError("DB access before validation")):
                response = client.get("/api/schedule/zoom-migrations", query_string={"before": value}, headers=headers)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.zoom.creates, 0)
        self.assertEqual(self.zoom.reads, [])
        self.assertEqual(self.manager.journal()["migrations"], [])

    def test_invalid_destination_text_is_refused_without_remote_work(self):
        app = create_app(make_service(self.config, self.db))
        app.extensions["zoom_migration"] = self.manager
        client = app.test_client()
        headers = {"Authorization": "Bearer " + TEST_API_TOKEN}
        body = {"series_id": self.sid, "outside_participant_expected": False,
                "create": {"host_email": "teacher@example.invalid", "topic": "Class", "recurring": True}}
        for name in (None, False, [], {}, "", "\ud800"):
            with self.subTest(name=repr(name)), patch.object(
                    self.db.schedule, "get_external_destination_by_name",
                    side_effect=AssertionError("invalid text reached SQL")):
                response = client.post("/api/schedule/zoom-migrations/prepare", headers=headers,
                                       json={**body, "destination_name": name})
            self.assertEqual(response.status_code, 400)
        for field, value in (("host_email", "\ud800@example.invalid"), ("topic", "\ud800")):
            response = client.post("/api/schedule/zoom-migrations/prepare", headers=headers,
                                   json={**body, "create": {**body["create"], field: value}})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.zoom.creates, 0)
        self.assertEqual(self.zoom.reads, [])
        self.assertEqual(self.manager.journal()["migrations"], [])

    def actual_meetings(self, *, lose_create=False, reload_on_get=False):
        self.config.zoom = ZoomConfig("account-A", "client-A", "synthetic-secret-A")
        calls = []

        def factory(credentials):
            def request(method, path, **kwargs):
                calls.append((credentials.account_id, method, path))
                if path.startswith("/users/") and method == "GET":
                    return {"type": 2, "status": "active"}
                if method == "POST" and lose_create:
                    raise TimeoutError("synthetic response lost")
                if method == "GET" and reload_on_get:
                    self.config.zoom = ZoomConfig("account-B", "client-B", "synthetic-secret-B")
                return {"id": "81234567890", "type": 3, "h323_password": "1234",
                        "host_email": "teacher@example.invalid", "settings": {"waiting_room": False}}
            client = Mock()
            client.request = request
            return client

        self.manager.meetings = ZoomMeetings(self.config, client_factory=factory)
        return calls

    def test_account_change_refuses_create_until_explicit_new_review(self):
        calls = self.actual_meetings()
        plan = self.prepare()
        self.config.zoom = ZoomConfig("account-B", "client-B", "synthetic-secret-B")
        with self.assertRaisesRegex(MigrationConflict, "credentials changed"):
            self.apply(plan)
        self.assertEqual(calls, [])
        revised = self.manager.refresh_plan(plan["token"])
        ready = self.apply(revised)
        self.assertTrue(all(account == "account-B" for account, _, _ in calls))
        self.assertEqual(ready["origin_zoom_context"]["account_id"], "account-B")
        self.assertNotIn("synthetic-secret", str(ready))

    def test_reload_after_admission_cannot_change_bound_create_account(self):
        calls = self.actual_meetings()
        plan = self.prepare()
        check = self.manager._check_plan

        def reload_after_check(*args):
            check(*args)
            self.config.zoom = ZoomConfig("account-B", "client-B", "synthetic-secret-B")

        with patch.object(self.manager, "_check_plan", side_effect=reload_after_check):
            ready = self.apply(plan)
        self.assertTrue(all(account == "account-A" for account, _, _ in calls))
        self.assertEqual(ready["origin_zoom_context"], plan["zoom_context"])
        for action in (lambda: self.apply(ready), lambda: self.manager.refresh_plan(ready["token"])):
            with self.assertRaises(MigrationConflict):
                action()
        self.config.zoom = ZoomConfig("account-A", "client-A", "synthetic-rotated-secret")
        revised = self.manager.refresh_plan(ready["token"])
        self.assertNotEqual(revised["zoom_context"], revised["origin_zoom_context"])
        self.assertEqual(self.apply(revised)["state"], "applied")
        self.assertEqual(sum(method == "POST" for _, method, _ in calls), 1)

    def test_uncertain_recovery_keeps_origin_account_across_credential_rotation(self):
        calls = self.actual_meetings(lose_create=True)
        uncertain = self.apply(self.prepare())
        self.assertEqual(uncertain["state"], "uncertain")
        before = list(calls)
        self.config.zoom = ZoomConfig("account-B", "client-B", "synthetic-secret-B")
        for kwargs in ({"meeting_id": "81234567890"}, {"no_meeting_created": True}):
            with self.assertRaisesRegex(MigrationConflict, "originating account"):
                self.manager.reconcile(uncertain["token"], **kwargs)
        self.assertEqual(calls, before)
        self.config.zoom = ZoomConfig("account-A", "client-A", "synthetic-rotated-secret")
        ready = self.manager.reconcile(uncertain["token"], meeting_id="81234567890")
        self.assertEqual(ready["origin_zoom_context"], uncertain["origin_zoom_context"])
        self.assertNotEqual(ready["zoom_context"], ready["origin_zoom_context"])
        self.assertEqual(ready["state"], "meeting_ready")

    def test_reload_during_existing_meeting_prepare_does_not_publish_stale_review(self):
        calls = self.actual_meetings(reload_on_get=True)
        with self.assertRaisesRegex(MigrationConflict, "during preparation"):
            self.prepare(create=None, meeting_id="81234567890")
        self.assertEqual([account for account, _, _ in calls], ["account-A"])
        self.assertEqual(self.manager.journal()["migrations"], [])

    def test_legacy_metadata_is_marked_as_inferred_and_not_rewritten(self):
        self.db.close()
        path = Path(self.tmp.name) / "legacy.db"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript((Path(__file__).parent / "fixtures/schema_2_15.sql").read_text())
            conn.execute("INSERT INTO series (id, name, vmr_alias, start_time, end_time, days_of_week, "
                         "start_date, end_date, participants) VALUES (1,'Old','60001','09:00','10:00','0',"
                         "'2026-10-01','2026-10-01','[]')")
            conn.execute("INSERT INTO occurrences (series_id,date,status) VALUES (1,'2026-10-01','completed')")
        self.db = DB(path)
        detail = self.db.calls.occurrence_detail(1)
        self.assertEqual(detail["destination_snapshot_source"], "legacy_series")
        self.assertEqual(detail["vmr_alias"], "60001")
        with self.db.transaction() as conn:
            conn.execute("UPDATE series SET vmr_alias='60002'")
        self.db.close()
        self.db = DB(path)
        self.assertEqual(self.db.calls.occurrence_detail(1)["vmr_alias"], "60001")

    def test_mcp_to_flask_exact_plan_auth_and_stale_recovery_contract(self):
        service = make_service(self.config, self.db)
        service.trigger_materialize = Mock()
        app = create_app(service)
        app.extensions["zoom_migration"] = self.manager
        client = app.test_client()

        def transport(method, url, headers, data, **_):
            response = client.open(urlsplit(url).path, method=method, data=data, headers=headers)
            if response.status_code >= 400:
                raise HTTPError(url, response.status_code, "error", response.headers, io.BytesIO(response.data))
            return response.status_code, dict(response.headers), response.data

        server = MCPServer(SentinelAPI("http://sandbox.invalid", TEST_API_TOKEN, transport=transport))
        result = server.call_tool("zoom_migration_prepare", {"series_id": self.sid,
                                  "outside_participant_expected": False, "meeting_id": "81234567890"})
        token = result["token"]
        with self.assertRaisesRegex(APIError, "HTTP 409"):
            server.call_tool("zoom_migration_apply", {"token": token, "plan": {}})
        self.db.schedule.add_exception_day("2099-01-01", "Change")
        with self.assertRaisesRegex(APIError, "HTTP 409"):
            server.call_tool("zoom_migration_apply", {"token": token, "plan": result["plan"]})
        result = server.call_tool("zoom_migration_refresh_plan", {"token": token})
        applied = server.call_tool("zoom_migration_apply", {"token": token, "plan": result["plan"]})
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(server.call_tool("zoom_migration_status", {"token": token})["state"], "applied")
        rolled = server.call_tool("zoom_migration_rollback", {"token": token, "plan": applied["rollback_plan"]})
        self.assertEqual(rolled["state"], "rolled_back")
        with self.assertRaisesRegex(APIError, "HTTP 401"):
            MCPServer(SentinelAPI("http://sandbox.invalid", "bad", transport=transport)).call_tool(
                "zoom_migration_status", {"token": token})
