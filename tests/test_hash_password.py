"""Tests for tools/hash_password.py (#472)."""

import contextlib
import io
import sys
import unittest
from pathlib import Path

from werkzeug.security import check_password_hash

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import hash_password  # noqa: E402


class HashPasswordTests(unittest.TestCase):
    def test_prints_hash_verifiable_with_check_password_hash(self):
        answers = iter(["sample-secret", "sample-secret"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = hash_password.main([], prompt_fn=lambda _p: next(answers))
        self.assertEqual(rc, 0)
        digest = out.getvalue().strip()
        self.assertTrue(check_password_hash(digest, "sample-secret"))
        self.assertFalse(check_password_hash(digest, "wrong-secret"))

    def test_rejects_mismatched_or_empty_passwords(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = hash_password.main([], prompt_fn=lambda _p: "")
        self.assertEqual(rc, 1)

        answers = iter(["first-pass", "second-pass"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = hash_password.main([], prompt_fn=lambda _p: next(answers))
        self.assertEqual(rc, 1)

    def test_refuses_password_as_cli_argument(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                hash_password.main(["inline-password"])
        self.assertNotEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
