"""A failed bell hangup stays actionable without reviving the ended class."""

import json
import unittest
from datetime import datetime

from fixtures import add_occurrence, authed_app, local_clock, make_config, make_service
from helpers import CallListCodec, FakePexip, TEST_CSRF_TOKEN, fast_clock, restart_orchestrator
from sentinel.constants import SESSION_DISCONNECT_FAILED
from sentinel.reports import _delivery_counts
from sentinel.scheduler import SchedulerThread
from sentinel.stacked import STACKED_NOT_IN_CLASS
from sentinel.status import PollResult
from sentinel.teardown import end_occurrence


class ControlledCodec(CallListCodec):
    def __init__(self):
        super().__init__()
        self.refusing = set()

    def disconnect_call(self, device, call_id=None):
        self.disconnected.append((device.name, call_id))
        if device.name in self.refusing:
            raise OSError("hangup timed out")
        self.calls[device.name] = [
            call for call in self.calls.get(device.name, [])
            if call_id is not None and str(call[0]) != str(call_id)]
        return True


class TeardownRecoveryCase(unittest.TestCase):
    DATE = "2026-01-15"
    DEST = "12345@example.org"

    def setUp(self):
        self.service = make_service(make_config(sip=True, dial_direction="codec"))
        self.db = self.service.db
        self.codec = ControlledCodec()
        self.service.orchestrator.codec = self.codec
        sleep, monotonic = fast_clock()
        self.service.orchestrator.sleep = sleep
        self.service.orchestrator.monotonic = monotonic
        self.orch = self.service.orchestrator
        series = self.db.schedule.insert_series(
            "Recovery class", self.DEST, "09:00", "10:00", "3",
            self.DATE, self.DATE, json.dumps(["Room A", "Room B"]))
        add_occurrence(self.db, series, self.DATE)
        self.occ_id = self.db.schedule.get_occurrences(self.DATE, self.DATE)[0]["occurrence_id"]

    def tearDown(self):
        self.db.close()

    def _connect(self):
        sid = self.orch.connect_now(
            ["Room A", "Room B"], self.DEST,
            occurrence_id=self.occ_id, background=False)
        self.db.schedule.update_occurrence_status(self.occ_id, "active", session_id=sid)
        return sid

    def _detail(self):
        return self.db.calls.occurrence_detail(self.occ_id)

    def _end(self):
        return end_occurrence(self.db, self.orch, self._detail(),
                              alert_fn=self.service.alerter.notify)

    def _restart(self):
        self.orch = restart_orchestrator(self.orch)
        self.service.orchestrator = self.orch
        return self.orch.restore_sessions()

    def _failed_end(self):
        sid = self._connect()
        self.codec.refusing.add("Room A")
        self.assertEqual(self._end(), [("Room A", "disconnect failed: hangup timed out")])
        return sid

class TeardownRecoveryTests(TeardownRecoveryCase):
    def test_failed_hangup_survives_repeated_restarts_as_cleanup_only(self):
        sid = self._failed_end()
        before = self._detail()
        self.assertIsNotNone(before["ended_at"])
        self.assertIsNone(before["session"]["ended_at"])
        self.assertEqual(before["session"]["state"], SESSION_DISCONNECT_FAILED)
        self.assertEqual([leg["state"] for leg in before["legs"]],
                         ["connected", "disconnected"])
        for _ in range(3):
            self.assertEqual(self._restart(), [sid])
            self.assertTrue(self.orch.session(sid).closing)
            self.assertEqual(self.orch.live_class_states(), [])
            self.assertEqual(self.orch.live_session_rooms(), set())
            self.assertEqual(self.orch.adhoc_session_ids(), [])
            self.orch.monitor_session(sid, background=False)
            self.orch.redial_leg(sid, "Room A", background=False)
            self.assertEqual(self._detail()["legs"], before["legs"])
        self.assertEqual(len(self.codec.dialed), 2)
        self.assertEqual(self.orch.sessions_snapshot()[0]["state"], "disconnect_failed")

    def test_failed_ended_class_does_not_silence_stacked_call_notice(self):
        self._failed_end()
        self._restart()
        device = next(d for d in self.service.config.devices if d.name == "Room A")
        parsed = {"calls": [
            {"call_id": "1", "remote": self.DEST, "status": "Connected"},
            {"call_id": "2", "remote": "67890@example.org", "status": "OnHold"}],
            "sip_registered": True, "diagnostics_warning": False}
        self.service.process_result(PollResult(device=device, reachable=True, parsed=parsed))
        notices = self.db.alerts.active_alerts()
        self.assertTrue(any(row["title"] == STACKED_NOT_IN_CLASS for row in notices))
        self.assertTrue(any(row["title"] == "Auto-Disconnect Failed" for row in notices))

    def test_old_active_row_for_an_ended_occurrence_is_restored_as_cleanup(self):
        sid = self._failed_end()
        self.db.calls.update_session_state(sid, "active")  # before this fix
        before = self._detail()["legs"]
        self._restart()
        self.assertEqual(self.orch.session_state(sid), "disconnect_failed")
        self.assertEqual(self.orch.live_session_rooms(), set())
        self.assertEqual(self._detail()["legs"], before)

    def test_retry_closes_only_unconfirmed_leg_and_persists_success(self):
        sid = self._failed_end()
        self._restart()
        self.codec.refusing.clear()
        self.codec.disconnected.clear()
        pexip = FakePexip()
        self.orch.pexip = pexip
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [("Room A", "1")])
        self.assertEqual(pexip.conference_disconnects, [])
        detail = self._detail()
        self.assertEqual(detail["session"]["state"], "disconnected")
        self.assertIsNotNone(detail["session"]["ended_at"])
        self.assertTrue(all(leg["state"] == "disconnected" for leg in detail["legs"]))
        self.assertEqual(self._restart(), [])

    def test_retry_that_still_fails_never_uses_disconnect_all(self):
        sid = self._failed_end()
        self._restart()
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(sid),
                         [("Room A", "disconnect failed: hangup timed out")])
        self.assertEqual(self.codec.disconnected, [("Room A", "1")])
        self.assertEqual(self._detail()["session"]["state"], "disconnect_failed")
        self.assertIsNone(self._detail()["session"]["ended_at"])

    def test_retry_confirms_absent_call_without_sending_a_hangup(self):
        sid = self._failed_end()
        self.codec.calls["Room A"] = []  # timeout after the original hangup worked
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self._restart(), [])

    def test_retry_leaves_reused_call_id_on_another_destination_alone(self):
        # Another destination is another user part: the connect check
        # matches on the user part alone, so the hangup check does too
        # (2.17.2); a host difference alone is the same call.
        sid = self._failed_end()
        self.codec.calls["Room A"] = [("1", "67890@another.example.org", "Connected")]
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.codec.calls["Room A"][0][1], "67890@another.example.org")

    def test_retry_hangs_up_its_call_reported_on_another_host(self):
        sid = self._failed_end()
        self.codec.calls["Room A"] = [("1", "12345@mcu1.example.org", "Connected")]
        self.codec.refusing.clear()
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [("Room A", "1")])

    def test_unreadable_room_is_not_confirmation_of_disconnection(self):
        sid = self._failed_end()
        self.codec.unreachable.add("Room A")
        self.codec.disconnected.clear()
        failures = self.orch.teardown(sid)
        self.assertIn("codec unreachable", failures[0][1])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self._detail()["legs"][0]["state"], "connected")
        self.assertIsNone(self._detail()["session"]["ended_at"])

    def test_bad_status_documents_do_not_confirm_disconnection(self):
        sid = self._failed_end()
        documents = [b"<Status", b"<html/>", b"<Command/>",
                     b'<Status><Call item="1"><Status>Connected</Status></Call></Status>',
                     b'<Status><Call item="1"><RemoteNumber/></Call></Status>']
        for document in documents:
            with self.subTest(document=document):
                self.codec.fetch_status_xml = lambda dev, xml=document: (xml, "https", 1)
                self.assertTrue(self.orch.teardown(sid))
                self.assertEqual(self._detail()["session"]["state"], "disconnect_failed")
                self.assertEqual(self._detail()["legs"][0]["state"], "connected")

    def test_retry_cannot_hang_up_a_new_owner_with_the_same_call_id_and_destination(self):
        sid = self._failed_end()
        newer = self.orch.connect_now(["Room A"], self.DEST, background=False)
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.orch.session_state(newer), "active")
        self.assertEqual(self.codec.calls["Room A"], [("1", self.DEST, "Connected")])

    def test_missing_device_after_restart_stays_unconfirmed(self):
        sid = self._failed_end()
        self.service.config.devices = [d for d in self.service.config.devices if d.name != "Room A"]
        self.orch._restore_session(self.db.calls.session_detail(sid))
        failures = self.orch.teardown(sid)
        self.assertIn("no longer configured", failures[0][1])
        self.assertEqual(self._detail()["session"]["state"], "disconnect_failed")

    def test_retry_leaves_a_failed_newer_sessions_owned_call_alone(self):
        sid = self._failed_end()
        newer = self.orch.connect_now(["Room A"], self.DEST, background=False,
                                      occurrence_id=self.occ_id + 1)
        self.orch._set_session_state(self.orch.session(newer), "failed")
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.orch.session_state(newer), "failed")

    def test_persisted_fallback_writes_success_and_keeps_unconfirmed_leg(self):
        sid = self._connect()
        self.codec.refusing.add("Room A")
        self.orch = restart_orchestrator(self.orch)  # deliberately not restored
        self.service.orchestrator = self.orch
        self.codec.disconnected.clear()
        self.assertEqual(self._end(), [("Room A", "disconnect failed: hangup timed out")])
        self.assertEqual(self.codec.disconnected, [("Room A", "1"), ("Room B", "1")])
        self.assertEqual([leg["state"] for leg in self._detail()["legs"]],
                         ["connected", "disconnected"])
        self.assertEqual(self._restart(), [sid])
        self.assertEqual(self.orch.live_class_states(), [])

    def test_persisted_fallback_never_hangs_up_another_class_on_the_same_alias(self):
        self._connect()
        pexip = FakePexip()
        self.orch.pexip = pexip
        self.orch = restart_orchestrator(self.orch)
        self.codec.calls["Room A"] = [("9", self.DEST, "Connected")]
        self.codec.disconnected.clear()
        self.assertEqual(self._end(), [])
        self.assertEqual(self.codec.disconnected, [("Room B", "1")])
        self.assertEqual(pexip.conference_disconnects, [])
        self.assertEqual(self._detail()["session"]["state"], "disconnected")

    def test_terminal_session_is_not_reinserted_during_restore(self):
        sid = self._connect()
        for room in ("Room A", "Room B"):
            self.db.calls.update_leg(sid, room, state="disconnected", dropped_by_operator=True)
        self.assertEqual(self._restart(), [])
        self.assertEqual(self.orch.sessions_snapshot(), [])
        self.assertEqual(self._detail()["session"]["state"], "disconnected")

    def test_failed_leg_with_unconfirmed_call_id_is_not_marked_ended(self):
        sid = self._connect()
        self.codec.refusing.add("Room A")
        leg = self.orch.session(sid).legs[0]
        self.orch._set_leg(leg, "failed")
        self.assertTrue(self._end())
        self.assertEqual(self._detail()["session"]["state"], "disconnect_failed")
        self.assertIsNone(self._detail()["session"]["ended_at"])
        self.assertEqual(self._restart(), [sid])
        self.assertTrue(self.orch.teardown(sid))

    def test_operator_end_before_next_tick_keeps_recovered_class_successful_not_clean(self):
        self._connect()
        self.db.schedule.update_occurrence_status(self.occ_id, "failed")
        client = authed_app(self.service)
        response = client.post(f"/api/board/occurrences/{self.occ_id}/end",
                               headers={"X-CSRF-Token": TEST_CSRF_TOKEN})
        self.assertEqual(response.status_code, 200)
        detail = self._detail()
        self.assertEqual(detail["status"], "degraded")
        self.assertIsNotNone(detail["ended_at"])
        counts = _delivery_counts([detail])
        self.assertEqual((counts["success_rate"], counts["clean_rate"]), (100.0, 0.0))

    def test_stale_sweep_after_restart_keeps_recovered_class_successful(self):
        self._connect()
        self.db.schedule.update_occurrence_status(self.occ_id, "failed")
        self._restart()
        sched = SchedulerThread(self.db, self.orch, lambda msg: None,
                                now_fn=local_clock(lambda: datetime(2026, 1, 16, 8, 0)))
        sched.tick()
        detail = self._detail()
        self.assertEqual(detail["status"], "degraded")
        self.assertIsNotNone(detail["ended_at"])

    def test_still_failed_class_keeps_its_failure_when_ended(self):
        sid = self._connect()
        for leg in self.orch.session(sid).legs:
            self.orch._set_leg(leg, "failed")
        self.orch._set_session_state(self.orch.session(sid), "failed")
        self.db.schedule.update_occurrence_status(self.occ_id, "failed")
        self._end()
        self.assertEqual(self._detail()["status"], "failed")

    def test_already_ended_failure_is_not_regraded(self):
        self._connect()
        self.db.schedule.update_occurrence_status(
            self.occ_id, "failed", ended_at="2026-01-15T10:00:00")
        self._end()
        self.assertEqual(self._detail()["status"], "failed")


class ExternalTeardownRecoveryTests(TeardownRecoveryCase):
    def _external(self):
        pexip = FakePexip()
        pexip.external_present = True
        self.orch.pexip = pexip
        sid = self.orch.connect_now(
            [], self.DEST, occurrence_id=self.occ_id, background=False,
            external_sites=[{"site": "Partner", "destination": "partner@example.org"}])
        self.db.schedule.update_occurrence_status(self.occ_id, "active", session_id=sid)
        return sid, pexip

    def test_failed_conference_keeps_external_leg_and_targeted_retry(self):
        sid, pexip = self._external()

        def fail_conference(name):
            pexip.conference_disconnects.append(name)
            raise OSError("Pexip timed out")

        pexip.disconnect_conference = fail_conference
        failures = self._end()
        self.assertEqual(failures, [("pexip", "conference disconnect failed: Pexip timed out")])
        leg = self._detail()["legs"][0]
        self.assertEqual(leg["state"], "connected")
        self.assertIsNone(leg["disconnected_at"])
        self.assertEqual(self._restart(), [sid])
        self.assertEqual(self.orch.session_state(sid), "disconnect_failed")
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(pexip.participant_disconnects, [leg["pexip_participant_id"]])
        self.assertEqual(pexip.conference_disconnects, ["12345"])
        self.assertEqual(self._detail()["session"]["state"], "disconnected")

    def test_persisted_external_cleanup_targets_its_participant_only(self):
        sid, pexip = self._external()
        leg = self._detail()["legs"][0]
        self.orch = restart_orchestrator(self.orch)
        self.assertEqual(self._end(), [])
        self.assertEqual(pexip.conference_disconnects, [])
        self.assertEqual(pexip.participant_disconnects, [leg["pexip_participant_id"]])
        self.assertFalse(self.orch.has_session(sid))

    def test_absent_external_participant_is_confirmed_without_hangup(self):
        sid, pexip = self._external()
        self.db.calls.update_session_state(sid, "disconnect_failed")
        pexip.external_present = False
        self._restart()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(pexip.participant_disconnects, [])
        self.assertEqual(pexip.conference_disconnects, [])

    def test_unreadable_external_participant_stays_unconfirmed(self):
        sid, pexip = self._external()
        self.db.calls.update_session_state(sid, "disconnect_failed")
        self._restart()

        def unreadable(participant_id):
            raise OSError("Pexip read timed out")

        pexip.get_participant = unreadable
        failures = self.orch.teardown(sid)
        self.assertIn("Pexip read timed out", failures[0][1])
        self.assertEqual(pexip.participant_disconnects, [])
        self.assertEqual(pexip.conference_disconnects, [])
        self.assertEqual(self._detail()["legs"][0]["state"], "connected")
        self.assertIsNone(self._detail()["session"]["ended_at"])
