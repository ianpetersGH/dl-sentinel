"""Room-pair transitions use one dial and retain two exact call owners."""

import copy
from contextlib import closing
import json
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

from fixtures import add_occurrence, authed_app, make_config, make_service
from helpers import FakePexip, SignallingLock, TEST_API_TOKEN, TEST_CSRF_TOKEN, fast_clock, restart_orchestrator
from sentinel.config import ConfigError, FallbackConfig, FallbackRoute, _load_fallback
from sentinel.call_origin import capture_origin
from sentinel.db import DB
from sentinel.fallback import RoomPairFallback, peer_matches, readiness
from sentinel.fallback import _observed_leg
from sentinel.teardown import end_occurrence


class PairCodec:
    def __init__(self, devices):
        self.devices = {dev.name: dev for dev in devices}
        self.calls = {}
        self.dialed, self.disconnected = [], []
        self.refuse = False
        self.answer = True

    def dial(self, device, number, protocol="Sip"):
        self.dialed.append((device.name, number))
        peer = next((dev for dev in self.devices.values() if number in (dev.sip_uri, dev.ip)), None)
        self.calls[device.name] = [("11" if peer else "1", number, "Outgoing")]
        if peer and self.answer:
            identity = device.ip if number == peer.ip else device.sip_uri
            self.calls[peer.name] = [("22", identity, "Incoming")]
        return {"call_id": "11" if peer else "1"}

    def fetch_status_xml(self, device):
        calls = "".join(f'<Call item="{call_id}"><RemoteNumber>{escape(remote)}</RemoteNumber>'
                        f'<Direction>{direction}</Direction><Status>Connected</Status></Call>'
                        for call_id, remote, direction in self.calls.get(device.name, []))
        return f"<Status><Call>{calls}</Call></Status>".encode(), "https", 1

    def disconnect_call(self, device, call_id=None):
        self.disconnected.append((device.name, call_id))
        if self.refuse:
            raise OSError("hangup unavailable")
        self.calls[device.name] = [call for call in self.calls.get(device.name, [])
                                   if call_id is not None and call[0] != call_id]
        return True


class RoomPairFallbackTests(unittest.TestCase):
    DEST = "class@example.org"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "calls.sqlite"
        self.route = FallbackRoute("Room A", "Room B", "registrar", True, False,
                                   "2026-01-14", "Synthetic approved route fixture")
        self.service = make_service(make_config(
            sip=True, auto_answer=True, dial_direction="codec",
            fallback=FallbackConfig(True, [self.route])), db=DB(self.path))
        self.db, self.orch = self.service.db, self.service.orchestrator
        self.codec = PairCodec(self.service.config.devices)
        self.orch.codec = self.codec
        self.orch.sleep, self.orch.monotonic = fast_clock()
        self.now = datetime(2026, 1, 15, 14, 30, tzinfo=timezone.utc)
        self.service.fallback = RoomPairFallback(self.service, now_fn=lambda: self.now)
        self.fallback = self.service.fallback
        self.series = self.db.schedule.insert_series(
            "Class", self.DEST, "09:00", "10:00", "3", "2026-01-15", "2026-01-15",
            json.dumps(["Room A", "Room B"]), outside_participant_expected=False)
        add_occurrence(self.db, self.series, "2026-01-15")
        self.occ_id = self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["occurrence_id"]
        self.addCleanup(lambda: self.db.close())
        self.addCleanup(lambda: self.orch.join_workers(5))
        self.addCleanup(self.service.agent_jobs.stop)

    def start(self):
        return self.orch.connect_now(["Room A", "Room B"], self.DEST,
                                     occurrence_id=self.occ_id, background=False)

    def apply(self, action="room_pair"):
        return self.fallback.apply(self.fallback.prepare(self.occ_id, action))

    def test_origin_record_is_not_exposed_by_occurrence_api(self):
        sid = self.start()
        self.assertIsNotNone(self.db.calls.session_detail(sid)['origin_runtime'])
        response = authed_app(self.service).get(f'/api/schedule/occurrences/{self.occ_id}')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('origin_runtime', response.get_json()['session'])
        self.assertNotIn('sip_identity_sha256', response.get_data(as_text=True))
        self.assertIsNotNone(self.db.calls.session_detail(sid)['origin_runtime'])

    def test_same_endpoint_aliases_cannot_form_a_pair_or_a_normal_two_room_call(self):
        self.start()
        first, second = self.service.config.devices
        self.service.config.devices = [first, replace(second, ip=first.ip)]
        with self.assertRaisesRegex(ValueError, 'distinct codec endpoints'):
            self.fallback.prepare(self.occ_id)
        with self.assertRaisesRegex(ValueError, 'distinct codec endpoints'):
            self.orch.connect_now(['Room A', 'Room B'], 'other@example.org', background=False)
        self.assertEqual(self.codec.disconnected, [])

    def test_physical_transition_reservation_covers_another_room_label(self):
        sid = self.start()
        self.service.config.devices.append(replace(self.service.config.devices[0], name='Alias room'))
        with self.orch.reserve_transition_rooms(['Room A', 'Room B'], self.occ_id, sid):
            with self.assertRaisesRegex(ValueError, 'endpoint transport transition'):
                self.orch.connect_now(['Alias room'], 'other@example.org', background=False)
        self.assertEqual(self.orch._transition_endpoints, {})
        self.assertEqual(len(self.codec.dialed), 2)

    def test_pair_refuses_an_existing_owner_under_another_room_label(self):
        self.start()
        self.service.config.devices.append(replace(self.service.config.devices[0], name='Alias room'))
        self.orch.connect_now(['Alias room'], 'other@example.org', background=False)
        plan = self.fallback.prepare(self.occ_id)
        with self.assertRaisesRegex(ValueError, 'another unfinished session owns or may own a fallback endpoint'):
            self.fallback.apply(plan)
        self.assertEqual(self.codec.disconnected, [])

    def test_runtime_generation_change_during_cleanup_refuses_replacement(self):
        self.start()
        plan = self.fallback.prepare(self.occ_id)
        original = self.codec.disconnect_call

        def disconnect(*args, **kwargs):
            result = original(*args, **kwargs)
            self.service._config_generation += 1
            self.orch.pexip = FakePexip()
            return result

        with patch.object(self.codec, 'disconnect_call', side_effect=disconnect):
            with self.assertRaisesRegex(ValueError, 'configuration changed during cleanup'):
                self.fallback.apply(plan)
        self.assertEqual(len(self.codec.dialed), 2)

    def test_reload_during_final_idle_reads_refuses_replacement_admission(self):
        from sentinel.fallback import read_calls
        self.start()
        plan = self.fallback.prepare(self.occ_id)
        reads = []

        def observe(*args):
            result = read_calls(*args)
            reads.append(result)
            if len(reads) == 3:  # two plan reads, then the first post-cleanup idle read
                self.service._config_generation += 1
            return result

        with patch('sentinel.fallback.read_calls', side_effect=observe):
            with self.assertRaisesRegex(ValueError, 'configuration changed before replacement admission'):
                self.fallback.apply(plan)
        self.assertEqual(len(self.codec.dialed), 2)

    def test_one_outbound_dial_two_frozen_owners_and_explicit_return_to_normal(self):
        old = self.start()
        original = self.db.schedule.get_series(self.series)
        pexip = FakePexip()
        self.orch.pexip = pexip
        result = self.apply()
        self.assertTrue(result["ok"])
        self.assertEqual(self.codec.dialed, [("Room A", self.DEST), ("Room B", self.DEST),
                                           ("Room A", self.codec.devices["Room B"].sip_uri)])
        saved = self.db.calls.session_detail(result["session_id"])
        self.assertEqual((saved["destination"], saved["destination_kind"], saved["transport"]),
                         (self.DEST, "vmr", "room_pair"))
        self.assertEqual([(leg["peer_role"], leg["codec_call_id"]) for leg in saved["legs"]],
                         [("caller", "11"), ("callee", "22")])
        self.assertEqual(self.db.calls.session_detail(old)["state"], "disconnected")
        self.assertEqual(pexip.conference_disconnects, [])
        with self.assertRaisesRegex(ValueError, "already active"):
            self.fallback.prepare(self.occ_id)
        returned = self.apply("normal")
        self.assertTrue(returned["ok"])
        self.assertEqual(returned["transport"], "normal")
        self.assertEqual(self.db.schedule.get_series(self.series), original)

    def test_stale_duplicate_and_changed_reviewed_plans_refuse_without_dial(self):
        self.start()
        plan = self.fallback.prepare(self.occ_id)
        changed = copy.deepcopy(plan)
        changed["route"]["callee"] = "somewhere else"
        with self.assertRaisesRegex(ValueError, "changed"):
            self.fallback.apply(changed)
        plan = self.fallback.prepare(self.occ_id)
        self.codec.calls["Room B"] = [("99", "unrelated@example.org", "Incoming")]
        with self.assertRaisesRegex(ValueError, "stale"):
            self.fallback.apply(plan)
        with self.assertRaisesRegex(ValueError, "already used"):
            self.fallback.apply(plan)
        self.assertEqual(len(self.codec.dialed), 2)

    def test_configuration_and_outside_party_gates_precede_transport_changes(self):
        self.start()
        self.service.config.fallback.enabled = False
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.fallback.prepare(self.occ_id)
        self.service.config.fallback.enabled = True
        with self.db.transaction():
            self.db.conn.execute("UPDATE occurrences SET outside_participant_expected = 1 WHERE id = ?",
                                 (self.occ_id,))
        with self.assertRaisesRegex(ValueError, "outside participant"):
            self.fallback.prepare(self.occ_id)
        self.assertEqual(len(self.codec.dialed), 2)

    def test_direct_route_requires_explicit_listen_port_evidence(self):
        self.start()
        self.service.config.fallback.routes = [replace(self.route, path="direct")]
        with self.assertRaisesRegex(ValueError, "ListenPort"):
            self.fallback.prepare(self.occ_id)
        self.service.config.fallback.routes = [replace(self.route, path="direct", listen_port_verified=True)]
        self.assertTrue(self.apply()["ok"])
        self.assertEqual(self.codec.dialed[-1], ("Room A", self.codec.devices["Room B"].ip))

    def test_cleanup_failure_retains_old_owner_and_does_not_start_a_pair(self):
        old = self.start()
        self.codec.refuse = True
        with self.assertRaisesRegex(ValueError, "cleanup is unconfirmed"):
            self.apply()
        self.assertEqual(self.db.calls.occurrence_detail(self.occ_id)["session_id"], old)
        self.assertEqual(self.db.calls.session_detail(old)["state"], "disconnect_failed")
        self.assertEqual(len(self.codec.dialed), 2)

    def test_partial_connect_and_drop_do_not_dial_again_automatically(self):
        self.start()
        self.codec.answer = False
        result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "partial")
        self.orch.monitor_session(result["session_id"], background=False)
        self.assertEqual(len(self.codec.dialed), 3)
        with self.assertRaisesRegex(ValueError, "whole-class"):
            self.orch.redial_leg(result["session_id"], "Room B", background=False)

    def test_confirmed_pair_drop_records_evidence_without_automatic_redial(self):
        self.start()
        result = self.apply()
        self.codec.calls["Room A"] = []
        outcome = self.orch.monitor_session(result["session_id"], background=False)
        self.assertEqual(outcome["lost"], ["Room A"])
        saved = self.db.calls.session_detail(result["session_id"])["legs"][0]
        self.assertEqual(saved["drop_count"], 1)
        self.assertIn("review fallback", saved["last_error"])
        self.assertEqual(len(self.codec.dialed), 3)

    def test_caller_must_still_own_connected_call_when_callee_arrives(self):
        self.start()
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                self.codec.answer = False
                reads = {"caller": 0, "callee": 0}

                def observe(codec, device, leg, reads=reads, replacement=replacement):
                    reads[leg.peer_role] += 1
                    if leg.peer_role == "caller" and reads["caller"] > 1:
                        codec.calls[device.name] = ([("99", leg.peer_destination, "Outgoing")]
                                                   if replacement else [])
                    if leg.peer_role == "callee" and reads["callee"] > 1:
                        codec.calls[device.name] = [("22", leg.peer_destination, "Incoming")]
                    return _observed_leg(codec, device, leg)

                with patch("sentinel.fallback._observed_leg", side_effect=observe):
                    result = self.apply()
                self.assertFalse(result["ok"])
                self.assertEqual(result["state"], "partial")
                saved = self.db.calls.session_detail(result["session_id"])["legs"][0]
                self.assertEqual((saved["state"], saved["codec_call_id"]), ("failed", "11"))
                self.codec.calls["Room A"] = []
                self.codec.answer = True
                self.assertTrue(self.apply("normal")["ok"])

    def test_each_leg_keeps_its_first_confirmed_connection_time(self):
        self.start()
        self.codec.answer = False
        first = datetime(2026, 1, 15, 14, 30, tzinfo=timezone.utc)
        later = datetime(2026, 1, 15, 14, 30, 30, tzinfo=timezone.utc)
        clock, caller_reads = [first], []

        def observe(codec, device, leg):
            if leg.peer_role == "caller":
                caller_reads.append(1)
                if len(caller_reads) > 1:
                    clock[0] = later
                    codec.calls["Room B"] = [("22", self.codec.devices["Room A"].sip_uri, "Incoming")]
            return _observed_leg(codec, device, leg)

        with patch("sentinel.fallback._observed_leg", side_effect=observe), \
                patch("sentinel.fallback.now_utc", side_effect=lambda: clock[0]):
            result = self.apply()
        self.assertTrue(result["ok"])
        legs = self.db.calls.session_detail(result["session_id"])["legs"]
        self.assertEqual([leg["connected_at"] for leg in legs], [first.isoformat(), later.isoformat()])

    def test_expired_or_configuration_changed_plan_cannot_dial(self):
        self.start()
        plan = self.fallback.prepare(self.occ_id)
        self.orch.sleep(121)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.fallback.apply(plan)
        plan = self.fallback.prepare(self.occ_id)
        self.service.config.devices[1].ip = "192.0.2.8"
        with self.assertRaisesRegex(ValueError, "stale"):
            self.fallback.apply(plan)
        self.assertEqual(len(self.codec.dialed), 2)

    def test_restart_preserves_pair_transport_and_exact_owned_teardown(self):
        self.start()
        result = self.apply()
        self.db.close()
        self.db = DB(self.path)
        self.orch.db = self.db
        self.orch.alerter.db = self.db
        self.orch = restart_orchestrator(self.orch)
        self.orch.restore_sessions()
        restored = self.orch.session(result["session_id"])
        self.assertEqual(restored.transport, "room_pair")
        self.assertEqual(restored.legs[1].peer_role, "callee")
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(restored.id), [])
        self.assertEqual(self.codec.disconnected, [("Room A", "11"), ("Room B", "22")])

    def test_owned_cleanup_preserves_a_reused_opposite_direction_call(self):
        self.start()
        result = self.apply()
        self.codec.calls["Room B"] = [("22", self.codec.devices["Room A"].sip_uri, "Outgoing")]
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(result["session_id"]), [])
        self.assertEqual(self.codec.disconnected, [("Room A", "11")])
        self.assertEqual(self.codec.calls["Room B"][0][0], "22")

    def test_owned_cleanup_with_unreadable_direction_stays_unconfirmed(self):
        self.start()
        result = self.apply()
        self.codec.calls["Room B"] = [("22", self.codec.devices["Room A"].sip_uri, "")]
        self.codec.disconnected.clear()
        failures = self.orch.teardown(result["session_id"])
        self.assertIn("direction is unreadable", failures[0][1])
        self.assertEqual(self.orch.session_state(result["session_id"]), "disconnect_failed")
        self.assertEqual(self.codec.disconnected, [("Room A", "11")])

    def test_atomic_creation_rolls_back_session_legs_and_occurrence_link(self):
        self.db.conn.execute("CREATE TRIGGER refuse_room BEFORE INSERT ON call_legs "
                             "WHEN NEW.device_name = 'Room B' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.start()
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM call_sessions").fetchone()[0], 0)
        self.assertIsNone(self.db.calls.occurrence_detail(self.occ_id)["session_id"])
        self.assertEqual(self.orch.sessions(), [])
        self.assertEqual(self.codec.dialed, [])

    def test_interrupted_complete_session_keeps_occurrence_link_and_retry_owner(self):
        sid = self.db.calls.record_owned_session(
            self.DEST, self.now.isoformat(),
            [dict(device_name=name, state="pending", dial_direction="codec")
             for name in ("Room A", "Room B")], occurrence_id=self.occ_id,
            destination_kind="vmr",
            origin_runtime=json.dumps(capture_origin(self.orch.config, self.orch.config.devices)))
        self.assertEqual(self.db.calls.occurrence_detail(self.occ_id)["session_id"], sid)
        restored = restart_orchestrator(self.orch)
        self.assertEqual(restored.restore_sessions(), [sid])
        self.assertEqual(restored.session_state(sid), "failed")
        again = restart_orchestrator(restored)
        self.assertEqual(again.restore_sessions(), [sid])
        self.assertEqual(len(again.session(sid).legs), 2)

    def test_legacy_database_adds_normal_transport_without_changing_destination(self):
        self.start()
        self.assertTrue(self.orch.join_workers(5))
        self.db.close()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("ALTER TABLE call_sessions DROP COLUMN transport")
            connection.execute("ALTER TABLE call_legs DROP COLUMN peer_destination")
            connection.execute("ALTER TABLE call_legs DROP COLUMN peer_role")
        self.db = DB(self.path)
        session = self.db.calls.session_for_occurrence(self.occ_id)
        self.assertEqual((session["transport"], session["destination"], session["destination_kind"]),
                         ("normal", self.DEST, "vmr"))
        self.assertTrue(all(leg["peer_role"] is None and leg["peer_destination"] is None
                            for leg in self.db.calls.session_legs(session["id"])))

    def test_end_waiting_for_transition_ends_the_new_owner(self):
        self.start()
        stale = self.db.calls.occurrence_detail(self.occ_id)
        plan = self.fallback.prepare(self.occ_id)
        entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
        original = self.codec.dial
        self.orch._occurrence_commands[self.occ_id] = SignallingLock(
            threading.RLock(), waiting)
        outcomes, errors = [], []

        def dial(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release fallback dial")
            return original(*args, **kwargs)

        def run(action):
            try:
                outcomes.append(action())
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.codec, "dial", side_effect=dial):
            switch = threading.Thread(target=run, args=(lambda: self.fallback.apply(plan),))
            end = threading.Thread(target=run, args=(lambda: end_occurrence(self.db, self.orch, stale),))
            switch.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(ValueError, "transition is in progress"):
                    self.orch.connect_now(["Room A"], self.DEST, background=False)
                end.start()
                self.assertTrue(waiting.wait(5))
            finally:
                release.set()
                switch.join(5)
                end.join(5)
        self.assertFalse(switch.is_alive() or end.is_alive())
        self.assertEqual(errors, [])
        current = self.db.calls.occurrence_detail(self.occ_id)
        self.assertIsNotNone(current["ended_at"])
        self.assertEqual(current["session"]["state"], "disconnected")
        self.assertEqual(self.codec.calls, {"Room A": [], "Room B": []})
        self.assertEqual(self.orch._occurrence_commands, {})
        self.assertEqual(self.orch._occurrence_users, {})

    def test_board_prepare_apply_is_session_csrf_only_and_reports_completed_job(self):
        self.start()
        client = authed_app(self.service)
        url = f"/api/board/occurrences/{self.occ_id}/fallback"
        bearer = client.application.test_client()
        self.assertEqual(bearer.post(url + "/prepare", json={},
                                    headers={"Authorization": f"Bearer {TEST_API_TOKEN}"}).status_code, 403)
        self.assertEqual(client.post(url + "/prepare", json={}).status_code, 403)
        headers = {"X-CSRF-Token": TEST_CSRF_TOKEN}
        response = client.post(url + "/prepare", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)
        applied = client.post(url + "/apply", json=response.get_json(), headers=headers)
        self.assertEqual(applied.status_code, 202)
        self.assertTrue(self.service.agent_jobs.stop(5))
        job = self.service.agent_jobs.get(applied.get_json()["id"])
        self.assertEqual(job["status"], "succeeded", job)
        self.assertTrue(job["result"]["ok"])

    def test_malformed_identities_and_tokens_are_rejected_before_job_creation(self):
        self.start()
        client = authed_app(self.service)
        headers = {"X-CSRF-Token": TEST_CSRF_TOKEN}
        plan = self.fallback.prepare(self.occ_id)
        for occurrence_id in (0, 2**100):
            response = client.post(f"/api/board/occurrences/{occurrence_id}/fallback/prepare",
                                   json={}, headers=headers)
            self.assertEqual(response.status_code, 400)
        for key, invalid in (("token", []), ("token", True), ("token", 4),
                             ("occurrence_id", True), ("occurrence_id", 0),
                             ("session_id", 2**100)):
            with self.subTest(key=key, invalid=invalid):
                malformed = {**plan, key: invalid}
                response = client.post(f"/api/board/occurrences/{self.occ_id}/fallback/apply",
                                       json=malformed, headers=headers)
                self.assertEqual(response.status_code, 400)
                jobs = self.service.agent_jobs.list()
                self.assertIsNone(jobs["active"])
                self.assertEqual(jobs["completed"], [])
        self.assertTrue(self.fallback.apply(plan)["ok"])

    def test_cleanup_crossing_the_bell_never_admits_replacement(self):
        self.start()
        original = self.codec.disconnect_call
        for action in ("room_pair", "normal"):
            with self.subTest(action=action):
                if action == "normal":
                    self.now = datetime(2026, 1, 15, 14, 30, tzinfo=timezone.utc)
                    self.assertTrue(self.apply()["ok"])
                plan = self.fallback.prepare(self.occ_id, action)
                dials = len(self.codec.dialed)

                def cross_bell(*args, **kwargs):
                    self.now = datetime(2026, 1, 15, 15, 1, tzinfo=timezone.utc)
                    return original(*args, **kwargs)

                with patch.object(self.codec, "disconnect_call", side_effect=cross_bell), \
                        self.assertRaisesRegex(ValueError, "bell passed during cleanup"):
                    self.fallback.apply(plan)
                self.assertEqual(len(self.codec.dialed), dials)
                self.assertEqual(self.codec.calls, {"Room A": [], "Room B": []})

    def test_occurrence_lock_entries_retire_after_invalid_requests_and_waiters(self):
        for occurrence_id in range(1000, 2000):
            with self.assertRaisesRegex(ValueError, "not live"):
                self.fallback.prepare(occurrence_id)
        self.assertEqual(self.orch._occurrence_commands, {})
        self.assertEqual(self.orch._occurrence_users, {})

    def test_paused_live_board_stays_visible_and_naive_duration_is_unknown(self):
        sid = self.start()
        self.orch._set_leg(self.orch.session(sid).legs[0], "connected",
                           connected_at="2026-01-15T09:01:00")
        self.db.schedule.set_series_paused(self.series, True, today="2026-01-15")
        with patch("sentinel.board.now_utc", return_value=self.now):
            board = self.service.class_board()
        self.assertEqual(len(board["classes"]), 1)
        self.assertIsNone(board["classes"][0]["legs"][0]["duration_sec"])
        self.assertFalse(readiness(self.service.config, {"outside_participant_expected": False})["ready"])

    def test_return_to_normal_board_waits_for_the_replacement_call_evidence(self):
        self.start()
        # The poller has not observed the transport switch, so its last
        # matching destination still describes the original normal calls.
        with self.service._state_lock:
            self.service._latest = {
                name: {"status": "IN_CALL", "call_info": {"far_end": self.DEST}}
                for name in ("Room A", "Room B")}
        self.assertTrue(self.apply()["ok"])
        plan = self.fallback.prepare(self.occ_id, "normal")
        entered = {name: threading.Event() for name in ("Room A", "Room B")}
        release = threading.Event()
        outcomes, errors = [], []
        original = self.codec.dial

        def dial(device, *args, **kwargs):
            entered[device.name].set()
            if not release.wait(5):
                raise AssertionError("test did not release replacement dial")
            return original(device, *args, **kwargs)

        def apply():
            try:
                outcomes.append(self.fallback.apply(plan))
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.codec, "dial", side_effect=dial), \
                patch("sentinel.board.now_utc", return_value=self.now):
            worker = threading.Thread(target=apply)
            worker.start()
            try:
                for event in entered.values():
                    self.assertTrue(event.wait(5))
                entry = self.service.class_board()["classes"][0]
                self.assertEqual(entry["status"], "starting")
                self.assertEqual([leg["leg_state"] for leg in entry["legs"]], ["dialing", "dialing"])
                self.assertEqual(self.codec.calls, {"Room A": [], "Room B": []})
                self.assertEqual(entry["readiness"]["connected_rooms"], [])
                self.assertFalse(entry["readiness"]["ready"])
                self.assertTrue(all(not room["in_class_call"] for room in entry["readiness"]["rooms"]))
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(outcomes[0]["ok"])
            entry = self.service.class_board()["classes"][0]
            self.assertEqual(entry["readiness"]["connected_rooms"], ["Room A", "Room B"])
            self.assertTrue(entry["readiness"]["ready"])


class FallbackConfigTests(unittest.TestCase):
    def test_defaults_and_invalid_route_evidence_fail_closed(self):
        self.assertFalse(_load_fallback(None).enabled)
        for value in ({"enabled": "yes"}, {"routes": [{"caller": "A", "callee": "A"}]},
                      {"routes": [{"caller": "A", "callee": "B", "target": "arbitrary"}]},
                      {"routes": [{"caller": "A", "callee": "B", "network_verified": True}]}):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                _load_fallback(value)

    def test_peer_identity_is_exact_including_host(self):
        self.assertTrue(peer_matches("sip:room@example.org", "room@example.org"))
        self.assertFalse(peer_matches("room@elsewhere.org", "room@example.org"))
        self.assertFalse(peer_matches("room12@example.org", "room1@example.org"))
