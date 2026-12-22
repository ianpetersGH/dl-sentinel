"""Thread start/stop lifecycles (#177).

Every other test drives tick() directly with a fake clock — the right way
to test the work — but nothing exercised the threads themselves: that
start() actually runs passes, stop() joins promptly, and a stopped thread
can be started again (a config reload that re-enables scheduling must not
get a loop that exits at once).
"""

import time
import unittest
from pathlib import Path

from sentinel.db import DB
from sentinel.maintenance import MaintenanceThread
from sentinel.scheduler import SchedulerThread


class _StubOrchestrator:
    """The minimum a scheduler tick touches on an empty schedule."""
    pexip = None

    def has_session(self, session_id):
        return False

    def session_state(self, session_id):
        return None

    def adhoc_session_ids(self):
        return []


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class SchedulerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)

    def _thread(self):
        return SchedulerThread(self.db, _StubOrchestrator(),
                               log_fn=lambda m: None, poll_interval=0.01)

    def test_start_runs_passes_and_stop_joins(self):
        sched = self._thread()
        sched.start()
        self.assertTrue(sched.is_alive())
        # A completed pass is what writes the heartbeat, so its presence
        # proves the loop actually ticked rather than just spawned.
        self.assertTrue(_wait_for(
            lambda: "scheduler" in self.db.get_heartbeats()))
        sched.stop()
        self.assertFalse(sched.is_alive())

    def test_a_stopped_scheduler_can_be_started_again(self):
        sched = self._thread()
        sched.start()
        sched.stop()
        sched.start()      # must clear the stop event, not exit at once
        self.assertTrue(_wait_for(sched.is_alive))
        beats_before = self.db.get_heartbeats().get("scheduler")
        self.assertTrue(_wait_for(
            lambda: self.db.get_heartbeats().get("scheduler") != beats_before))
        sched.stop()
        self.assertFalse(sched.is_alive())

    def test_start_is_idempotent_while_running(self):
        sched = self._thread()
        sched.start()
        first = sched._thread
        sched.start()
        self.assertIs(sched._thread, first)
        sched.stop()


class MaintenanceLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)

    def _thread(self):
        # hour=25 keeps the backup permanently in the future, so a lifecycle
        # test never touches the filesystem.
        return MaintenanceThread(self.db, log_fn=lambda m: None, hour=25,
                                 poll_interval=0.01)

    def test_start_heartbeats_and_stop_joins(self):
        maint = self._thread()
        maint.start()
        self.assertTrue(maint.is_alive())
        self.assertTrue(_wait_for(
            lambda: "maintenance" in self.db.get_heartbeats()))
        maint.stop()
        self.assertFalse(maint.is_alive())

    def test_a_tick_that_raises_does_not_kill_the_loop(self):
        maint = self._thread()
        beats = []
        original_tick = maint.tick

        def flaky_tick():
            beats.append(1)
            if len(beats) == 1:
                raise RuntimeError("first pass exploded")
            original_tick()

        maint.tick = flaky_tick
        maint.start()
        self.assertTrue(_wait_for(lambda: len(beats) >= 2))
        maint.stop()
        self.assertTrue("maintenance" in self.db.get_heartbeats())


if __name__ == "__main__":
    unittest.main()
