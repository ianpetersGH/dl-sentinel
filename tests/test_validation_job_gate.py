"""Candidate Python cannot finish before the mandatory Windows job is attached."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from sentinel.upgrade import validation, validation_job


class GatePipe(io.BytesIO):
    def __init__(self, events, fail_flush=False):
        super().__init__()
        self.events = events
        self.fail_flush = fail_flush

    def write(self, data):
        self.events.append(("release", data))
        return super().write(data)

    def flush(self):
        if self.fail_flush:
            raise BrokenPipeError("child exited before gate release")
        return super().flush()


class WindowsGateOrderingTests(unittest.TestCase):
    def run_fake(self, *, fail_assignment=False, fail_flush=False):
        events = []
        process = mock.Mock(returncode=0, pid=123)
        process.stdin = GatePipe(events, fail_flush=fail_flush)
        process.stdout = io.BytesIO(b"checked\n")
        process.poll.return_value = 0
        process.wait.return_value = 0
        job = mock.Mock()

        def assign(child):
            self.assertIs(child, process)
            self.assertEqual(events, [])
            events.append("assigned")
            if fail_assignment:
                raise PermissionError("job refused")
            return job

        with mock.patch.object(validation, "os", SimpleNamespace(name="nt")), \
                mock.patch.object(validation.subprocess, "Popen", return_value=process) as spawn, \
                mock.patch.object(validation_job, "Job", side_effect=assign):
            args = [sys.executable, "-I", "-c", "print('checked')"]
            if fail_assignment or fail_flush:
                with self.assertRaises(OSError):
                    validation.bounded_run(args, cwd="scratch", env={})
                process.kill.assert_called_once_with()
            else:
                result = validation.bounded_run(args, cwd="scratch", env={})
                self.assertEqual(result.stdout, "checked\n")
                self.assertEqual(result.args, args)
                process.kill.assert_not_called()
            self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.PIPE)
            self.assertIn("gate was not released", spawn.call_args.args[0][-1])
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)
        process.wait.assert_called_with(timeout=5)
        return events, job

    def test_job_assignment_precedes_release_even_for_an_immediately_finished_child(self):
        events, job = self.run_fake()
        self.assertEqual(events, ["assigned", ("release", b"\x01")])
        job.close.assert_called_once_with()

    def test_assignment_refusal_never_releases_or_retries_the_child(self):
        events, job = self.run_fake(fail_assignment=True)
        self.assertEqual(events, ["assigned"])
        job.close.assert_not_called()  # Job closes its own failed construction.

    def test_failed_release_still_closes_the_job_and_child_pipes(self):
        events, job = self.run_fake(fail_flush=True)
        self.assertEqual(events, ["assigned", ("release", b"\x01")])
        job.close.assert_called_once_with()

    def test_unknown_launch_shape_is_refused_before_creating_a_process(self):
        with mock.patch.object(validation, "os", SimpleNamespace(name="nt")), \
                mock.patch.object(validation.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "Python -c"):
                validation.bounded_run([sys.executable, "candidate.py"], cwd="scratch", env={})
        spawn.assert_not_called()


class RealEntryGateTests(unittest.TestCase):
    def test_eof_and_wrong_gate_byte_do_not_execute_candidate_code(self):
        args = validation._gated_python_args([sys.executable, "-I", "-c", "print('candidate ran')"])
        for data in (b"", b"x"):
            with self.subTest(data=data):
                result = subprocess.run(args, input=data, capture_output=True, timeout=5, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b"candidate ran", result.stdout)
                self.assertIn(b"gate was not released", result.stderr)

    def test_release_preserves_python_code_arguments_and_closes_candidate_stdin(self):
        code = "from __future__ import annotations\nimport sys\nprint(sys.argv)\nprint(sys.stdin.closed)"
        args = validation._gated_python_args([sys.executable, "-I", "-c", code, "argument"])
        result = subprocess.run(args, input=b"\x01", capture_output=True, timeout=5, check=True)
        self.assertEqual(result.stdout.decode().splitlines(), ["['-c', 'argument']", "True"])

    @unittest.skipUnless(os.name == "nt", "actual Windows job assignment")
    def test_fast_validator_waits_for_delayed_real_windows_job_assignment(self):
        real_job = validation_job.Job

        def delayed_assignment(process):
            # The old immediate child exits here before AssignProcessToJobObject.
            # The new trusted entry stays blocked until the job is assigned.
            with self.assertRaises(subprocess.TimeoutExpired):
                process.wait(timeout=0.3)
            return real_job(process)

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(validation_job, "Job", side_effect=delayed_assignment):
            result = validation.bounded_run(
                [sys.executable, "-I", "-c", "print('fast validator complete')"],
                cwd=directory, env=validation.environment(directory))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.splitlines(), ["fast validator complete"])
