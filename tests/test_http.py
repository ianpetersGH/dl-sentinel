"""sentinel.http: the one urlopen call every client shares."""

import io
import ssl
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError

from sentinel import http


class _Response(io.BytesIO):
    status = 201
    headers = {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class CallTests(unittest.TestCase):
    def test_oversized_codec_and_pexip_replies_remain_transport_failures(self):
        from sentinel.codec import CodecClient, CodecTransportError
        from sentinel.config import DeviceConfig, PexipConfig
        from sentinel.pexip import PexipClient, PexipError
        error = http.ResponseTooLarge("response exceeds limit")
        codec = CodecClient()
        device = DeviceConfig(name="synthetic", school="test", ip="192.0.2.10")
        with mock.patch("sentinel.codec.socket.create_connection"), \
                mock.patch.object(codec, "_request_once", side_effect=error) as request:
            with self.assertRaisesRegex(CodecTransportError, "https:.*response exceeds.*http:"):
                codec.fetch_status_xml(device)
        self.assertEqual(request.call_count, 2)
        pexip = PexipClient(PexipConfig(address="https://pexip.invalid", username="u", password="p"))
        with mock.patch("sentinel.pexip.call", side_effect=error) as request:
            with self.assertRaisesRegex(PexipError, "response exceeds"):
                pexip._request("POST", "/command", retry=False)
        request.assert_called_once()

    def test_error_body_is_bounded_and_original_response_is_closed(self):
        response = _Response(b"too much error data")
        error = HTTPError("https://node.example/api/x", 500, "bad", {}, response)
        with self.assertRaises(http.ResponseTooLarge):
            self._call(mock.Mock(side_effect=error), max_bytes=5)
        self.assertTrue(response.closed)

    def _call(self, opener, **kwargs):
        with mock.patch.object(http, "urlopen", opener):
            return http.call("POST", "https://node.example/api/x",
                             headers={"Authorization": "Basic abc"},
                             data=b"{}", timeout=7, **kwargs)

    def test_returns_status_headers_and_body(self):
        seen = {}

        def opener(req, data=None, timeout=None, context=None):
            seen.update(req=req, data=data, timeout=timeout, context=context)
            return _Response(b'{"ok": true}')

        status, headers, body = self._call(opener)
        self.assertEqual((status, body), (201, b'{"ok": true}'))
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(seen["req"].get_method(), "POST")
        self.assertEqual(seen["req"].get_header("Authorization"), "Basic abc")
        self.assertEqual((seen["data"], seen["timeout"]), (b"{}", 7))
        context = seen["context"]               # verifying, plus our roots
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_verify_false_uses_the_unverified_context(self):
        seen = {}

        def opener(req, data=None, timeout=None, context=None):
            seen["context"] = context
            return _Response(b"")

        self._call(opener, verify=False)
        self.assertIs(seen["context"], http.unverified_context())
        self.assertEqual(seen["context"].verify_mode, ssl.CERT_NONE)
        self.assertFalse(seen["context"].check_hostname)

    def test_an_error_status_raises_with_its_body(self):
        def opener(req, data=None, timeout=None, context=None):
            raise HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"later"))

        with self.assertRaises(HTTPError) as ctx:
            self._call(opener)
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(ctx.exception.read(), b"later")

    def test_bounded_reads_accept_the_limit_and_close_an_oversized_response(self):
        for body in (b"", b"12345678", b"123456789 and more"):
            with self.subTest(body=body):
                response = _Response(body)
                response.read = mock.Mock(wraps=response.read)
                opener = mock.Mock(return_value=response)
                if len(body) > 8:
                    with self.assertRaisesRegex(http.ResponseTooLarge,
                                                "8 byte limit"):
                        self._call(opener, max_bytes=8)
                else:
                    self.assertEqual(self._call(opener, max_bytes=8)[2], body)
                response.read.assert_called_once_with(9)
                self.assertTrue(response.closed)

    def _no_follow(self, opened, **kwargs):
        seen = {}

        class Opener:
            def open(self, req, data=None, timeout=None):
                seen["req"] = req
                return opened(req)

        def build(*handlers):
            seen["handlers"] = handlers
            return Opener()

        with mock.patch.object(http, "build_opener", build), \
                mock.patch.object(http, "urlopen", None):
            result = http.call("GET", "https://api.example/x",
                               headers={"Authorization": "Bearer t"},
                               timeout=7, follow_redirects=False, **kwargs)
        return result, seen

    def test_without_following_a_redirect_comes_back_as_it_came(self):
        def opened(req):
            raise HTTPError(req.full_url, 302, "Found",
                            {"Location": "https://assets.example/1"},
                            io.BytesIO(b""))

        (status, headers, body), seen = self._no_follow(opened)
        self.assertEqual((status, body), (302, b""))
        self.assertEqual(headers["Location"], "https://assets.example/1")
        self.assertIn(http._NoRedirect, seen["handlers"])
        self.assertIsNone(http._NoRedirect().redirect_request(
            seen["req"], None, 302, "Found", {}, "https://assets.example/1"))

    def test_without_following_other_answers_are_unchanged(self):
        (status, _h, body), _seen = self._no_follow(
            lambda req: _Response(b"zip"))
        self.assertEqual((status, body), (201, b"zip"))

        def opened(req):
            raise HTTPError(req.full_url, 404, "Not Found", {},
                            io.BytesIO(b"{}"))

        with self.assertRaises(HTTPError):
            self._no_follow(opened)

    def test_bounded_reads_also_cover_no_follow_responses(self):
        for status in (200, 302):
            with self.subTest(status=status):
                response = _Response(b"123456789 and more")
                response.read = mock.Mock(wraps=response.read)

                def opened(req, status=status, response=response):
                    if status == 302:
                        raise HTTPError(req.full_url, 302, "Found", {}, response)
                    return response

                with self.assertRaises(http.ResponseTooLarge):
                    self._no_follow(opened, max_bytes=8)
                response.read.assert_called_once_with(9)
                self.assertTrue(response.closed)


if __name__ == "__main__":
    unittest.main()


class TrustRootTests(unittest.TestCase):
    """The roots shipped for the closings feeds (Valley News, Metro TV)."""

    def test_each_root_matches_its_fingerprint(self):
        import hashlib
        from sentinel import trust_roots
        self.assertEqual(len(trust_roots.ROOTS), 3)
        for name, fingerprint, pem in trust_roots.ROOTS:
            der = ssl.PEM_cert_to_DER_cert(pem)
            self.assertEqual(hashlib.sha256(der).hexdigest(), fingerprint,
                             name)

    def test_the_verified_context_trusts_them_and_still_checks(self):
        context = http.verified_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        # Some system roots have no commonName (OU-only subjects).
        subjects = {dict(item[0] for item in cert["subject"]).get(
                        "commonName") for cert in context.get_ca_certs()}
        self.assertTrue({"Amazon Root CA 1",
                         "Starfield Services Root Certificate Authority - G2",
                         "Starfield Root Certificate Authority - G2"}
                        <= subjects)

    def test_a_mac_python_without_a_ca_store_uses_the_os_bundle(self):
        empty = ssl.DefaultVerifyPaths(None, None, "", "", "", "")
        full = ssl.DefaultVerifyPaths("/x/cert.pem", None, "", "", "", "")
        with mock.patch.object(http.sys, "platform", "darwin"), \
                mock.patch.object(http.os.path, "isfile", return_value=True):
            with mock.patch.object(http.ssl, "get_default_verify_paths",
                                   return_value=empty):
                self.assertEqual(http._macos_bundle(), http.MACOS_BUNDLE)
            with mock.patch.object(http.ssl, "get_default_verify_paths",
                                   return_value=full):
                self.assertIsNone(http._macos_bundle())
        with mock.patch.object(http.sys, "platform", "win32"):
            self.assertIsNone(http._macos_bundle())

    def test_each_call_builds_a_fresh_context(self):
        self.assertIsNot(http.verified_context(), http.verified_context())


class RedirectBoundaryTests(unittest.TestCase):
    def server(self, routes):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                status, headers, body = routes[self.path]
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.addCleanup(close)
        return f"http://127.0.0.1:{server.server_port}", seen

    def test_real_redirect_cannot_forward_credentials_to_another_port(self):
        target, seen = self.server({"/secret": (200, {}, b"unexpected")})
        source, _ = self.server({"/": (302, {"Location": target + "/secret"}, b"")})
        with self.assertRaisesRegex(HTTPError, "cross-origin redirect refused"):
            http.call("GET", source + "/", timeout=3,
                      headers={"Authorization": "Bearer synthetic-only"})
        self.assertEqual(seen, [])

    def test_real_same_origin_redirect_retains_authorized_request(self):
        base, seen = self.server({"/": (302, {"Location": "/ok"}, b""),
                                  "/ok": (200, {}, b"ok")})
        self.assertEqual(http.call("GET", base + "/", timeout=3,
                         headers={"Authorization": "Bearer synthetic-only"})[2], b"ok")
        self.assertEqual(seen, [("/", "Bearer synthetic-only"),
                                ("/ok", "Bearer synthetic-only")])

    def test_real_redirect_body_is_bounded_before_following_the_hop(self):
        base, seen = self.server({"/": (302, {"Location": "/ok"}, b"x" * 10000),
                                  "/ok": (200, {}, b"ok")})
        with self.assertRaises(http.ResponseTooLarge):
            http.call("GET", base + "/", timeout=3, max_bytes=5)
        self.assertEqual([path for path, _ in seen], ["/"])

    def test_https_downgrade_and_private_target_are_refused(self):
        from urllib.request import Request
        for target in ("http://feed.example/data", "https://127.0.0.1/",
                       "https://10.0.0.1/", "https://[::1]/"):
            with self.subTest(target=target), self.assertRaises(HTTPError):
                http._SameOriginRedirect().redirect_request(
                    Request("https://feed.example/"), None, 302, "Found", {}, target)
