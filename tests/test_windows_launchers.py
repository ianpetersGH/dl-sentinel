"""Launcher safety and encoding, with no real service or process operations."""

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sentinel.app import configure_output
from sentinel.upgrade.process_identity import owns_listener, stop_listener


class StopIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.install = Path(self.temp.name).resolve() / "installed café folder"
        self.install.mkdir()
        self.python = str(self.install / "python_embed" / "python.exe")
        self.script = str(self.install / "dl_sentinel.py")
        self.details = {"ExecutablePath": self.python,
                        "CommandLine": subprocess.list2cmdline([self.python, "-X", "utf8", "-u", self.script,
                                                                 "--host", "0.0.0.0", "--port", "8090"]),
                        "CreationDate": "2026-12-04T12:00:00Z"}

    def test_exact_install_and_shipped_legacy_command_are_recognized(self):
        self.assertTrue(owns_listener(self.details, self.install))
        legacy = {**self.details, "CommandLine": subprocess.list2cmdline(
            [r".\python_embed\python.exe", "-u", "dl_sentinel.py", "--host", "0.0.0.0", "--port", "8090"])}
        self.assertTrue(owns_listener(legacy, self.install))

    def test_same_port_and_even_same_python_do_not_establish_ownership(self):
        for details in (None, {}, {**self.details, "ExecutablePath": "C:/foreign/python.exe"},
                        {**self.details, "CreationDate": None},
                        {**self.details, "CommandLine": subprocess.list2cmdline([self.python, "-c", "dl_sentinel.py"])},
                        {**self.details, "CommandLine": subprocess.list2cmdline([self.python, "foreign.py"])},
                        {**self.details, "CommandLine": '"unterminated'}):
            with self.subTest(details=details):
                system = Mock()
                system.listener_pid.return_value = 19
                system.process_details.return_value = details
                with self.assertRaisesRegex(RuntimeError, "identity"):
                    stop_listener(self.install, 8090, system)
                system.kill.assert_not_called()

    def test_pid_replacement_is_refused_and_verified_child_can_stop(self):
        system = Mock()
        system.listener_pid.return_value = 19
        system.process_details.side_effect = [self.details, {**self.details, "CreationDate": "later"}]
        with self.assertRaisesRegex(RuntimeError, "changed"):
            stop_listener(self.install, 8090, system)
        system.kill.assert_not_called()
        system.process_details.side_effect = None
        system.process_details.return_value = self.details
        system.monotonic.return_value = 0
        system.port_free.return_value = True
        self.assertEqual(stop_listener(self.install, 8090, system), "DL Sentinel has stopped.")
        system.kill.assert_called_once_with(19)


class WindowsEncodingTests(unittest.TestCase):
    def test_retained_boot_wrapper_output_no_longer_uses_legacy_encoding(self):
        out, err = io.BytesIO(), io.BytesIO()
        stdout = io.TextIOWrapper(out, encoding="ascii")
        stderr = io.TextIOWrapper(err, encoding="ascii")
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            configure_output(platform="nt")
            print("Room café → connected")
            stdout.flush()
        self.assertEqual(out.getvalue().decode("utf-8").splitlines(), ["Room café → connected"])
