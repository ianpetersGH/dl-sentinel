"""Pausing a series keeps ownership of its current call through the bell."""

import threading
from datetime import datetime
from unittest.mock import patch

from fixtures import add_occurrence, local_clock
from helpers import FakePexip, SignallingLock
from sentinel.constants import LIVE_OCCURRENCE_STATUSES
from sentinel.scheduler import SchedulerThread
from sentinel.teardown import end_occurrence
from test_teardown_recovery import TeardownRecoveryCase


class PausedLiveClassTests(TeardownRecoveryCase):
    def _pause(self):
        series = self._detail()["series_id"]
        self.db.schedule.set_series_paused(series, True, today=self.DATE)
        return series

    def _scheduler(self, hour, minute=0):
        scheduler = SchedulerThread(
            self.db, self.orch, lambda msg: None,
            now_fn=local_clock(lambda: datetime(2026, 1, 15, hour, minute)))
        # Use only the occurrences deliberately seeded by this test.
        scheduler._materialized_date = self.DATE
        scheduler._swept_date = self.DATE
        return scheduler

    def test_each_live_outcome_is_ended_at_the_bell_after_pause(self):
        for status in LIVE_OCCURRENCE_STATUSES:
            with self.subTest(status=status):
                self.db.schedule.update_occurrence_status(self.occ_id, status)
                sid = self._connect()
                self.db.schedule.update_occurrence_status(self.occ_id, status)
                self._pause()
                self._scheduler(10).tick()
                self.assertIsNotNone(self._detail()["ended_at"])
                self.assertEqual(self.db.calls.session_detail(sid)["state"],
                                 "disconnected")
                self.assertEqual(self.codec.calls, {"Room A": [], "Room B": []})
                # Each subcase is an independent simulated occurrence.
                with self.db.locked():
                    self.db.conn.execute("UPDATE occurrences SET ended_at = NULL WHERE id = ?",
                                         (self.occ_id,))
                    self.db.conn.commit()

    def test_pause_keeps_monitoring_current_call_but_prevents_future_start(self):
        sid = self._connect()
        series = self._pause()
        add_occurrence(self.db, series, "2026-01-22", status="paused")
        with patch.object(self.orch, "monitor_session") as monitor:
            self._scheduler(9, 30).tick()
        monitor.assert_called_once()
        self.assertEqual(monitor.call_args.args, (sid,))
        self.assertIsNone(self._detail()["ended_at"])
        self.assertEqual(self.codec.disconnected, [])
        scheduler = self._scheduler(10)
        scheduler.tick()
        scheduler.now = local_clock(lambda: datetime(2026, 1, 22, 9, 0))
        scheduler._materialized_date = "2026-01-22"
        scheduler.tick()
        self.assertEqual(len(self.codec.dialed), 2)
        future = self.db.schedule.get_occurrences("2026-01-22", "2026-01-22")
        self.assertEqual(future[0]["status"], "paused")

    def test_paused_live_call_is_ended_after_restart(self):
        sid = self._connect()
        self._pause()
        self.assertEqual(self._restart(), [sid])
        self._scheduler(10).tick()
        self.assertIsNotNone(self._detail()["ended_at"])
        self.assertEqual(self.codec.disconnected, [("Room A", "1"), ("Room B", "1")])
        self.assertEqual(len(self.codec.dialed), 2)
        self.assertEqual(self._restart(), [])

    def test_paused_live_call_is_swept_after_restart_on_the_next_day(self):
        sid = self._connect()
        self._pause()
        self.assertEqual(self._restart(), [sid])
        scheduler = self._scheduler(10)
        scheduler.now = local_clock(lambda: datetime(2026, 1, 16, 8, 0))
        scheduler._swept_date = None
        scheduler.tick()
        self.assertIsNotNone(self._detail()["ended_at"])
        self.assertEqual(self.db.calls.session_detail(sid)["state"], "disconnected")

    def test_end_overlaps_bell_without_hanging_up_the_next_class(self):
        pexip = FakePexip()
        self.orch.pexip = pexip
        self._connect()
        self._pause()
        operator_waiting = threading.Event()
        lock = threading.RLock()
        self.orch._occurrence_commands[self.occ_id] = SignallingLock(lock, operator_waiting)
        bell_entered = threading.Event()
        release_bell = threading.Event()
        errors = []
        original = self.codec.disconnect_call

        def held_disconnect(device, call_id=None):
            if device.name == "Room A":
                bell_entered.set()
                if not release_bell.wait(5):
                    raise AssertionError("test did not release the bell hangup")
            return original(device, call_id)

        self.codec.disconnect_call = held_disconnect
        stale_occurrence = self._detail()

        def run(action):
            try:
                action()
            except BaseException as exc:
                errors.append(exc)

        bell = threading.Thread(target=run, args=(self._scheduler(10).tick,))
        operator = threading.Thread(target=run, args=(lambda: end_occurrence(
            self.db, self.orch, stale_occurrence),))
        bell.start()
        try:
            self.assertTrue(bell_entered.wait(5))
            operator.start()
            self.assertTrue(operator_waiting.wait(5))
        finally:
            release_bell.set()
            bell.join(5)
            if operator.ident is not None:
                operator.join(5)
        self.assertFalse(bell.is_alive())
        self.assertFalse(operator.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.codec.disconnected, [("Room A", "1"), ("Room B", "1")])
        self.assertEqual(pexip.conference_disconnects, ["12345"])
        self.assertIsNotNone(self._detail()["ended_at"])

        # A stale End request after the bell may observe the old call log;
        # reused IDs and the same destination still belong to the new call.
        self.orch.pexip = None
        newer = self.orch.connect_now(["Room A", "Room B"], self.DEST,
                                      background=False)
        self.codec.disconnected.clear()
        end_occurrence(self.db, self.orch, stale_occurrence)
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.orch.session_state(newer), "active")
