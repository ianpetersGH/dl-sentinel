"""An enable during a slow stop takes effect after the old producer drains."""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from sentinel.periodic import PeriodicThread
from test_poller import make_poller


class HeldLoop(PeriodicThread):
    def __init__(self):
        super().__init__("HeldLoop", 60)
        self.log = lambda message: None
        self.entered = threading.Event()
        self.cleaning = threading.Event()
        self.release = threading.Event()
        self.restarted = threading.Event()
        self.loops = 0

    def _loop(self):
        self.loops += 1
        if self.loops == 1:
            try:
                self.entered.set()
                self._stop_event.wait(2)
            finally:
                self.cleaning.set()
                self.release.wait(2)
        else:
            self.restarted.set()
            self._stop_event.wait(2)


class DeferredRestartTests(unittest.TestCase):
    def held(self):
        loop = HeldLoop()
        self.addCleanup(loop.stop)
        self.addCleanup(loop.release.set)
        self.assertTrue(loop.start())
        self.assertTrue(loop.entered.wait(2))
        self.assertFalse(loop.stop(timeout=0))
        self.assertTrue(loop.cleaning.wait(2))
        return loop

    def test_repeated_enable_queues_one_restart_after_subclass_cleanup(self):
        loop = self.held()
        old = loop._thread
        self.assertFalse(loop.start())
        self.assertFalse(loop.start())
        self.assertIs(loop._thread, old)
        self.assertEqual(loop.loops, 1)
        self.assertFalse(loop.restarted.is_set())
        loop.release.set()
        self.assertTrue(loop.restarted.wait(2))
        old.join(2)
        self.assertFalse(old.is_alive())
        self.assertEqual(loop.loops, 2)
        self.assertIsNot(loop._thread, old)
        self.assertTrue(loop.stop())
        self.assertIsNone(loop._thread)

    def test_later_disable_cancels_the_queued_enable(self):
        loop = self.held()
        old = loop._thread
        self.assertFalse(loop.start())
        self.assertFalse(loop.stop(timeout=0))
        loop.release.set()
        old.join(2)
        self.assertFalse(old.is_alive())
        self.assertFalse(loop.restarted.is_set())
        self.assertEqual(loop.loops, 1)
        self.assertTrue(loop.stop())

    def test_failed_deferred_thread_creation_can_be_retried(self):
        loop = self.held()
        old = loop._thread
        self.assertFalse(loop.start())
        with patch('sentinel.periodic.threading.Thread.start',
                   side_effect=RuntimeError('synthetic start failure')):
            loop.release.set()
            old.join(2)
        self.assertFalse(old.is_alive())
        self.assertTrue(loop._stop_event.is_set())
        self.assertTrue(loop.start())
        self.assertTrue(loop.restarted.wait(2))

    def test_poller_waits_for_executor_workers_before_restarting(self):
        worker_entered = threading.Event()
        worker_release = threading.Event()
        shutting_down = threading.Event()
        restarted = threading.Event()
        loops = []

        class ObservedPool(ThreadPoolExecutor):
            def shutdown(self, *args, **kwargs):
                shutting_down.set()
                return super().shutdown(*args, **kwargs)

        poller = make_poller([])
        self.addCleanup(poller.stop)
        self.addCleanup(worker_release.set)

        def worker():
            worker_entered.set()
            worker_release.wait(2)

        def tick():
            loops.append(poller._executor)
            if len(loops) == 1:
                poller._executor.submit(worker)
                poller._stop_event.set()
                poller._wake_event.set()
            else:
                restarted.set()

        poller.tick = tick
        with patch('sentinel.poller.ThreadPoolExecutor', ObservedPool):
            self.assertTrue(poller.start())
            self.assertTrue(worker_entered.wait(2))
            self.assertTrue(shutting_down.wait(2))
            old = poller.thread
            self.assertFalse(poller.stop(timeout=0))
            self.assertFalse(poller.start())
            self.assertFalse(restarted.is_set())
            self.assertEqual(len(loops), 1)
            worker_release.set()
            self.assertTrue(restarted.wait(2))
            self.assertIsNot(poller.thread, old)
            self.assertIsNot(loops[0], loops[1])
            self.assertTrue(poller.stop())
            self.assertFalse(poller.thread.is_alive())
