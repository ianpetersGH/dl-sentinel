"""Atomic journal publication, including Windows sharing conflicts."""

import ctypes
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from sentinel.upgrade import journal


class JournalWriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "journal.json"
        journal.write_json(self.path, {"step": "before"})

    def test_reader_conflict_retries_without_removing_old_journal(self):
        replace = os.replace
        attempts = []

        def held_then_released(src, dst):
            attempts.append(src)
            self.assertEqual(journal.read_json(dst), {"step": "before"})
            self.assertEqual(journal.read_json(src), {"step": "after"})
            if len(attempts) < 3:
                raise PermissionError("reader holds journal")
            replace(src, dst)

        with mock.patch.object(journal.os, "replace", side_effect=held_then_released), \
                mock.patch.object(journal.time, "sleep") as sleep:
            journal.write_json(self.path, {"step": "after"})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(journal.read_json(self.path), {"step": "after"})
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_exhaustion_keeps_last_valid_journal_and_removes_temporary_secret(self):
        with mock.patch.object(journal.os, "replace", side_effect=PermissionError), \
                mock.patch.object(journal.time, "sleep") as sleep:
            with self.assertRaises(PermissionError):
                journal.write_json(self.path, {"secret": "synthetic pending value"})
        self.assertEqual(sleep.call_count, len(journal.REPLACE_RETRY_DELAYS))
        self.assertEqual(journal.read_json(self.path), {"step": "before"})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_other_io_failure_is_not_retried(self):
        with mock.patch.object(journal.os, "replace", side_effect=OSError("disk error")), \
                mock.patch.object(journal.time, "sleep") as sleep:
            with self.assertRaises(OSError):
                journal.write_json(self.path, {"step": "after"})
        sleep.assert_not_called()
        self.assertEqual(journal.read_json(self.path), {"step": "before"})

    def test_concurrent_writers_publish_whole_independent_documents(self):
        self._concurrent_writers(force_retry=False)

    def test_concurrent_writer_retries_after_peer_finishes(self):
        self._concurrent_writers(force_retry=True)

    def _concurrent_writers(self, *, force_retry):
        # Both writers reach replacement before either may proceed. A shared
        # journal.json.tmp would lose one writer or publish the other's body.
        barrier = threading.Barrier(2)
        peer_finished = threading.Event()
        lock = threading.Lock()
        replace = os.replace
        pending = {}
        attempts = {}
        errors = []

        def together(src, dst):
            with lock:
                first = src not in pending
                if first:
                    pending[src] = json.loads(Path(src).read_text("utf-8"))
                attempts[src] = attempts.get(src, 0) + 1
                writer = pending[src]["writer"]
            # Synchronize only the first attempt. Windows may deny a rename
            # transiently while another writer publishes; its retry must not
            # wait for a writer that has already completed.
            if first:
                barrier.wait(timeout=5)
                if force_retry and writer == 1:
                    if not peer_finished.wait(timeout=5):
                        raise AssertionError("peer did not publish")
                    raise PermissionError("injected sharing conflict after peer publication")
            replace(src, dst)
            if writer == 2:
                peer_finished.set()

        def write(n):
            try:
                journal.write_json(self.path, {"writer": n, "body": str(n) * 10000})
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(journal.os, "replace", side_effect=together):
            threads = [threading.Thread(target=write, args=(n,)) for n in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(pending), 2)
        self.assertEqual({doc["writer"] for doc in pending.values()}, {1, 2})
        self.assertIn(journal.read_json(self.path), list(pending.values()))
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        if force_retry:
            source = next(p for p, doc in pending.items() if doc["writer"] == 1)
            self.assertGreaterEqual(attempts[source], 2)

    @unittest.skipUnless(os.name == "nt", "requires Windows file sharing")
    def test_real_windows_reader_sharing_conflict_then_release(self):
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD,
                                      wintypes.DWORD, wintypes.LPVOID,
                                      wintypes.DWORD, wintypes.DWORD,
                                      wintypes.HANDLE)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        # Share reads/writes, but not deletion, like a status reader that
        # briefly has a Windows handle open when the updater publishes.
        handle = kernel.CreateFileW(str(self.path), 0x80000000, 3, None, 3, 0, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        held = True

        def release(_delay):
            nonlocal held
            self.assertEqual(journal.read_json(self.path), {"step": "before"})
            self.assertTrue(kernel.CloseHandle(handle))
            held = False

        try:
            with mock.patch.object(journal.time, "sleep", side_effect=release) as sleep:
                journal.write_json(self.path, {"step": "after"})
            sleep.assert_called_once()
        finally:
            if held:
                kernel.CloseHandle(handle)
        self.assertEqual(journal.read_json(self.path), {"step": "after"})
