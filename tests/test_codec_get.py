"""Unit tests for tools/dev/codec_get.py (read-only codec GET helper, #442)."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "dev"))

import codec_get                                      # noqa: E402


CONFIG = {"devices": [
    {"name": "Room A", "ip": "10.0.1.1", "port": 443,
     "username": "admin", "password": "s3cret"},
    {"name": "Old SX20", "ip": "10.0.1.2", "port": 80,
     "username": "admin", "password": "s3cret"},
]}


def _headers(cookies=()):
    msg = Message()
    msg["Content-Type"] = "text/plain"
    for cookie in cookies:
        msg["Set-Cookie"] = cookie
    return msg


class CodecGetTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmpdir.name) / "sentinel_config.json"
        self.cfg.write_text(json.dumps(CONFIG), encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run(self, argv, responses):
        """Run main() with _open answering from `responses` in order;
        return (exit code, requests sent, stdout, stderr)."""
        sent = []

        def fake_open(method, url, headers, timeout):
            sent.append(Request(url, headers=headers, method=method))
            return responses.pop(0)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(codec_get, "_open", side_effect=fake_open), \
                redirect_stdout(out), redirect_stderr(err):
            code = codec_get.main(argv + ["--config", str(self.cfg)])
        return code, sent, out.getvalue(), err.getvalue()

    def test_find_device_by_name_or_ip_case_insensitive(self):
        self.assertEqual(codec_get.find_device(CONFIG, "room a")["ip"], "10.0.1.1")
        self.assertEqual(codec_get.find_device(CONFIG, "10.0.1.2")["name"], "Old SX20")
        self.assertIsNone(codec_get.find_device(CONFIG, "10.9.9.9"))

    def test_plain_get_uses_basic_auth_and_never_prints_password(self):
        code, sent, out, err = self._run(
            ["Room A", "/getxml?location=/Status/Standby"],
            [(200, _headers(), b"<Standby>Off</Standby>")])
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].get_method(), "GET")
        self.assertEqual(sent[0].full_url,
                         "https://10.0.1.1:443/getxml?location=/Status/Standby")
        self.assertTrue(sent[0].get_header("Authorization").startswith("Basic "))
        self.assertIn("<Standby>Off</Standby>", out)
        self.assertNotIn("s3cret", out + err)

    def test_port_80_device_uses_http(self):
        _, sent, _, _ = self._run(["Old SX20", "/status.xml"],
                                  [(200, _headers(), b"ok")])
        self.assertTrue(sent[0].full_url.startswith("http://10.0.1.2:80/"))

    def test_session_begins_gets_with_cookie_and_always_ends(self):
        responses = [
            (204, _headers(["SecureSessionId=abc123; Path=/; secure; HttpOnly"]), b""),
            (200, _headers(), b"\x1f\x8bbundle"),
            (204, _headers(), b""),
        ]
        out_path = Path(self.tmpdir.name) / "b.tgz"
        code, sent, _, _ = self._run(
            ["Room A", "/web/logs/bundle?type=full", "--session",
             "--out", str(out_path)], responses)
        self.assertEqual(code, 0)
        self.assertEqual([r.get_method() for r in sent], ["POST", "GET", "POST"])
        self.assertTrue(sent[0].full_url.endswith("/xmlapi/session/begin"))
        self.assertEqual(sent[1].get_header("Cookie"), "SecureSessionId=abc123")
        self.assertIsNone(sent[1].get_header("Authorization"))
        self.assertTrue(sent[2].full_url.endswith("/xmlapi/session/end"))
        self.assertEqual(sent[2].get_header("Cookie"), "SecureSessionId=abc123")
        self.assertEqual(out_path.read_bytes(), b"\x1f\x8bbundle")

    def test_plain_http_session_cookie_name(self):
        responses = [
            (204, _headers(["SessionId=xyz; Path=/"]), b""),
            (200, _headers(), b"ok"),
            (204, _headers(), b""),
        ]
        _, sent, _, _ = self._run(["Old SX20", "/web/logs/files/", "--session"],
                                  responses)
        self.assertEqual(sent[1].get_header("Cookie"), "SessionId=xyz")

    def test_session_without_cookie_fails_without_get(self):
        code, sent, _, err = self._run(
            ["Room A", "/web/logs/files/", "--session"],
            [(401, _headers(), b"")])
        self.assertEqual(code, 2)
        self.assertEqual(len(sent), 1)
        self.assertIn("no session cookie", err)

    def test_non_2xx_exits_1(self):
        code, _, _, _ = self._run(["Room A", "/nope"],
                                  [(404, _headers(), b"missing")])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
