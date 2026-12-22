"""A dial response arriving after End retains its exact cleanup identity."""

import json
import contextlib
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fixtures import add_occurrence, make_config, make_service
from helpers import CallListCodec, FakePexip, fast_clock, restart_orchestrator
from sentinel.db import DB
from sentinel.constants import STATUS_IN_CALL
from sentinel.teardown import end_occurrence


class LateCallCleanupTests(unittest.TestCase):
    DEST = "class@example.org"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = Path(temporary.name) / "calls.sqlite"
        self.service = make_service(make_config(sip=True, auto_answer=True,
                                                dial_direction="codec"), db=DB(self.db_path))
        self.db = self.service.db
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.pexip = FakePexip()
        self.orch.codec = self.codec
        self.orch.pexip = self.pexip
        self.orch.sleep, self.orch.monotonic = fast_clock()
        series = self.db.schedule.insert_series(
            "Class", self.DEST, "09:00", "10:00", "3", "2026-01-15", "2026-01-15",
            json.dumps(["Room A"]))
        add_occurrence(self.db, series, "2026-01-15")
        self.occ_id = self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["occurrence_id"]
        self.addCleanup(lambda: self.db.close())
        self.addCleanup(self.orch.join_workers)

    def late_call(self, direction="codec", *, after_end=None):
        entered, release = threading.Event(), threading.Event()
        target = self.codec if direction == "codec" else self.pexip
        method = "dial" if direction == "codec" else "dial_out"
        original = getattr(target, method)

        def blocked(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release dial response")
            return result

        with patch.object(target, method, side_effect=blocked):
            sid = self.orch.connect_now(
                [] if direction == "external" else ["Room A"], self.DEST,
                occurrence_id=self.occ_id,
                dial_direction="codec" if direction == "codec" else "pexip",
                external_sites=([{"site": "College", "destination": "college@example.org"}]
                                if direction == "external" else None))
            self.db.schedule.update_occurrence_status(self.occ_id, "active", session_id=sid)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(end_occurrence(
                    self.db, self.orch, self.db.calls.occurrence_detail(self.occ_id)), [])
                self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnected")
                if after_end:
                    after_end()
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        return sid

    def test_failed_late_codec_hangup_survives_restart_as_cleanup_only(self):
        with patch.object(self.codec, "disconnect_call", side_effect=OSError("hangup unavailable")):
            sid = self.late_call()
        saved = self.db.calls.session_detail(sid)
        self.assertEqual(saved["state"], "disconnect_failed")
        self.assertIsNone(saved["ended_at"])
        self.assertIsNotNone(self.db.calls.occurrence_detail(self.occ_id)["ended_at"])
        self.assertEqual(saved["legs"][0]["codec_call_id"], "1")
        self.assertIn("hangup unavailable", saved["legs"][0]["last_error"])
        self.assertEqual(self.orch.live_class_states(), [])
        self.assertTrue(self.orch.session(sid).closing)
        self.db.close()
        self.db = DB(self.db_path)
        self.orch.db = self.db
        self.orch.alerter.db = self.db
        self.orch = restart_orchestrator(self.orch)
        self.assertEqual(self.orch.restore_sessions(), [sid])
        self.assertTrue(self.orch.session(sid).closing)
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [("Room A", "1")])
        self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnected")
        self.assertTrue(any(a["title"] == "Auto-Disconnect Failed"
                            for a in self.db.alerts.active_alerts()))

    def test_confirmed_late_cleanup_persists_aware_utc_disconnection(self):
        sid = self.late_call()
        saved = self.db.calls.session_detail(sid)
        self.assertEqual(saved["state"], "disconnected")
        stamp = saved["legs"][0]["disconnected_at"]
        self.assertIsNotNone(stamp)
        self.assertEqual(datetime.fromisoformat(stamp).utcoffset(), timedelta(0))

    def test_failed_late_pexip_hangup_preserves_participant_and_does_not_end_alias_again(self):
        with patch.object(self.pexip, "disconnect_participant", side_effect=OSError("node unavailable")):
            sid = self.late_call("pexip")
        saved = self.db.calls.session_detail(sid)
        self.assertEqual(saved["state"], "disconnect_failed")
        self.assertEqual(saved["legs"][0]["pexip_participant_id"], "pex-dialout-1")
        self.assertEqual(self.pexip.conference_disconnects, ["class"])
        self.orch = restart_orchestrator(self.orch)
        self.assertEqual(self.orch.restore_sessions(), [sid])
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.pexip.participant_disconnects, ["pex-dialout-1"])
        self.assertEqual(self.pexip.conference_disconnects, ["class"])

    def _next_owner_race(self, *, hold_disconnect):
        old_entered, old_release = threading.Event(), threading.Event()
        new_entered, new_release = threading.Event(), threading.Event()
        hangup_entered, hangup_release = threading.Event(), threading.Event()
        new_queued, cleaned = threading.Event(), threading.Event()
        original_dial = self.codec.dial
        original_disconnect = self.codec.disconnect_call
        original_lease = self.orch._room_command
        original_cleanup = self.orch._clean_late_call
        calls, order, timeouts = [], [], []

        def wait(event, label):
            if not event.wait(5):
                timeouts.append(label)
                raise AssertionError(f"test did not release {label}")

        def dial(*args, **kwargs):
            result = original_dial(*args, **kwargs)
            calls.append(result)
            if len(calls) == 1:
                old_entered.set()
                wait(old_release, "old response")
            else:
                order.append("new dial")
                new_entered.set()
                wait(new_release, "new response")
            return result

        def disconnect(*args, **kwargs):
            if hold_disconnect:
                hangup_entered.set()
                wait(hangup_release, "old hangup dispatch")
            order.append("old hangup")
            return original_disconnect(*args, **kwargs)

        @contextlib.contextmanager
        def lease(name, *, wait=True):
            if wait and ((old_entered.is_set() and not old_release.is_set())
                         or (hangup_entered.is_set() and not hangup_release.is_set())):
                new_queued.set()
            with original_lease(name, wait=wait):
                yield

        def cleanup(*args):
            try:
                return original_cleanup(*args)
            finally:
                cleaned.set()

        with patch.object(self.codec, "dial", side_effect=dial), \
                patch.object(self.codec, "disconnect_call", side_effect=disconnect), \
                patch.object(self.orch, "_room_command", side_effect=lease), \
                patch.object(self.orch, "_clean_late_call", side_effect=cleanup):
            old = self.orch.connect_now(["Room A"], self.DEST, occurrence_id=self.occ_id)
            try:
                self.assertTrue(old_entered.wait(5))
                self.assertEqual(self.orch.teardown(old), [])
                if hold_disconnect:
                    old_release.set()
                    self.assertTrue(hangup_entered.wait(5))
                    new_release.set()
                    with self.assertRaisesRegex(ValueError, "cleanup is in progress"):
                        self.orch.connect_now(["Room A"], self.DEST)
                    hangup_release.set()
                    self.assertTrue(cleaned.wait(5))
                newer = self.orch.connect_now(["Room A"], self.DEST)
                if not hold_disconnect:
                    self.assertTrue(new_queued.wait(5))
                    self.assertFalse(new_entered.is_set())
                    self.assertIsNone(self.orch.session(newer).legs[0].codec_call_id)
                    with self.assertRaisesRegex(ValueError, "start is still in progress"):
                        self.orch.redial_leg(newer, "Room A", background=False)
                old_release.set()
                if hold_disconnect:
                    hangup_release.set()
                self.assertTrue(new_entered.wait(5))
                self.assertTrue(cleaned.wait(5))
                if not hold_disconnect:
                    self.assertEqual(self.orch.session_state(old), "disconnect_failed")
                    self.assertEqual(self.codec.disconnected, [])
            finally:
                old_release.set()
                new_release.set()
                hangup_release.set()
                self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(timeouts, [])
        self.assertEqual(self.orch.session_state(newer), "active")
        if hold_disconnect:
            self.assertEqual(order, ["old hangup", "new dial"])
            self.assertEqual(self.codec.disconnected, [("Room A", "1")])
        else:
            self.assertEqual(self.orch.teardown(old), [])
            self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.db.calls.session_detail(old)["state"], "disconnected")

    def test_late_response_retains_cleanup_while_the_next_owners_id_is_pending(self):
        self._next_owner_race(hold_disconnect=False)

    def test_next_dial_waits_until_checked_old_hangup_dispatch_finishes(self):
        self._next_owner_race(hold_disconnect=True)

    def test_pending_newer_owner_remains_protected_after_restart(self):
        with patch.object(self.codec, "disconnect_call", side_effect=OSError("unavailable")):
            old = self.late_call()
        newer = self.db.calls.record_session(self.DEST, "2026-01-15T09:00:00", "connecting",
                                             occurrence_id=self.occ_id + 1)
        self.db.calls.record_leg(newer, "Room A", "dialing")
        self.orch = restart_orchestrator(self.orch)
        self.orch.restore_sessions()
        self.assertTrue(self.orch.teardown(old))
        self.assertEqual(self.orch.session_state(old), "disconnect_failed")
        self.assertEqual(self.codec.disconnected, [])

    def test_failed_verification_returning_after_end_does_not_blindly_hang_up_next_class(self):
        entered, release = threading.Event(), threading.Event()
        original = self.codec.fetch_status_xml

        def first_read(device):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError("test did not release verification")
                return b"<Status/>", "https", 1
            return original(device)

        with patch.object(self.codec, "fetch_status_xml", side_effect=first_read):
            old = self.orch.connect_now(["Room A"], self.DEST, occurrence_id=self.occ_id)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.orch.teardown(old), [])
                self.codec.disconnected.clear()
                newer = self.orch.connect_now(["Room A"], self.DEST, background=False)
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.orch.session_state(newer), "active")
        self.assertEqual(self.db.calls.session_detail(old)["state"], "disconnected")

    def _failed_verification_dispatch_race(self, *, redial):
        entered, release = threading.Event(), threading.Event()
        ending, ended, queued = threading.Event(), threading.Event(), threading.Event()
        original_disconnect = self.codec.disconnect_call
        original_lease = self.orch._room_command
        original_begin = self.orch._begin_teardown
        timeouts, outcomes = [], []

        def disconnect(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    timeouts.append("failed verification dispatch")
                    raise AssertionError("test did not release failed verification dispatch")
            return original_disconnect(*args, **kwargs)

        @contextlib.contextmanager
        def lease(name, *, wait=True):
            if wait and entered.is_set() and not release.is_set():
                queued.set()
            with original_lease(name, wait=wait):
                yield

        def begin(sid):
            result = original_begin(sid)
            ending.set()
            return result

        def end(sid):
            outcomes.append(self.orch.teardown(sid))
            ended.set()

        if redial:
            old = self.orch.connect_now(["Room A"], self.DEST,
                                        occurrence_id=self.occ_id, background=False)
            self.orch._set_leg(self.orch.session(old).legs[0], "failed")
        with patch.object(self.orch, "_verify_leg",
                          side_effect=lambda session, *_: session.occurrence_id != self.occ_id), \
                patch.object(self.codec, "disconnect_call", side_effect=disconnect), \
                patch.object(self.orch, "_room_command", side_effect=lease), \
                patch.object(self.orch, "_begin_teardown", side_effect=begin):
            if redial:
                self.orch.redial_leg(old, "Room A")
            else:
                old = self.orch.connect_now(["Room A"], self.DEST,
                                            occurrence_id=self.occ_id)
            teardown = threading.Thread(target=end, args=(old,))
            try:
                self.assertTrue(entered.wait(5))
                teardown.start()
                self.assertTrue(ending.wait(5))
                self.assertFalse(ended.is_set())
                with self.assertRaisesRegex(ValueError, "cleanup is in progress"):
                    self.orch.connect_now(["Room A"], self.DEST)
            finally:
                release.set()
                teardown.join(5)
                self.assertFalse(teardown.is_alive())
                self.assertTrue(self.orch.join_workers(5))
            newer = self.orch.connect_now(["Room A"], self.DEST, background=False)
        self.assertEqual(timeouts, [])
        # End may need an owned retry while the next room command is in
        # flight; neither path may dispatch against the new call.
        if outcomes[0]:
            self.assertEqual(self.orch.teardown(old), [])
        self.assertEqual(self.codec.disconnected, [("Room A", "1")])
        self.assertEqual(self.orch.session_state(newer), "active")

    def test_failed_initial_verification_serializes_cleanup_with_end_and_next_dial(self):
        self._failed_verification_dispatch_race(redial=False)

    def test_failed_redial_verification_serializes_cleanup_with_end_and_next_dial(self):
        self._failed_verification_dispatch_race(redial=True)

    def test_failed_unverified_cleanup_retains_id_without_another_dial(self):
        with patch.object(self.orch, "_verify_leg", return_value=False), \
                patch.object(self.codec, "disconnect_call", side_effect=OSError("unavailable")):
            sid = self.orch.connect_now(["Room A"], self.DEST,
                                        occurrence_id=self.occ_id, background=False)
        saved = self.db.calls.session_detail(sid)["legs"][0]
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(saved["codec_call_id"], "1")
        self.assertIn("cleanup failed: unavailable", saved["last_error"])

    def test_failed_late_external_dial_retains_its_exact_participant(self):
        with patch.object(self.pexip, "disconnect_participant", side_effect=OSError("node unavailable")):
            sid = self.late_call("external")
        saved = self.db.calls.session_detail(sid)
        self.assertEqual(saved["state"], "disconnect_failed")
        self.assertEqual(saved["legs"][0]["pexip_participant_id"], "pex-dialout-1")
        self.assertEqual(saved["legs"][0]["external_destination"], "college@example.org")
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.pexip.participant_disconnects, ["pex-dialout-1"])
        self.assertEqual(self.pexip.conference_disconnects, ["class"])

    def test_late_cleanup_never_uses_disconnect_all_without_a_returned_call_id(self):
        original = self.codec.dial

        def unidentified(*args, **kwargs):
            original(*args, **kwargs)
            return {}

        with patch.object(self.codec, "dial", side_effect=unidentified):
            sid = self.late_call()
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnect_failed")
        self.assertTrue(self.orch.teardown(sid))
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnect_failed")
        devices = self.service.config.devices
        self.service.config.devices = []
        self.assertTrue(self.orch.teardown(sid))
        self.service.config.devices = devices
        self.assertTrue(self.orch.teardown(sid))

    def test_cleanup_identity_and_session_reopen_roll_back_together(self):
        sid = self.orch.connect_now(["Room A"], self.DEST, background=False)
        self.orch.teardown(sid)
        before = self.db.calls.session_detail(sid)
        self.db.conn.execute("""
            CREATE TEMP TRIGGER refuse_cleanup_state BEFORE UPDATE ON call_sessions
            WHEN NEW.state = 'disconnect_failed'
            BEGIN SELECT RAISE(ABORT, 'cleanup state write failed'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "cleanup state write failed"):
            self.db.calls.retain_cleanup_leg(sid, "Room A", codec_call_id="late-id",
                                            state="failed")
        self.assertEqual(self.db.calls.session_detail(sid), before)

    def test_late_call_on_a_removed_room_cleans_using_captured_settings(self):
        def remove_room():
            self.service.config.devices = []

        sid = self.late_call(after_end=remove_room)
        self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnected")
        self.assertEqual(self.codec.disconnected, [("Room A", "1")])

    def test_an_adoption_finishing_after_end_does_not_claim_or_hang_up_a_call_we_did_not_place(self):
        self.orch.pexip = None
        self.service._latest = {"Room A": {"status": STATUS_IN_CALL}}
        self.codec.calls["Room A"] = [("existing", self.DEST, "Connected")]
        entered, release = threading.Event(), threading.Event()
        original = self.codec.fetch_status_xml

        def blocked(device):
            status = original(device)
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release adoption")
            return status

        with patch.object(self.codec, "fetch_status_xml", side_effect=blocked):
            sid = self.orch.connect_now(["Room A"], self.DEST)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.orch.teardown(sid), [])
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(self.codec.dialed, [])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnected")
