import threading
import time
import unittest
from unittest.mock import Mock

from sentinel.jobs import JobBusyError, JobManager


class JobManagerTests(unittest.TestCase):
    def wait(self, manager, job_id):
        for _ in range(100):
            job = manager.get(job_id)
            if job["status"] != "running":
                return job
            time.sleep(.005)
        self.fail("job did not finish")

    def test_success_failure_busy_lookup_and_retention(self):
        manager = JobManager(retention=2)
        release = threading.Event()
        first = manager.start("slow", lambda: (release.wait(), {"ok": 1})[1])
        self.assertEqual(manager.list()["active"]["id"], first["id"])
        with self.assertRaises(JobBusyError):
            manager.start("second", lambda: None)
        release.set()
        completed = self.wait(manager, first["id"])
        self.assertEqual(completed["result"], {"ok": 1})
        self.assertIsNone(manager.list()["active"])

        failed = manager.start("bad", lambda: (_ for _ in ()).throw(ValueError("boom")))
        failed = self.wait(manager, failed["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["type"], "ValueError")
        third = manager.start("third", lambda: 3)
        self.wait(manager, third["id"])
        listing = manager.list()
        self.assertEqual(len(listing["completed"]), 2)
        self.assertIsNone(manager.get("missing"))

    def test_thread_construction_or_start_failure_releases_slot(self):
        for phase in ("construct", "start"):
            with self.subTest(phase=phase):
                factory = Mock()
                if phase == "construct":
                    factory.side_effect = RuntimeError("no threads")
                else:
                    factory.return_value.start.side_effect = RuntimeError("no threads")
                manager = JobManager(thread_factory=factory)
                with self.assertRaisesRegex(RuntimeError, "no threads"):
                    manager.start("first", lambda: None)
                self.assertIsNone(manager.list()["active"])
                [failed] = manager.list()["completed"]
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["error"]["type"], "RuntimeError")
                manager._thread_factory = threading.Thread
                next_job = manager.start("next", lambda: "recovered")
                self.assertEqual(self.wait(manager, next_job["id"])["result"], "recovered")

    def test_abnormal_worker_exit_records_failure_and_releases_slot(self):
        # Invoke the captured thread target directly so SystemExit remains
        # visible to the test without a real unhandled-thread traceback.
        factory = Mock()
        manager = JobManager(thread_factory=factory)

        def exit_worker():
            raise SystemExit("interrupted")

        job = manager.start("exit", exit_worker)
        target = factory.call_args.kwargs["target"]
        args = factory.call_args.kwargs["args"]
        with self.assertRaises(SystemExit):
            target(*args)
        self.assertIsNone(manager.list()["active"])
        self.assertEqual(manager.get(job["id"])["status"], "failed")
        self.assertEqual(manager.get(job["id"])["error"]["type"], "SystemExit")

    def test_stop_rejects_new_jobs_until_worker_drains_and_resume_is_explicit(self):
        entered, release = threading.Event(), threading.Event()
        manager = JobManager()

        def work():
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release job")

        manager.start("held", work)
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(manager.stop(timeout=0))
            self.assertFalse(manager.resume())
            with self.assertRaisesRegex(JobBusyError, "stopped"):
                manager.start("refused", lambda: None)
        finally:
            release.set()
            self.assertTrue(manager.stop(timeout=5))
        with self.assertRaisesRegex(JobBusyError, "stopped"):
            manager.start("still stopped", lambda: None)
        self.assertTrue(manager.resume())
        job = manager.start("resumed", lambda: 1)
        self.assertEqual(self.wait(manager, job["id"])["result"], 1)
