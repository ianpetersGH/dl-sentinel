"""The foreground launcher's Python tee streams without retaining log lines."""

import sys
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent


class CountingOutput:
    def __init__(self):
        self.writes = 0
        self.flushes = 0

    def write(self, line):
        if line != "example log line\n":
            raise AssertionError(f"Unexpected tee output: {line!r}")
        self.writes += 1
        return len(line)

    def flush(self):
        self.flushes += 1


class LauncherTeeTests(unittest.TestCase):
    def test_each_line_is_mirrored_and_flushed_without_growing_a_result_list(self):
        template = (ROOT / "tools" / "templates" / "START_DLSENTINEL.bat").read_text()
        command = next(line for line in template.splitlines() if ' -c "' in line)
        code = command.split(' -c "', 1)[1].removesuffix('"')
        console, logfile = CountingOutput(), CountingOutput()
        count = 20_000

        def lines():
            for index in range(count):
                # The previous line must be visible in both outputs before
                # stdin is asked for another line, even while the pipe is open.
                self.assertEqual(console.flushes, index)
                self.assertEqual(logfile.flushes, index)
                yield "example log line\n"

        with mock.patch.object(sys, "stdin", lines()), \
                mock.patch.object(sys, "stdout", console), \
                mock.patch("builtins.open", return_value=logfile) as open_log:
            tracemalloc.start()
            try:
                exec(compile(code, "launcher tee", "exec"), {})
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        open_log.assert_called_once_with("sentinel_log.txt", "w", encoding="utf-8")
        self.assertEqual((console.writes, console.flushes), (count, count))
        self.assertEqual((logfile.writes, logfile.flushes), (count, count))
        # Retaining one tuple per input line used over 1 MB for this input.
        self.assertLess(peak, 128 * 1024)
