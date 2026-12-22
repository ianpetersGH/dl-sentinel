"""Request bounds through the actual loopback Waitress/Flask serving path."""

import http.client
import io
import threading
import unittest
from unittest import mock

from flask import request
from waitress import create_server

from fixtures import make_service
from helpers import TEST_API_TOKEN
from sentinel import web
from sentinel.auth import bearer_allowed
from sentinel.upgrade import signing
from sentinel.web.common import uploaded_csv_text


class ServerLimitsTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service()
        self.addCleanup(self.service.db.close)
        self.service.config.web.deploy_token = "synthetic-deploy-" * 3
        self.app = web.create_app(self.service)
        self.resource_calls = 0

        @self.app.post("/api/resource-test")
        @bearer_allowed
        def resource_test():
            self.resource_calls += 1
            return {"bytes": len(request.get_data())}

        self.servers = []
        self.threads = []
        self.stop = threading.Event()
        self.errors = []
        self.addCleanup(self.close)
        for name, value in (("MAX_REQUEST_BODY", 128),
                            ("MAX_ORDINARY_BODY", 32),
                            ("MAX_REQUEST_HEADERS", 1024)):
            patch = mock.patch.object(web, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.app.config["MAX_CONTENT_LENGTH"] = 128

        def serve(app, **kwargs):
            server = create_server(app, map={}, **kwargs)
            self.port = int(server.effective_port)
            self.servers.append(server)
            def run():
                try:
                    while not self.stop.is_set():
                        server.asyncore.loop(timeout=1, map=server._map, count=1)
                except Exception as exc:
                    self.errors.append(exc)
                finally:
                    # Close on the listener thread, outside select(), rather
                    # than invalidating its handles from the test thread.
                    for channel in list(server._map.values()):
                        channel.close()
            thread = threading.Thread(target=run)
            thread.start()
            self.threads.append(thread)

        with mock.patch.object(web, "create_app", return_value=self.app), \
                mock.patch("waitress.serve", side_effect=serve):
            web.run_server(self.service, "127.0.0.1", 0)

    def close(self):
        self.stop.set()
        # The one-second select timeout observes stop without a cross-thread
        # wake-up racing the listener's own trigger close.
        for thread in self.threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        for server in self.servers:
            server.task_dispatcher.shutdown()
        self.assertEqual(self.errors, [])

    def post(self, body, path="/api/resource-test", *, chunked=False, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", path, body=iter([body]) if chunked else body,
                     headers=headers or {"Authorization": f"Bearer {TEST_API_TOKEN}"},
                     encode_chunked=chunked)
        response = conn.getresponse()
        return response.status, response.read()

    def test_actual_server_rejects_oversize_declared_length_before_body(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/api/resource-test")
        conn.putheader("Authorization", f"Bearer {TEST_API_TOKEN}")
        conn.putheader("Content-Length", "129")
        # Waitress rejects the headers before reading this oversized body.
        # Sending it after that rejection can reset the connection on Windows.
        conn.endheaders()
        response = conn.getresponse()
        self.assertEqual(response.status, 413)
        self.assertIn(b"exceeds max_body of 128", response.read())
        self.assertEqual(self.resource_calls, 0)

    def test_actual_server_caps_chunked_uploads(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/api/resource-test")
        conn.putheader("Authorization", f"Bearer {TEST_API_TOKEN}")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        # Waitress counts chunk framing toward the received-byte cap. Send
        # exactly 128 bytes, leaving no excess unread data on a rejected socket.
        # Do not send the terminal zero chunk after its streaming rejection:
        # http.client's later write can reset the connection on Windows.
        chunk = b"7a\r\n" + b"x" * 122 + b"\r\n"
        self.assertEqual(len(chunk), 128)
        conn.send(chunk)
        response = conn.getresponse()
        self.assertEqual(response.status, 413)
        self.assertIn(b"exceeds max_body of 128", response.read())
        self.assertEqual(self.resource_calls, 0)

    def test_ordinary_flask_body_limit_is_lower_than_package_limit(self):
        self.assertEqual(self.post(b"x" * 32)[0], 200)
        self.assertEqual(self.post(b"x" * 33)[0], 413)
        self.assertEqual(self.resource_calls, 1)

    def test_ordinary_limit_also_applies_when_route_does_not_read_body(self):
        for chunked in (False, True):
            with self.subTest(chunked=chunked):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                self.addCleanup(conn.close)
                conn.request("GET", "/api/status",
                             body=iter([b"x" * 33]) if chunked else b"x" * 33,
                             headers={"Authorization": f"Bearer {TEST_API_TOKEN}"},
                             encode_chunked=chunked)
                response = conn.getresponse()
                self.assertEqual(response.status, 413)
                response.read()

    def test_missing_or_stale_deploy_header_does_not_read_application_body(self):
        stale = signing.make_header(self.service.config.web.deploy_token,
                                    "POST", "/api/admin/upgrade/stage", b"x", now=1)
        for header in ("missing", stale):
            with self.subTest(header=header), \
                    mock.patch("flask.wrappers.Request.get_data",
                               side_effect=AssertionError("body copied")):
                status, _ = self.post(b"x", "/api/admin/upgrade/stage",
                                      headers={signing.HEADER: header})
                self.assertEqual(status, 401)

    def test_cleanup_after_listener_has_already_closed_its_trigger(self):
        # Force the listener to finish before unittest invokes close().
        # A cleanup wake-up write would target an already closed trigger.
        self.stop.set()
        for thread in self.threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertTrue(all(not server._map for server in self.servers))


class CsvLimitsTests(unittest.TestCase):
    def test_csv_reads_one_byte_past_limit_and_never_decodes_oversize(self):
        service = make_service()
        self.addCleanup(service.db.close)
        app = web.create_app(service)
        from werkzeug.exceptions import RequestEntityTooLarge
        with mock.patch("sentinel.web.limits.MAX_CSV_BYTES", 8):
            with app.test_request_context("/", method="POST", data={
                    "file": (io.BytesIO(b"a" * 9), "test.csv")}):
                with self.assertRaises(RequestEntityTooLarge):
                    uploaded_csv_text()
            with app.test_request_context("/", method="POST", data={
                    "file": (io.BytesIO(b"a" * 8), "test.csv")}):
                self.assertEqual(uploaded_csv_text(), "a" * 8)
