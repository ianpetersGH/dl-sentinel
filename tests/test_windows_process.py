"""Native image lookup is read-only, Unicode, and closes every opened handle."""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from sentinel.upgrade import windows_process
from sentinel.upgrade.system import WindowsSystem


class ProcessImageTests(unittest.TestCase):
    def setUp(self):
        self.kernel = mock.Mock()
        self.kernel.OpenProcess.return_value = 0x123456789
        self.kernel.CloseHandle.return_value = True
        patch = mock.patch.object(windows_process, "_kernel32", return_value=self.kernel)
        patch.start()
        self.addCleanup(patch.stop)

    def test_exact_unicode_image_with_only_noninherited_query_rights(self):
        image = r"C:\Scratch café\python_embed\python.exe"
        def query(handle, flags, buffer, size):
            self.assertEqual((handle, flags), (0x123456789, 0))
            self.assertEqual(size._obj.value, windows_process.MAX_IMAGE_CHARS)
            buffer.value = image
            size._obj.value = len(image)
            return True
        self.kernel.QueryFullProcessImageNameW.side_effect = query
        with mock.patch("sentinel.upgrade.system._run", side_effect=AssertionError("no shell")):
            self.assertEqual(WindowsSystem().process_image(123), image)
        self.kernel.OpenProcess.assert_called_once_with(0x1000, False, 123)
        self.kernel.CloseHandle.assert_called_once_with(0x123456789)

    def test_open_denied_or_exited_is_unknown_without_invalid_close(self):
        self.kernel.OpenProcess.return_value = None
        self.assertIsNone(windows_process.image_path(123))
        self.kernel.QueryFullProcessImageNameW.assert_not_called()
        self.kernel.CloseHandle.assert_not_called()

    def test_failed_or_exceptional_query_still_closes_handle(self):
        self.kernel.QueryFullProcessImageNameW.return_value = False
        self.assertIsNone(windows_process.image_path(123))
        self.kernel.CloseHandle.assert_called_once_with(0x123456789)
        self.kernel.CloseHandle.reset_mock()
        self.kernel.QueryFullProcessImageNameW.side_effect = OSError("injected query error")
        with self.assertRaises(OSError):
            windows_process.image_path(123)
        self.kernel.CloseHandle.assert_called_once_with(0x123456789)

    def test_invalid_pid_or_unusable_length_cannot_identify_a_process(self):
        for pid in (0, -1, 2**32):
            self.assertIsNone(windows_process.image_path(pid))
        self.kernel.OpenProcess.assert_not_called()
        # An API result that did not report a usable path length fails closed.
        self.kernel.QueryFullProcessImageNameW.return_value = True
        self.assertIsNone(windows_process.image_path(123))
        self.kernel.CloseHandle.assert_called_once()


@unittest.skipUnless(os.name == "nt", "actual Windows process query")
class RealProcessImageTests(unittest.TestCase):
    def test_running_test_process_image_matches_its_interpreter(self):
        self.assertEqual(Path(windows_process.image_path(os.getpid())).resolve(), Path(sys.executable).resolve())
