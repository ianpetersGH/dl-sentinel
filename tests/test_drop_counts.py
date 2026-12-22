"""Recorded drop episodes survive recovery, operator actions and migration."""

import csv
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fixtures import WebTestCase, default_rooms, make_config
from helpers import (CONNECTED_XML, FakeCodec, FakePexip, fast_clock,
                     restart_orchestrator)
from sentinel import reports
from sentinel.constants import NOTE_DROPPED, NOTE_RECOVERED
from sentinel.db import DB
from sentinel.orchestrator import (FAILED_LEG_RETRY_SEC, LEG_CONNECTED,
                                   LEG_DISCONNECTED, Orchestrator)
from sentinel.stores.calls import recorded_drop_count
from sentinel.upgrade import journal as journal_mod
from sentinel.upgrade.dblayout import db_layout, fingerprint, store_classes
from sentinel.upgrade.updater import Updater
from test_upgrade_updater import UpdaterTestCase


class DropCounterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "calls.db"
        self.db = DB(self.path)
        self.addCleanup(lambda: self.db.close())
        self.codec = FakeCodec()
        for name in ("Room A", "Room B"):
            self.codec.set(name)
        self.config = make_config(default_rooms(sip=True, auto_answer=True),
                                  dial_direction="codec")
        sleep, monotonic = fast_clock()
        self.orch = Orchestrator(self.config, self.codec, self.db,
                                 lambda _msg: None, sleep_fn=sleep,
                                 monotonic_fn=monotonic)

    def connect(self, **kwargs):
        return self.orch.connect_now(["Room A", "Room B"], "12345@example.org",
                                     background=False, **kwargs)

    def row(self, sid, name="Room A"):
        return next(r for r in self.db.calls.session_legs(sid)
                    if r["device_name"] == name)

    def drop_and_recover(self, sid):
        self.codec.set("Room A", connects=False)
        original = self.codec.dial

        def answer(dev, destination, **kwargs):
            self.codec.set(dev.name)
            return original(dev, destination, **kwargs)

        with mock.patch.object(self.codec, "dial", side_effect=answer):
            result = self.orch.monitor_session(sid, background=False)
        self.assertEqual(result["recovered"], ["Room A"])
        self.assertEqual(self.row(sid)["state"], LEG_CONNECTED)

    def test_two_recovered_drops_survive_restart_redial_drop_and_teardown(self):
        sid = self.connect()
        self.assertEqual(self.row(sid)["drop_count"], 0)
        self.drop_and_recover(sid)
        self.assertEqual(self.row(sid)["drop_count"], 1)
        self.orch.redial_leg(sid, "Room A", background=False)
        self.assertEqual(self.row(sid)["redials"], 1)
        self.assertEqual(self.row(sid)["drop_count"], 1)

        # Reopen SQLite too, so this cannot pass on in-memory state alone.
        self.db.close()
        self.db = DB(self.path)
        self.orch.db = self.db
        self.orch = restart_orchestrator(self.orch)
        self.orch.restore_sessions()
        self.drop_and_recover(sid)
        self.assertEqual(self.row(sid)["drop_count"], 2)
        snap = next(s for s in self.orch.sessions_snapshot() if s["id"] == sid)
        self.assertEqual(snap["legs"][0]["drop_count"], 2)

        self.orch.disconnect_leg(sid, "Room A", background=False)
        self.orch.teardown(sid)
        self.assertEqual(self.row(sid)["drop_count"], 2)
        self.assertEqual(self.row(sid, "Room B")["drop_count"], 0)
        self.assertEqual(self.row(sid)["state"], LEG_DISCONNECTED)

    def test_repeated_failed_retries_count_one_drop(self):
        sid = self.connect()
        self.codec.set("Room A", connects=False)
        for _ in range(5):
            self.orch.monitor_session(sid, background=False)
            self.orch.sleep(FAILED_LEG_RETRY_SEC + 1)
        self.assertGreater(self.row(sid)["redials"], 1)
        self.assertEqual(self.row(sid)["drop_count"], 1)

    def test_never_joined_retry_is_not_a_drop(self):
        self.codec.set("Room A", dial_ok=False, connects=False)
        sid = self.connect()
        self.codec.set("Room A")
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(self.row(sid)["state"], LEG_CONNECTED)
        self.assertIn(NOTE_RECOVERED, self.row(sid)["note"])
        self.assertEqual(self.row(sid)["drop_count"], 0)

    def test_manual_redial_and_drop_do_not_count_as_observed_drops(self):
        sid = self.connect()
        self.orch.redial_leg(sid, "Room A", background=False)
        self.orch.disconnect_leg(sid, "Room A", background=False)
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(self.row(sid)["drop_count"], 0)

    def test_unreadable_status_or_held_call_is_not_a_drop(self):
        sid = self.connect()
        with mock.patch.object(self.codec, "fetch_status_xml",
                               side_effect=TimeoutError("test timeout")):
            self.orch.monitor_session(sid, background=False)
        with mock.patch.object(self.codec, "fetch_status_xml",
                               return_value=(b"<not-closed", "https", 1)):
            self.orch.monitor_session(sid, background=False)
        before = len(self.codec.dialed)
        with mock.patch.object(self.codec, "fetch_status_xml",
                               return_value=(b"<html/>", "https", 1)):
            self.orch.monitor_session(sid, background=False)
        self.assertEqual(len(self.codec.dialed), before)
        self.assertEqual(self.row(sid)["state"], LEG_CONNECTED)
        held = CONNECTED_XML.format(dest="12345@example.org").replace(
            "<Status>Connected</Status>", "<Status>OnHold</Status>").encode()
        with mock.patch.object(self.codec, "fetch_status_xml",
                               return_value=(held, "https", 1)):
            self.orch.monitor_session(sid, background=False)
        self.assertEqual(self.row(sid)["drop_count"], 0)

    def test_auto_reconnect_off_and_near_bell_departures_still_count(self):
        for options, monitor_options in (({"auto_reconnect": False}, {}),
                                          ({}, {"ends_in_sec": 299})):
            with self.subTest(options=options):
                sid = self.connect(**options)
                self.codec.set("Room A", connects=False)
                self.orch.monitor_session(sid, background=False, **monitor_options)
                self.orch.monitor_session(sid, background=False, **monitor_options)
                self.assertEqual(self.row(sid)["drop_count"], 1)
                self.assertEqual(self.row(sid)["redials"], 0)
                self.assertTrue(self.row(sid)["dropped_by_operator"])
                self.codec.set("Room A")

    def test_pexip_room_loss_counts_once_and_unavailable_node_counts_nothing(self):
        pexip = FakePexip()
        self.orch.pexip = pexip
        sid = self.connect(dial_direction="pexip")
        with mock.patch.object(pexip, "get_participant", side_effect=TimeoutError), \
                mock.patch.object(self.codec, "fetch_status_xml", side_effect=TimeoutError):
            self.orch.monitor_session(sid, background=False)
        self.assertEqual(self.row(sid)["drop_count"], 0)
        pexip.sees = False
        self.orch.monitor_session(sid, background=False)
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(self.row(sid)["drop_count"], 1)

    def test_external_site_has_its_own_counter_but_is_not_a_room_report(self):
        pexip = FakePexip()
        pexip.external_present = True
        self.orch.pexip = pexip
        sid = self.connect(external_sites=[
            {"site": "College", "destination": "12345678901@zoomcrc.com"}])
        pexip.external_present = False
        self.orch.monitor_session(sid, background=False)
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(self.row(sid, "College")["drop_count"], 1)
        rows = self.db.calls.legs_in_range("2000-01-01", "2100-01-01")
        self.assertEqual({r["device_name"] for r in rows}, {"Room A", "Room B"})
        self.assertTrue(all(r["drop_count"] == 0 for r in rows))

    def test_legacy_note_lower_bound_survives_restart_before_the_next_drop(self):
        sid = self.connect()
        self.db.calls.update_leg(sid, "Room A", drop_count=None, note=NOTE_DROPPED)
        self.orch = restart_orchestrator(self.orch)
        self.orch.restore_sessions()
        self.assertEqual(self.row(sid)["drop_count"], 1)
        self.assertNotIn(NOTE_DROPPED, self.row(sid)["note"])
        self.drop_and_recover(sid)
        self.assertEqual(self.row(sid)["drop_count"], 2)

    def test_legacy_unknown_stays_unknown_until_a_new_observed_drop(self):
        sid = self.connect()
        self.db.calls.update_leg(sid, "Room A", drop_count=None, note=None)
        self.orch = restart_orchestrator(self.orch)
        self.orch.restore_sessions()
        self.assertIsNone(self.row(sid)["drop_count"])
        self.drop_and_recover(sid)
        self.assertEqual(self.row(sid)["drop_count"], 1)

    def test_legacy_drop_note_survives_manual_action_before_restore(self):
        sid = self.connect()
        leg = self.orch.session(sid).legs[0]
        leg.drop_count, leg.note = None, NOTE_DROPPED
        self.orch._persist_leg(leg)
        self.orch.disconnect_leg(sid, "Room A", background=False)
        self.assertEqual(self.row(sid)["drop_count"], 1)
        self.assertNotIn(NOTE_DROPPED, self.row(sid)["note"])


class DropCountMigrationTests(unittest.TestCase):
    def test_old_rows_remain_unknown_and_fresh_migrated_layouts_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            old = DB(path)
            sid = old.calls.record_session("12345", "2026-01-05T09:00:00", "active")
            old.calls.record_leg(sid, "Room A", "connected")
            old.conn.execute("ALTER TABLE call_legs DROP COLUMN drop_count")
            old.conn.commit()
            before = fingerprint(old.conn)
            old.close()

            migrated = DB(path)
            fresh = DB(Path(tmp) / "fresh.db")
            try:
                self.assertIsNone(migrated.calls.session_legs(sid)[0]["drop_count"])
                migrated.calls.record_leg(sid, "Room B", "pending")
                self.assertEqual(migrated.calls.session_legs(sid)[1]["drop_count"], 0)
                for store in store_classes():
                    store(migrated)
                    store(fresh)
                self.assertNotEqual(before, fingerprint(migrated.conn))
                self.assertEqual(fingerprint(migrated.conn), fingerprint(fresh.conn))
            finally:
                migrated.close()
                fresh.close()
            reopened = DB(path)
            try:
                self.assertIsNone(reopened.calls.session_legs(sid)[0]["drop_count"])
            finally:
                reopened.close()

    def test_recovered_notes_and_redial_attempts_do_not_prove_legacy_drops(self):
        self.assertEqual(recorded_drop_count(None, NOTE_RECOVERED), 0)
        self.assertEqual(recorded_drop_count(None, "re-dial 4"), 0)
        self.assertEqual(recorded_drop_count(None, NOTE_DROPPED), 1)
        self.assertEqual(recorded_drop_count(None, "left near end of class"), 1)
        self.assertEqual(recorded_drop_count(0, NOTE_DROPPED), 0)


class DropCountReportsTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.service.db
        for count, note in ((3, "dropped by operator"), (None, NOTE_DROPPED),
                            (None, NOTE_RECOVERED), (None, None), (0, NOTE_DROPPED)):
            sid = self.db.calls.record_session("12345", "2026-01-05T09:00:00", "disconnected")
            self.db.calls.record_leg(sid, "Room A", "disconnected")
            self.db.calls.update_leg(sid, "Room A", drop_count=count, note=note)

    def test_all_report_projections_count_episodes_and_explain_legacy_history(self):
        result = reports.room_reliability(self.db, self.service.config,
                                          "2026-01-01", "2026-01-31")
        [row] = result["rows"]
        self.assertEqual(row["mid_class_drops"], 4)
        self.assertIn("3 legacy leg(s)", row["drop_count_note"])
        card = reports.room_scorecard(self.db, self.service.config,
                                      to_date="2026-01-31")["Room A"]
        self.assertEqual(card["mid_class_drops"], 4)
        self.assertEqual(card["drop_count_note"], row["drop_count_note"])
        errors = reports.errors_and_failures(self.db, self.service.config,
                                             "2026-01-01", "2026-01-31")
        drop = next(r for r in errors["rows"] if r["cause"] == "mid_class_drops")
        self.assertEqual(drop["count"], 4)
        self.assertEqual(drop["drop_count_note"], row["drop_count_note"])

    def test_json_and_csv_agree_on_counts_and_caveat(self):
        for report in ("room_reliability", "errors_and_failures"):
            with self.subTest(report=report):
                url = f"/api/reports/{report}?from=2026-01-01&to=2026-01-31"
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                rows = response.get_json()["rows"]
                csv_response = self.client.get(url + "&format=csv")
                self.assertEqual(csv_response.status_code, 200)
                exported = list(csv.DictReader(io.StringIO(csv_response.get_data(as_text=True))))
                key = "count" if report == "errors_and_failures" else "mid_class_drops"
                row = next(r for r in rows if r.get("drop_count_note"))
                csv_row = next(r for r in exported if r.get("drop_count_note"))
                self.assertEqual(row[key], 4)
                self.assertEqual(csv_row[key], "4")
                self.assertEqual(csv_row["drop_count_note"], row["drop_count_note"])
                self.assertIn("zero does not prove no drops", csv_row["drop_count_note"])


class DropCountRollbackTests(UpdaterTestCase):
    def test_failed_upgrade_restores_pre_counter_layout_and_rows(self):
        path = self.install / "sentinel_history.db"
        old = DB(path)
        sid = old.calls.record_session("12345", "2026-01-05T09:00:00", "disconnected")
        old.calls.record_leg(sid, "Room A", "disconnected")
        old.conn.execute("ALTER TABLE call_legs DROP COLUMN drop_count")
        old.conn.commit()
        old.close()
        original_layout = db_layout(path)
        updater = Updater(self.request(), self.sys, installer=self.installer)
        original_start = updater._start
        migrated_layouts = []

        def start():
            if not migrated_layouts:
                current = DB(path)
                try:
                    current.calls.update_leg(sid, "Room A", drop_count=7)
                    migrated_layouts.append(fingerprint(current.conn))
                finally:
                    current.close()
            return original_start()

        self.sys.health_fail_versions = {"2.13.0"}
        with mock.patch.object(updater, "_start", side_effect=start):
            journal = updater.run()
        self.assertEqual(journal.state, journal_mod.ROLLED_BACK, journal.data)
        self.assertNotEqual(migrated_layouts[0], original_layout)
        self.assertEqual(db_layout(path), original_layout)
        with closing(sqlite3.connect(path)) as restored:
            self.assertNotIn("drop_count", {r[1] for r in restored.execute(
                "PRAGMA table_info(call_legs)")})
            self.assertEqual(restored.execute(
                "SELECT session_id, device_name, state FROM call_legs").fetchall(),
                [(sid, "Room A", "disconnected")])
