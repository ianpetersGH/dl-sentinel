"""Shared Zoom contracts, with fake HTTP only and deterministic interleavings."""
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from sentinel.farend import FarEndZoomClient
from sentinel.tutoring.zoom import ParticipantKeys, TutoringZoomClient
from sentinel.zoom import (MAX_PAGES, TOKEN_URL, ZoomClient, ZoomError,
                           ZoomIncomplete, ZoomRateLimited, _retry_after)
from test_tutoring_zoom import Clock, FakeZoom


class CoordinationTests(unittest.TestCase):
    def clients(self, transport, clock=None, classes=(ZoomClient, TutoringZoomClient,
                                                     FarEndZoomClient)):
        clock = clock or Clock()
        return [cls("account", "client", "synthetic-secret", transport=transport,
                    clock=clock) for cls in classes]

    def test_production_defaults_share_account_but_not_different_credentials(self):
        a, b = ZoomClient("account", "app", "secret"), TutoringZoomClient(
            "account", "app", "secret")
        c = ZoomClient("account", "other-app", "other-secret")
        d = ZoomClient("other-account", "app", "secret")
        self.assertIs(a.coordinator, b.coordinator)
        self.assertIs(a._token_state, b._token_state)
        self.assertIs(a.coordinator, c.coordinator)
        self.assertIsNot(a._token_state, c._token_state)
        self.assertIsNot(a.coordinator, d.coordinator)

    def test_simultaneous_refresh_fetches_one_token(self):
        token_entered, second_waiting, release = (threading.Event() for _ in range(3))
        fake = FakeZoom()
        fake.answer("/meetings/123", 200, {"id": 123})

        def transport(method, url, **kwargs):
            if url.startswith(TOKEN_URL):
                token_entered.set()
                self.assertTrue(release.wait(5))
            return fake(method, url, **kwargs)

        a, b = self.clients(transport, classes=(ZoomClient, TutoringZoomClient))
        original_lock = a._token_state.lock

        class SignalLock:
            def __enter__(self):
                if not original_lock.acquire(blocking=False):
                    second_waiting.set()
                    original_lock.acquire()

            def __exit__(self, *args):
                original_lock.release()

        a._token_state.lock = SignalLock()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(a.request, "GET", "/meetings/123")
            self.assertTrue(token_entered.wait(5))
            second = pool.submit(b.request, "GET", "/meetings/123")
            try:
                self.assertTrue(second_waiting.wait(5))
            finally:
                release.set()
            self.assertEqual(first.result(5), {"id": 123})
            self.assertEqual(second.result(5), {"id": 123})
        self.assertEqual(len(fake.token_requests()), 1)

    def test_late_401_cannot_invalidate_a_newer_shared_token(self):
        old_requests = threading.Barrier(2)
        refreshed = threading.Event()
        counts = {"token": 0}
        lock = threading.Lock()

        def transport(method, url, *, headers, **kwargs):
            if url.startswith(TOKEN_URL):
                with lock:
                    counts["token"] += 1
                    n = counts["token"]
                if n == 2:
                    refreshed.set()
                return 200, {}, json.dumps({"access_token": f"token-{n}",
                                             "expires_in": 3600}).encode()
            if headers["Authorization"] == "Bearer token-1":
                old_requests.wait(5)
                if url.endswith("/late"):
                    self.assertTrue(refreshed.wait(5))
                return 401, {}, b'{"code":124}'
            return 200, {}, b'{"ok":true}'

        a, b = self.clients(transport, classes=(ZoomClient, TutoringZoomClient))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(a.request, "GET", "/meetings/early"),
                       pool.submit(b.request, "GET", "/meetings/late")]
            self.assertEqual([f.result(5) for f in results], [{"ok": True}] * 2)
        self.assertEqual(counts["token"], 2)

    def test_shared_heavy_backoff_preserves_light_and_other_account_traffic(self):
        fake, clock = FakeZoom(), Clock()
        fake.answer("/metrics/meetings/123", 429, {},
                    {"retry-after": "7", "x-ratelimit-category": "Heavy"})
        fake.answer("/report/meetings/abc", 200, {"start_time": "2026-12-04T15:00:00Z"})
        fake.answer("/meetings/123", 200, {"id": 123})
        a, b, c = self.clients(fake, clock)
        with self.assertRaises(ZoomRateLimited):
            c.meeting_live("123")
        before = len(fake.api_requests())
        with self.assertRaises(ZoomRateLimited) as error:
            b.report_meeting("abc")
        self.assertEqual(error.exception.retry_after_sec, 7)
        self.assertEqual(len(fake.api_requests()), before)
        self.assertEqual(a.request("GET", "/meetings/123"), {"id": 123})
        other = ZoomClient("other-account", "client", "secret", transport=fake, clock=clock)
        self.assertIsNotNone(other.request("GET", "/report/meetings/abc"))
        clock.t += 7
        self.assertIsNotNone(b.report_meeting("abc"))

    def test_account_quota_is_shared_across_different_apps(self):
        fake, clock = FakeZoom(), Clock()
        a = ZoomClient("account", "a", "secret-a", transport=fake, clock=clock)
        b = ZoomClient("account", "b", "secret-b", transport=fake, clock=clock)
        fake.answer("/metrics/meetings/123", 429, {}, {"Retry-After": "3"})
        with self.assertRaises(ZoomRateLimited):
            a.request("GET", "/metrics/meetings/123")
        with self.assertRaises(ZoomRateLimited):
            b.request("GET", "/metrics/meetings/456")
        self.assertEqual(len(fake.token_requests()), 1)

    def test_daily_heavy_and_resource_intensive_share_a_gate(self):
        fake, clock = FakeZoom(), Clock()
        zoom = self.clients(fake, clock)[0]
        zoom.coordinator.learn_category("GET", "/heavy/report", "Resource-intensive")
        fake.answer("/metrics/meetings/123", 429, {}, {
            "Retry-After": "300", "X-RateLimit-Type": "Daily-limit"})
        with self.assertRaises(ZoomRateLimited):
            zoom.request("GET", "/metrics/meetings/123")
        with self.assertRaises(ZoomRateLimited):
            zoom.request("GET", "/heavy/report")
        self.assertEqual(len(fake.api_requests()), 1)

    def test_oauth_backoff_does_not_block_another_apps_valid_token(self):
        fake, clock = FakeZoom(), Clock()
        a = ZoomClient("account", "a", "secret-a", transport=fake, clock=clock)
        b = ZoomClient("account", "b", "secret-b", transport=fake, clock=clock)
        fake.answer("/meetings/123", 200, {})
        b.request("GET", "/meetings/123")
        fake.routes["token"] = [(429, {}, {"Retry-After": "10"})]
        with self.assertRaises(ZoomRateLimited):
            a.request("GET", "/meetings/123")
        self.assertEqual(b.request("GET", "/meetings/123"), {})
        with self.assertRaises(ZoomRateLimited):
            a.request("GET", "/meetings/123")
        self.assertEqual(len(fake.token_requests()), 2)

    def test_retry_after_accepts_dates_reset_and_bounds(self):
        now = datetime(2026, 12, 4, 15, tzinfo=timezone.utc).timestamp()
        for header in ("2026-12-04T15:00:07Z", "Fri, 04 Dec 2026 15:00:07 GMT", "6.5"):
            self.assertEqual(_retry_after(header, wall_now=now), 7)
        self.assertEqual(_retry_after(None, wall_now=now, reset=str(now + 9)), 9)
        self.assertEqual(_retry_after("-99"), 1)
        self.assertEqual(_retry_after("999999999999"), 7 * 86400)
        self.assertEqual(_retry_after("nan"), 60)

    def test_host_write_backoff_preserves_reads_and_another_hosts_creation(self):
        for headers in ({"Retry-After": "60"}, {"Retry-After": "60",
                        "X-RateLimit-Type": "Daily-limit", "X-RateLimit-Limit": "100"}):
            with self.subTest(headers=headers):
                fake, clock = FakeZoom(), Clock()
                a, b, _c = self.clients(fake, clock)
                fake.answer("/users/a@example.invalid/meetings", 429, {}, headers)
                fake.answer("/users/b@example.invalid/meetings", 201, {"id": 2})
                fake.answer("/meetings/123", 200, {"id": 123})
                with self.assertRaises(ZoomRateLimited):
                    a.request("POST", "/users/a@example.invalid/meetings", body={})
                before = len(fake.api_requests())
                with self.assertRaises(ZoomRateLimited):
                    b.request("POST", "/users/a@example.invalid/meetings", body={})
                self.assertEqual(len(fake.api_requests()), before)
                self.assertEqual(a.request("GET", "/meetings/123"), {"id": 123})
                self.assertEqual(b.request("POST", "/users/b@example.invalid/meetings", body={}), {"id": 2})

    def test_stated_account_light_qps_still_gates_all_light_calls(self):
        fake = FakeZoom()
        a, b, _c = self.clients(fake)
        fake.answer("/users/a/meetings", 429, {}, {"Retry-After": "3",
                    "X-RateLimit-Category": "Light", "X-RateLimit-Type": "QPS"})
        with self.assertRaises(ZoomRateLimited):
            a.request("POST", "/users/a/meetings", body={})
        with self.assertRaises(ZoomRateLimited):
            b.request("GET", "/meetings/123")
        self.assertEqual(len(fake.api_requests()), 1)

    def test_post_transport_failure_is_not_retried(self):
        fake = FakeZoom()
        posts = []

        def transport(method, url, **kwargs):
            if not url.startswith(TOKEN_URL):
                posts.append(url)
                raise OSError("ambiguous result")
            return fake(method, url, **kwargs)

        zoom = self.clients(transport)[0]
        with self.assertRaises(ZoomError):
            zoom.request("POST", "/users/teacher@example.invalid/meetings", body={})
        self.assertEqual(len(posts), 1)


class CompleteEvidenceTests(unittest.TestCase):
    def test_missing_or_malformed_list_is_not_absence(self):
        for body in ({}, {"participants": None}, {"participants": {}}, []):
            with self.subTest(body=body):
                fake = FakeZoom()
                fake.answer("/metrics/meetings/123/participants", 200, body)
                zoom = FarEndZoomClient("a", "b", "c", transport=fake, clock=Clock())
                with self.assertRaises(ZoomIncomplete):
                    zoom.live_sip_participants("123")

    def test_falsey_non_string_pagination_tokens_are_not_completion(self):
        for token in (0, False, [], {}):
            with self.subTest(token=token):
                fake = FakeZoom()
                fake.answer("/metrics/meetings/123/participants", 200,
                            {"participants": [], "next_page_token": token})
                zoom = FarEndZoomClient("a", "b", "c", transport=fake, clock=Clock())
                with self.assertRaises(ZoomIncomplete):
                    zoom.live_sip_participants("123")

    def test_page_limit_is_not_partial_success(self):
        fake = FakeZoom()
        fake.routes["/report/meetings/abc/participants"] = [
            (200, {"participants": [], "next_page_token": f"p{i}"}, {})
            for i in range(MAX_PAGES)]
        zoom = TutoringZoomClient("a", "b", "c", transport=fake, clock=Clock())
        with self.assertRaisesRegex(ZoomIncomplete, "exceeded"):
            zoom.report_participants("abc", ParticipantKeys())
        self.assertEqual(len(fake.api_requests()), MAX_PAGES)

    def test_later_page_failure_does_not_return_earlier_rows(self):
        for status in (404, 500):
            with self.subTest(status=status):
                fake = FakeZoom()
                fake.routes["/metrics/meetings/123/participants"] = [
                    (200, {"participants": [{"device": "H.323/SIP", "status": "in_meeting"}],
                           "next_page_token": "p2"}, {}), (status, {}, {})]
                zoom = FarEndZoomClient("a", "b", "c", transport=fake, clock=Clock())
                with self.assertRaises(ZoomError):
                    zoom.live_sip_participants("123")
