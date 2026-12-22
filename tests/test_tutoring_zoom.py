"""The tutoring monitor's Zoom client (#375): S2S OAuth and minimisation.

No network: a fake transport plays Zoom, and a fake clock moves the token's
hour along.
"""

import base64
import io
import json
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

from sentinel.config import ZoomConfig
from sentinel.tutoring.zoom import ParticipantKeys, TutoringZoomClient
from sentinel.zoom import (API_BASE, DEFAULT_RETRY_AFTER_SEC,
                           TOKEN_EXPIRY_MARGIN_SEC, TOKEN_URL, ZoomError,
                           ZoomNotFound, ZoomRateLimited, _retry_after,
                           encode_meeting_uuid, parse_zoom_time)


class FakeZoom:
    """A scripted transport (`sentinel.http.call`'s shape). `routes` maps a path (API) or "token" to a list of
    (status, body, headers) answers, consumed in order; the last repeats."""

    def __init__(self):
        self.requests = []
        self.routes = {"token": [(200, {"access_token": "tok-1",
                                        "token_type": "bearer",
                                        "expires_in": 3600}, {})]}

    def answer(self, key, status, body, headers=None):
        self.routes.setdefault(key, []).append((status, body, headers or {}))

    def __call__(self, method, url, *, headers=None, data=None, timeout=None):
        request = Request(url, data=data, headers=headers or {}, method=method)
        self.requests.append(request)
        key = "token" if url.startswith(TOKEN_URL) else \
            urlsplit(url).path[len(urlsplit(API_BASE).path):]
        answers = self.routes.get(key)
        if not answers:
            raise HTTPError(url, 404, "Not Found", {},
                            io.BytesIO(b'{"code": 3001, "message": "nope"}'))
        status, body, headers = answers[0] if len(answers) == 1 \
            else answers.pop(0)
        raw = json.dumps(body).encode()
        if status >= 400:
            raise HTTPError(url, status, "err", headers, io.BytesIO(raw))
        return status, headers, raw

    def api_requests(self):
        return [r for r in self.requests if not r.full_url.startswith(TOKEN_URL)]

    def token_requests(self):
        return [r for r in self.requests if r.full_url.startswith(TOKEN_URL)]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def client(fake, clock=None):
    return TutoringZoomClient("acct-1", "client-1", "secret-1",
                              transport=fake, clock=clock or Clock())


class TokenTests(unittest.TestCase):
    def test_the_token_request_is_s2s_account_credentials(self):
        fake = FakeZoom()
        fake.answer("/metrics/meetings/123456789", 200, {"start_time": "2026-10-05T18:00:00Z"})
        client(fake).live_meeting("123456789")
        req = fake.token_requests()[0]
        self.assertEqual(req.get_method(), "POST")
        query = parse_qs(urlsplit(req.full_url).query)
        self.assertEqual(query, {"grant_type": ["account_credentials"],
                                 "account_id": ["acct-1"]})
        basic = req.get_header("Authorization")
        self.assertEqual(basic, "Basic " + base64.b64encode(
            b"client-1:secret-1").decode())
        api = fake.api_requests()[0]
        self.assertEqual(api.get_header("Authorization"), "Bearer tok-1")

    def test_the_token_is_cached_for_its_hour(self):
        fake, clock = FakeZoom(), Clock()
        fake.answer("/metrics/meetings/123456789", 200, {"start_time": "2026-10-05T18:00:00Z"})
        zoom = client(fake, clock)
        for _ in range(5):
            zoom.live_meeting("123456789")
        clock.t += 3600 - TOKEN_EXPIRY_MARGIN_SEC - 1
        zoom.live_meeting("123456789")
        self.assertEqual(zoom.token_requests, 1)

    def test_it_is_refetched_shortly_before_expiry(self):
        fake, clock = FakeZoom(), Clock()
        fake.routes["token"] = [
            (200, {"access_token": "tok-1", "expires_in": 3600}, {}),
            (200, {"access_token": "tok-2", "expires_in": 3600}, {})]
        fake.answer("/metrics/meetings/123456789", 200, {"start_time": "2026-10-05T18:00:00Z"})
        zoom = client(fake, clock)
        zoom.live_meeting("123456789")
        clock.t += 3600 - TOKEN_EXPIRY_MARGIN_SEC
        zoom.live_meeting("123456789")
        self.assertEqual(zoom.token_requests, 2)
        self.assertEqual(fake.api_requests()[-1].get_header("Authorization"),
                         "Bearer tok-2")

    def test_a_401_refreshes_the_token_once_and_retries(self):
        fake = FakeZoom()
        fake.routes["token"] = [
            (200, {"access_token": "tok-1", "expires_in": 3600}, {}),
            (200, {"access_token": "tok-2", "expires_in": 3600}, {})]
        fake.answer("/past_meetings/123456789/instances", 401,
                    {"code": 124, "message": "Invalid access token."})
        fake.answer("/past_meetings/123456789/instances", 200,
                    {"meetings": []})
        zoom = client(fake)
        self.assertEqual(zoom.past_instances("123456789"), [])
        self.assertEqual(zoom.token_requests, 2)
        self.assertEqual([r.get_header("Authorization")
                          for r in fake.api_requests()],
                         ["Bearer tok-1", "Bearer tok-2"])

    def test_a_second_401_is_an_error_not_a_loop(self):
        fake = FakeZoom()
        fake.answer("/past_meetings/123456789/instances", 401,
                    {"code": 124, "message": "Invalid access token."})
        zoom = client(fake)
        with self.assertRaises(ZoomError) as ctx:
            zoom.past_instances("123456789")
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(fake.api_requests()), 2)

    def test_refused_credentials_name_the_config_but_not_the_secret(self):
        fake = FakeZoom()
        fake.routes["token"] = [(400, {"reason": "Invalid client_id or "
                                       "client_secret", "error":
                                       "invalid_client"}, {})]
        with self.assertRaises(ZoomError) as ctx:
            client(fake).past_instances("123456789")
        message = str(ctx.exception)
        self.assertIn("zoom block", message)
        self.assertNotIn("secret-1", message)
        self.assertEqual(fake.api_requests(), [])

    def test_from_config(self):
        zoom = TutoringZoomClient.from_config(ZoomConfig("a", "b", "c"))
        self.assertEqual((zoom.account_id, zoom.client_id,
                          zoom.client_secret), ("a", "b", "c"))


class ErrorTests(unittest.TestCase):
    def test_429_carries_retry_after(self):
        fake = FakeZoom()
        fake.answer("/past_meetings/123456789/instances", 429,
                    {"code": 429, "message": "Too many requests"},
                    {"Retry-After": "37"})
        with self.assertRaises(ZoomRateLimited) as ctx:
            client(fake).past_instances("123456789")
        self.assertEqual(ctx.exception.retry_after_sec, 37)

    def test_retry_after_forms(self):
        self.assertEqual(_retry_after("12"), 12)
        self.assertEqual(_retry_after(None), DEFAULT_RETRY_AFTER_SEC)
        self.assertEqual(_retry_after("soon"), DEFAULT_RETRY_AFTER_SEC)

    def test_404_and_not_found_codes(self):
        fake = FakeZoom()
        fake.answer("/past_meetings/111111111/instances", 404,
                    {"code": 3001, "message": "Meeting does not exist"})
        fake.answer("/past_meetings/222222222/instances", 400,
                    {"code": 3001, "message": "Meeting does not exist"})
        zoom = client(fake)
        for mid in ("111111111", "222222222"):
            with self.assertRaises(ZoomNotFound):
                zoom.past_instances(mid)

    def test_other_failures_are_zoom_errors(self):
        fake = FakeZoom()
        fake.answer("/past_meetings/123456789/instances", 400,
                    {"code": 4711, "message": "Invalid access token, does "
                                              "not contain scopes"})
        with self.assertRaises(ZoomError) as ctx:
            client(fake).past_instances("123456789")
        self.assertNotIsInstance(ctx.exception, ZoomNotFound)
        self.assertIn("4711", str(ctx.exception))

    def test_unreachable(self):
        def opener(method, url, **kwargs):
            raise URLError("no route to host")
        with self.assertRaises(ZoomError) as ctx:
            client(opener).past_instances("123456789")
        self.assertIn("unreachable", str(ctx.exception))


# What Zoom sends about a participant: plenty that must never be kept.
PERSONAL = {
    "id": "user-id-abc", "user_id": "16778240", "participant_user_id": "pu-1",
    "user_name": "Student Name", "name": "Student Name",
    "email": "student@example.org", "user_email": "student@example.org",
    "ip_address": "203.0.113.9", "location": "Shoreview (US)",
    "device": "Windows", "network_type": "Wifi", "pc_name": "STUDENT-PC",
    "mac_addr": "00:11:22:33:44:55", "registrant_id": "reg-1",
    "leave_reason": "Student Name left the meeting. Reason: left",
    "customer_key": "ck", "participant_uuid": "uuid-p",
}


def participant(join, leave=None, **fields):
    record = dict(PERSONAL)
    record.update(fields)
    record["join_time"] = join
    if leave:
        record["leave_time"] = leave
    return record


class MinimisationTests(unittest.TestCase):
    def test_participant_reads_keep_times_and_an_opaque_key_only(self):
        fake = FakeZoom()
        fake.answer("/report/meetings/abc%3D%3D/participants", 200, {
            "participants": [
                participant("2026-10-05T18:01:00Z", "2026-10-05T18:30:00Z"),
                participant("2026-10-05T18:32:00Z", "2026-10-05T19:10:00Z"),
                participant("2026-10-05T18:05:00Z", "2026-10-05T19:12:00Z",
                            participant_user_id="pu-2", name="Tutor"),
            ], "next_page_token": ""})
        keys = ParticipantKeys()
        segments = client(fake).report_participants("abc==", keys)
        self.assertEqual(len(segments), 3)
        for segment in segments:
            self.assertEqual(len(segment), 3)
            key, joined, left = segment
            self.assertRegex(key, r"^p\d+$")
            self.assertIsInstance(joined, datetime)
            self.assertIsInstance(left, datetime)
        # The same person rejoining keeps their key; another person does not.
        self.assertEqual(segments[0][0], segments[1][0])
        self.assertNotEqual(segments[0][0], segments[2][0])
        flat = repr(segments)
        for value in PERSONAL.values():
            self.assertNotIn(value, flat)
        self.assertNotIn("Tutor", flat)

    def test_guests_without_a_user_id_are_told_apart_by_name(self):
        fake = FakeZoom()
        guest = {"join_time": "2026-10-05T18:01:00Z",
                 "leave_time": "2026-10-05T18:10:00Z"}
        fake.answer("/report/meetings/abc/participants", 200, {
            "participants": [dict(guest, name="Guest A", user_id="1"),
                             dict(guest, name="Guest A", user_id="2"),
                             dict(guest, name="Guest B", user_id="3"),
                             dict(guest)]})
        segments = client(fake).report_participants("abc", ParticipantKeys())
        keys = [k for k, _j, _l in segments]
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(len(set(keys)), 3)

    def test_known_waiting_room_records_are_excluded(self):
        fake = FakeZoom()
        fake.answer("/metrics/meetings/123456789/participants", 200, {
            "participants": [
                participant("2026-10-05T18:01:00Z", status="in_meeting"),
                participant("2026-10-05T18:02:00Z", status="in_waiting_room",
                            participant_user_id="pu-9"),
            ]})
        segments = client(fake).live_participants("123456789",
                                                  ParticipantKeys())
        self.assertEqual(len(segments), 1)
        self.assertIsNone(segments[0][2])     # still in the meeting

    def test_meeting_reads_keep_start_end_and_count_only(self):
        fake = FakeZoom()
        fake.answer("/metrics/meetings/123456789", 200, {
            "uuid": "u", "id": 123456789, "topic": "Algebra with Student Name",
            "host": "Tutor Name", "email": "tutor@example.org",
            "start_time": "2026-10-05T18:02:00Z", "participants": 3,
            "has_pstn": False})
        live = client(fake).live_meeting("123456789")
        self.assertEqual(set(live), {"start", "end", "participants"})
        self.assertEqual(live["participants"], 3)
        self.assertIsNone(live["end"])
        self.assertNotIn("Student", repr(live))

    def test_pagination_is_followed_and_bounded(self):
        fake = FakeZoom()
        fake.routes["/report/meetings/abc/participants"] = [
            (200, {"participants": [participant("2026-10-05T18:01:00Z")],
                   "next_page_token": "page2"}, {}),
            (200, {"participants": [participant("2026-10-05T18:02:00Z",
                                                participant_user_id="x")],
                   "next_page_token": ""}, {})]
        segments = client(fake).report_participants("abc", ParticipantKeys())
        self.assertEqual(len(segments), 2)
        second = fake.api_requests()[-1].full_url
        self.assertIn("next_page_token=page2", second)
        self.assertIn("page_size=300", second)

    def test_an_endless_page_token_is_incomplete_not_an_empty_roster(self):
        fake = FakeZoom()
        fake.answer("/report/meetings/abc/participants", 200, {
            "participants": [], "next_page_token": "again"})
        with self.assertRaisesRegex(ZoomError, "pagination token repeated"):
            client(fake).report_participants("abc", ParticipantKeys())
        self.assertEqual(len(fake.api_requests()), 2)


class ReadTests(unittest.TestCase):
    def test_live_meeting_404_is_not_live(self):
        self.assertIsNone(client(FakeZoom()).live_meeting("123456789"))
        with self.assertRaisesRegex(ZoomError, "disappeared"):
            client(FakeZoom()).live_participants("123456789", ParticipantKeys())

    def test_live_meeting_asks_for_the_live_type(self):
        fake = FakeZoom()
        fake.answer("/metrics/meetings/123456789", 200,
                    {"start_time": "2026-10-05T18:02:00Z"})
        client(fake).live_meeting("123456789")
        self.assertIn("type=live", fake.api_requests()[0].full_url)

    def test_past_instances(self):
        fake = FakeZoom()
        fake.answer("/past_meetings/123456789/instances", 200, {"meetings": [
            {"uuid": "a==", "start_time": "2026-10-05T18:00:00Z"}]})
        self.assertEqual(client(fake).past_instances("123456789"), [
            {"uuid": "a==", "start": datetime(2026, 10, 5, 18, 0,
                                              tzinfo=timezone.utc)}])

    def test_report_meeting_not_ready_is_none(self):
        self.assertIsNone(client(FakeZoom()).report_meeting("abc"))
        fake = FakeZoom()
        fake.answer("/report/meetings/abc", 200, {
            "start_time": "2026-10-05T18:00:00Z",
            "end_time": "2026-10-05T19:00:00Z", "participants_count": 4,
            "user_name": "Tutor", "user_email": "t@example.org"})
        report = client(fake).report_meeting("abc")
        self.assertEqual(report["participants"], 4)
        self.assertEqual(set(report), {"start", "end", "participants"})

    def test_uuid_encoding(self):
        self.assertEqual(encode_meeting_uuid("abc=="), "abc%3D%3D")
        self.assertEqual(encode_meeting_uuid("a/bc"), "a%2Fbc")
        # A leading slash or a double slash: encoded twice.
        self.assertEqual(encode_meeting_uuid("/abc"), "%252Fabc")
        self.assertEqual(encode_meeting_uuid("ab//c"), "ab%252F%252Fc")

    def test_double_encoded_uuid_reaches_the_path(self):
        fake = FakeZoom()
        client(fake).report_meeting("/abc")
        self.assertTrue(fake.api_requests()[0].full_url.endswith(
            "/report/meetings/%252Fabc"))

    def test_parse_zoom_time(self):
        self.assertEqual(parse_zoom_time("2026-10-05T18:00:00Z"),
                         datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(parse_zoom_time("2026-10-05T14:00:00-04:00"),
                         datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(parse_zoom_time("2026-10-05T18:00:00"),
                         datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc))
        for bad in (None, "", "soon", 12):
            self.assertIsNone(parse_zoom_time(bad))


if __name__ == "__main__":
    unittest.main()
