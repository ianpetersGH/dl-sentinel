"""Deterministic worker admission, bounds, and shutdown recovery."""

import threading
import unittest
from unittest.mock import Mock, patch

from fixtures import make_config, make_service
from helpers import CallListCodec, fast_clock


class WorkerAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(make_config(dial_direction="codec"))
        self.db = self.service.db
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.orch.codec = self.codec
        self.orch.sleep, self.orch.monotonic = fast_clock()
        self.addCleanup(self.db.close)
        self.addCleanup(self.orch.join_workers)

    def connect(self):
        return self.orch.connect_now(["Room A"], "class@example.org", background=False)

    def test_monitor_has_one_inflight_pass_per_session_and_recovers(self):
        sid = self.connect()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def blocked(session):
            calls.append(session.id)
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release monitor")
            return {"recovered": [], "lost": []}

        with patch.object(self.orch, "_run_monitor", side_effect=blocked):
            self.orch.monitor_session(sid)
            try:
                self.assertTrue(entered.wait(5))
                for _ in range(20):
                    self.orch.monitor_session(sid)
                self.assertEqual(calls, [sid])
                self.assertEqual(len(self.orch._workers), 1)
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
            self.orch.monitor_session(sid, background=False)
        self.assertEqual(calls, [sid, sid])

    def test_failed_start_clears_monitor_and_quality_admission(self):
        sid = self.connect()
        for action, slots in ((self.orch.monitor_session, self.orch._monitor_in_flight),
                              (self.orch.sample_quality, self.orch._quality_in_flight)):
            with self.subTest(action=action.__name__):
                thread = Mock()
                thread.start.side_effect = RuntimeError("no threads")
                with patch("sentinel.orchestrator.threading.Thread", return_value=thread):
                    with self.assertRaisesRegex(RuntimeError, "no threads"):
                        action(sid, background=True)
                self.assertEqual(slots, set())
                self.assertEqual(self.orch._workers, [])
                action(sid, background=True)
                self.assertTrue(self.orch.join_workers(5))

    def test_failed_connect_worker_is_persisted_without_pending_calls(self):
        thread = Mock()
        thread.start.side_effect = RuntimeError("no threads")
        with patch("sentinel.orchestrator.threading.Thread", return_value=thread):
            with self.assertRaisesRegex(RuntimeError, "no threads"):
                self.orch.connect_now(["Room A"], "class@example.org")
        self.assertEqual(self.codec.dialed, [])
        self.assertEqual(self.db.calls.load_open_sessions(), [])
        self.assertEqual(self.orch._workers, [])
        self.assertEqual(self.db.calls.session_detail(1)["legs"][0]["state"], "failed")

    def test_shutdown_refuses_new_calls_and_controls_before_any_write(self):
        sid = self.connect()
        saved = self.db.calls.session_detail(sid)
        before = self.db.conn.execute("SELECT COUNT(*) FROM call_sessions").fetchone()[0]
        self.assertTrue(self.orch.stop())
        for action in (lambda: self.orch.connect_now(["Room A"], "new@example.org"),
                       lambda: self.orch.redial_leg(sid, "Room A", background=False),
                       lambda: self.orch.disconnect_leg(sid, "Room A", background=False),
                       lambda: self.orch.disconnect(sid, background=False),
                       lambda: self.orch.teardown(sid),
                       lambda: self.orch.teardown_persisted(saved),
                       lambda: self.orch.force_disconnect(["Room A"], "class@example.org",
                                                          destination_kind="external"),
                       lambda: self.orch.monitor_session(sid, background=False),
                       lambda: self.orch.sample_quality(sid, background=False)):
            with self.assertRaisesRegex(ValueError, "stopped"):
                action()
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM call_sessions").fetchone()[0], before)
        self.assertEqual(len(self.codec.dialed), 1)
        self.assertEqual(self.codec.disconnected, [])
        self.assertTrue(self.orch.resume())
        self.assertFalse(self.orch.session(sid).closing)
        self.connect()
        self.assertEqual(len(self.codec.dialed), 2)

    def test_persisted_and_legacy_cleanup_are_tracked_until_their_request_returns(self):
        for persisted in (False, True):
            with self.subTest(persisted=persisted):
                sid = self.connect()
                saved = self.db.calls.session_detail(sid)
                entered, release = threading.Event(), threading.Event()
                results = []

                def blocked(*_args, entered=entered, release=release):
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("test did not release cleanup")

                def cleanup(saved=saved, persisted=persisted, results=results):
                    result = (self.orch.teardown_persisted(saved) if persisted
                              else self.orch.force_disconnect(["Room A"], "class@example.org",
                                                               destination_kind="external"))
                    results.append(result)

                thread = threading.Thread(target=cleanup)
                target, method = ((self.codec, "disconnect_call") if persisted
                                  else (self.orch, "capture_runtime"))
                original = getattr(target, method)

                def wait_then_finish(*args, original=original, blocked=blocked):
                    blocked(*args)
                    return original(*args)

                with patch.object(target, method, side_effect=wait_then_finish):
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertFalse(self.orch.stop(0))
                        self.assertFalse(self.orch.resume())
                    finally:
                        release.set()
                        thread.join(5)
                self.assertFalse(thread.is_alive())
                if persisted:
                    self.assertEqual(results, [[]])
                else:
                    self.assertIn("no recorded owned call identity", results[0][0][1])
                self.assertTrue(self.orch.join_workers(0))
                self.assertTrue(self.orch.resume())

    def test_resume_refuses_a_worker_that_outlived_stop(self):
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release worker")

        self.orch._spawn(blocked, "test-held-worker")
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(self.orch.stop(timeout=0))
            self.assertFalse(self.orch.resume())
            with self.assertRaisesRegex(ValueError, "stopped"):
                self.connect()
        finally:
            release.set()
            self.assertTrue(self.orch.join_workers(5))
        self.assertTrue(self.orch.resume())

    def test_resume_reconciles_an_interrupted_connect_instead_of_leaving_it_starting(self):
        entered, release = threading.Event(), threading.Event()

        def interrupted(device, destination):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release dial")
            raise OSError("interrupted dial")

        self.codec.dial = interrupted
        sid = self.orch.connect_now(["Room A"], "class@example.org", occurrence_id=71)
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(self.orch.stop(timeout=0))
        finally:
            release.set()
            self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(self.orch.session_state(sid), "connecting")
        self.assertTrue(self.orch.resume())
        self.assertEqual(self.orch.session_state(sid), "failed")
        self.assertEqual(self.db.calls.session_detail(sid)["legs"][0]["state"], "failed")
        self.assertFalse(self.orch.session(sid).closing)
