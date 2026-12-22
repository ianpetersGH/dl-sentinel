"""Service shutdown stops producers before draining their owned work."""

import json
import threading
import unittest
from unittest.mock import Mock, patch

from fixtures import add_occurrence, authed_app, make_config, make_service
from helpers import CallListCodec, TEST_CSRF_TOKEN, fast_clock
from sentinel.jobs import JobBusyError


class ServiceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(make_config(dial_direction="codec"))
        self.orch = self.service.orchestrator
        self.addCleanup(self.service.db.close)

    def connect(self):
        return self.orch.connect_now(["Room A"], "class@example.org", background=False)

    def test_service_closes_admission_before_stopping_producers_then_drains(self):
        order = []

        def stop_scheduler():
            order.append("scheduler")
            with self.assertRaisesRegex(ValueError, "stopped"):
                self.connect()
            with self.assertRaisesRegex(JobBusyError, "stopped"):
                self.service.agent_jobs.start("late", lambda: None)
            return True

        loops = ("maintenance_thread", "tutoring_monitor", "far_end_monitor",
                 "closings_watcher", "zoom_status_watcher", "poller")
        with patch.object(self.service.scheduler_thread, "stop", side_effect=stop_scheduler), \
                patch.object(self.orch, "stop", side_effect=lambda: order.append("calls") or True), \
                patch.object(self.service.agent_jobs, "stop", side_effect=lambda: order.append("jobs") or True):
            for name in loops:
                getattr(self.service, name).stop = lambda: True
            self.assertTrue(self.service.stop())
        self.assertEqual(order, ["scheduler", "calls", "jobs"])
        self.assertFalse(self.service._started)

    def test_start_refuses_when_old_workers_cannot_resume(self):
        with patch.object(self.orch, "resume", return_value=False), \
                patch.object(self.service.poller, "start") as start:
            self.assertFalse(self.service.start())
        start.assert_not_called()
        self.assertFalse(self.service._started)

    def test_start_refuses_when_a_stopped_producer_is_still_alive(self):
        self.service._stopping = True
        with patch.object(self.service.scheduler_thread, "is_alive", return_value=True), \
                patch.object(self.service.poller, "start") as start:
            self.assertFalse(self.service.start())
        start.assert_not_called()
        self.assertFalse(self.service._started)

    def _partial_start_failure(self, failed_name, *, stop_error=False):
        names = ("poller", "scheduler_thread", "maintenance_thread", "tutoring_monitor",
                 "far_end_monitor", "closings_watcher", "zoom_status_watcher")
        owners = {}
        for name in names:
            owner = Mock()
            owner.is_alive.return_value = False
            owner.stop.return_value = True
            owners[name] = owner
            setattr(self.service, name, owner)
        owners[failed_name].start.side_effect = RuntimeError("producer could not start")
        if stop_error:
            owners["scheduler_thread"].stop.side_effect = OSError("stop failed too")
        with patch.object(self.service.codec_history, "ensure_seeded"), \
                patch.object(self.service, "_announce_upgrade_result", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "producer could not start"):
                self.service.start()
            self.assertFalse(self.service._started)
            self.assertTrue(self.service._stopping)
            for owner in owners.values():
                owner.stop.assert_called_once()
            with self.assertRaisesRegex(ValueError, "stopped"):
                self.connect()
            with self.assertRaisesRegex(JobBusyError, "stopped"):
                self.service.agent_jobs.start("new", lambda: None)
            if failed_name == "maintenance_thread":
                owners["poller"].start.assert_called_once()
                owners["scheduler_thread"].start.assert_called_once()
            owners[failed_name].start.side_effect = None
            self.assertTrue(self.service.start())
            self.assertTrue(self.service._started)
            self.assertFalse(self.service._stopping)

    def test_first_producer_failure_leaves_a_stopped_retryable_service(self):
        self._partial_start_failure("poller")

    def test_later_producer_failure_stops_already_started_owners(self):
        self._partial_start_failure("maintenance_thread")

    def test_partial_start_cleanup_attempts_later_owners_after_one_stop_raises(self):
        self._partial_start_failure("maintenance_thread", stop_error=True)

    def _end_route_during_stop(self, gate):
        db = self.service.db
        codec = CallListCodec()
        self.orch.codec = codec
        self.orch.sleep, self.orch.monotonic = fast_clock()
        series = db.schedule.insert_series(
            "Class", "class@example.org", "09:00", "10:00", "3",
            "2026-01-15", "2026-01-15", json.dumps(["Room A"]))
        add_occurrence(db, series, "2026-01-15")
        occ_id = db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["occurrence_id"]
        sid = self.orch.connect_now(["Room A"], "class@example.org",
                                    occurrence_id=occ_id, background=False)
        db.schedule.update_occurrence_status(occ_id, "active", session_id=sid)
        client = authed_app(self.service)
        entered, release = threading.Event(), threading.Event()
        target, method = ((codec, "disconnect_call") if gate == "hangup"
                          else (db.schedule, "update_occurrence_status"))
        original = getattr(target, method)
        responses = []

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release End request")
            return original(*args, **kwargs)

        def end_request():
            responses.append(client.post(f"/api/board/occurrences/{occ_id}/end",
                                          headers={"X-CSRF-Token": TEST_CSRF_TOKEN}))

        request = threading.Thread(target=end_request)
        stop = self.orch.stop
        with patch.object(target, method, side_effect=blocked), \
                patch.object(self.orch, "stop", side_effect=lambda: stop(timeout=0)):
            request.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(self.service.stop())
                self.assertFalse(self.orch.resume())
                self.assertFalse(self.service.start())
                refused = client.post(f"/api/board/occurrences/{occ_id}/end",
                                      headers={"X-CSRF-Token": TEST_CSRF_TOKEN})
                self.assertEqual(refused.status_code, 409)
                self.assertIsNone(db.calls.occurrence_detail(occ_id)["ended_at"])
            finally:
                release.set()
                request.join(5)
        self.assertFalse(request.is_alive())
        self.assertEqual([response.status_code for response in responses], [200])
        self.assertIsNotNone(db.calls.occurrence_detail(occ_id)["ended_at"])
        self.assertTrue(self.orch.join_workers(0))
        self.assertTrue(self.orch.resume())

    def test_end_class_request_blocks_restart_until_hangup_finishes(self):
        self._end_route_during_stop("hangup")

    def test_end_class_request_remains_owned_through_its_final_database_write(self):
        self._end_route_during_stop("status")
