"""PeriodicThread: the lifecycle the scheduler, maintenance, tutoring
monitor and poller share."""

import threading
import unittest

from sentinel.periodic import PeriodicThread


class Ticker(PeriodicThread):
    label = "Ticker"

    def __init__(self, interval):
        super().__init__("TestTicker", interval)
        self.lines = []
        self.passes = 0
        self.passed = threading.Event()

    def log(self, message):
        self.lines.append(message)

    def tick(self):
        self.passes += 1
        self.passed.set()


class PeriodicThreadTests(unittest.TestCase):
    def test_wake_runs_the_next_pass_without_waiting_the_interval(self):
        ticker = Ticker(60)
        self.addCleanup(ticker.stop)
        self.assertTrue(ticker.start())
        self.assertTrue(ticker.passed.wait(2))
        ticker.passed.clear()
        ticker.wake()
        self.assertTrue(ticker.passed.wait(2))
        self.assertEqual(ticker.passes, 2)

    def test_a_callable_interval_is_read_after_every_pass(self):
        reads = []
        ticker = Ticker(lambda: reads.append(1) or 60)
        self.addCleanup(ticker.stop)
        ticker.start()
        self.assertTrue(ticker.passed.wait(2))
        ticker.passed.clear()
        ticker.wake()
        self.assertTrue(ticker.passed.wait(2))
        self.assertTrue(ticker.stop())
        self.assertGreaterEqual(len(reads), 2)

    def test_stop_from_the_loop_itself_does_not_join_itself(self):
        ticker = Ticker(60)
        results = []
        ticker.tick = lambda: results.append(ticker.stop(timeout=1))
        ticker.start()
        thread = ticker._thread
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [False])     # not yet exited when asked
        self.assertFalse(ticker.is_alive())

    def test_lifecycle_lines_name_the_thread(self):
        ticker = Ticker(60)
        ticker.start()
        self.assertTrue(ticker.stop())
        self.assertEqual(ticker.lines, ["Ticker started.", "Ticker stopped."])

    def test_a_quiet_thread_logs_only_its_errors(self):
        ticker = Ticker(60)
        ticker.log_lifecycle = False

        def tick():
            ticker.passed.set()
            raise RuntimeError("boom")

        ticker.tick = tick
        ticker.start()
        self.assertTrue(ticker.passed.wait(2))
        self.assertTrue(ticker.stop())
        self.assertEqual(ticker.lines, ["Ticker loop error: boom"])


if __name__ == "__main__":
    unittest.main()
