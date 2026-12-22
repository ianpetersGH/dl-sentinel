"""Zoom meeting scheduling (#372): request validation, the room-safe
settings check, the CRC string, the licensed-host gate, credentials, and
the two routes.

No network: test_tutoring_zoom's FakeZoom plays Zoom.
"""

import json
import unittest
from pathlib import Path
from unittest import mock

from sentinel.config import SentinelConfig, ZoomConfig
from sentinel.db import DB
from sentinel.destinations import parse_zoom_crc
from sentinel.service import SentinelService
from sentinel.timeutil import get_zone
from sentinel.zoom import ZoomClient, ZoomError
from sentinel.web import create_app
from sentinel.zoom_meetings import (ROOM_SAFE_SETTINGS, TYPE_RECURRING_NO_FIXED_TIME,
                                    TYPE_SCHEDULED, MeetingRequestError,
                                    ZoomMeetings, ZoomNotConfigured,
                                    meeting_request, meeting_view,
                                    settings_warnings)

from helpers import (TEST_API_TOKEN, TEST_CSRF_TOKEN, TEST_TUTORING_PASSWORD,
                     TEST_TUTORING_USER, authenticated_client,
                     make_test_web_config)
from test_tutoring_zoom import Clock, FakeZoom

TZ = "America/New_York"
TODAY = "2026-11-02"
HOST = "teacher@example.org"
BEARER = {"Authorization": f"Bearer {TEST_API_TOKEN}"}

# The service checks dates against the real local day; pin it so ONE_OFF's
# date stays in the future whenever the suite runs.
_today_patch = mock.patch("sentinel.zoom_meetings.local_today",
                          return_value=TODAY)


def setUpModule():
    _today_patch.start()


def tearDownModule():
    _today_patch.stop()

ONE_OFF = {"host_email": HOST, "topic": "Tech North Studio Room Zoom 2026-11-05",
           "date": "2026-11-05", "start_time": "08:30", "end_time": "10:00"}


def applied_settings(**overrides):
    settings = {key: wanted for key, (wanted, _why)
                in ROOM_SAFE_SETTINGS.items()}
    settings.update(overrides)
    return settings


def created(**overrides):
    """What Zoom answers a create with, start_url and all."""
    body = {"id": 81234567890, "topic": ONE_OFF["topic"],
            "type": TYPE_SCHEDULED, "start_time": "2026-11-05T13:30:00Z",
            "duration": 90, "timezone": TZ, "host_email": HOST,
            "join_url": "https://zoom.us/j/81234567890?pwd=abc",
            "start_url": "https://zoom.us/s/81234567890?zak=SECRET",
            "password": "Ab12cd", "h323_password": "445566",
            "settings": applied_settings()}
    body.update(overrides)
    return body


def zoom_config():
    config = SentinelConfig(timezone=TZ)
    config.zoom = ZoomConfig("z-acct", "z-client", "z-secret")
    return config


def licensed_fake(user_type=2, status="active"):
    fake = FakeZoom()
    fake.answer(f"/users/{HOST}", 200, {"type": user_type, "status": status})
    fake.answer(f"/users/{HOST}/meetings", 201, created())
    fake.answer("/meetings/81234567890", 200, created())
    return fake


def meetings(config, fake):
    def factory(creds, **kwargs):
        return ZoomClient(creds.account_id, creds.client_id,
                          creds.client_secret, transport=fake, clock=Clock(),
                          **kwargs)
    return ZoomMeetings(config, client_factory=factory)


class MeetingRequestTests(unittest.TestCase):
    def test_a_one_off_is_a_scheduled_meeting_at_its_local_time(self):
        host, payload = meeting_request(ONE_OFF, TZ, TODAY)
        self.assertEqual(host, HOST)
        self.assertEqual(payload["type"], TYPE_SCHEDULED)
        self.assertEqual(payload["start_time"], "2026-11-05T08:30:00")
        self.assertEqual(payload["timezone"], TZ)
        self.assertEqual(payload["duration"], 90)

    def test_every_create_forces_the_room_safe_settings(self):
        _host, payload = meeting_request(ONE_OFF, TZ, TODAY)
        self.assertEqual(payload["settings"], applied_settings())
        self.assertFalse(payload["settings"]["waiting_room"])
        self.assertEqual(payload["settings"]["encryption_type"],
                         "enhanced_encryption")

    def test_recurring_has_no_fixed_time(self):
        _host, payload = meeting_request(
            {"host_email": HOST, "topic": "French 3", "recurring": True},
            TZ, TODAY)
        self.assertEqual(payload["type"], TYPE_RECURRING_NO_FIXED_TIME)
        for key in ("start_time", "duration", "timezone"):
            self.assertNotIn(key, payload)

    def test_refusals(self):
        cases = [
            ({**ONE_OFF, "host_email": "teacher"}, "host_email"),
            ({**ONE_OFF, "host_email": None}, "host_email"),
            ({**ONE_OFF, "topic": "  "}, "topic is required"),
            ({**ONE_OFF, "topic": "x" * 201}, "too long"),
            ({**ONE_OFF, "date": "11/05/2026"}, "YYYY-MM-DD"),
            ({**ONE_OFF, "date": "2026-11-01"}, "in the past"),
            ({**ONE_OFF, "start_time": "8.30"}, "HH:MM"),
            ({**ONE_OFF, "end_time": "08:30"}, "after start_time"),
            ({**ONE_OFF, "recurring": True}, "no fixed time"),
            ({**ONE_OFF, "recurring": "yes"}, "true or false"),
            ("not a dict", "JSON object"),
        ]
        for body, words in cases:
            with self.subTest(body=body):
                with self.assertRaises(MeetingRequestError) as ctx:
                    meeting_request(body, TZ, TODAY)
                self.assertIn(words, str(ctx.exception))

    def test_today_is_not_the_past(self):
        _host, payload = meeting_request({**ONE_OFF, "date": TODAY}, TZ, TODAY)
        self.assertTrue(payload["start_time"].startswith(TODAY))


class MeetingViewTests(unittest.TestCase):
    def test_the_crc_string_uses_the_numeric_room_passcode(self):
        view = meeting_view(created(), get_zone(TZ))
        self.assertEqual(view["crc"], "81234567890.445566@zoomcrc.com")
        self.assertEqual(parse_zoom_crc(view["crc"])["passcode"], "445566")
        self.assertEqual(view["passcode"], "Ab12cd")
        self.assertEqual(view["warnings"], [])

    def test_start_url_never_leaves(self):
        view = meeting_view(created(), get_zone(TZ))
        self.assertNotIn("start_url", view)
        self.assertNotIn("SECRET", json.dumps(view))

    def test_start_is_shown_in_local_time(self):
        view = meeting_view(created(), get_zone(TZ))
        self.assertEqual(view["start_local"], "2026-11-05 08:30")
        self.assertFalse(view["recurring"])

    def test_a_recurring_meeting_has_no_start(self):
        view = meeting_view(created(type=TYPE_RECURRING_NO_FIXED_TIME,
                                    start_time="2026-11-02T15:00:00Z"),
                            get_zone(TZ))
        self.assertTrue(view["recurring"])
        self.assertIsNone(view["start_local"])
        self.assertIsNone(view["start_time_utc"])

    def test_an_overridden_setting_is_a_warning_naming_it(self):
        view = meeting_view(created(settings=applied_settings(
            waiting_room=True, encryption_type="e2ee")), get_zone(TZ))
        self.assertEqual(len(view["warnings"]), 2)
        self.assertIn("waiting_room is True", view["warnings"][0])
        self.assertIn("H.323/SIP", view["warnings"][1])
        self.assertEqual(view["settings_applied"]["waiting_room"], True)

    def test_a_setting_zoom_did_not_report_is_not_a_difference(self):
        settings = applied_settings()
        del settings["jbh_time"]
        self.assertEqual(settings_warnings(settings), [])

    def test_a_passcode_with_no_room_passcode_warns(self):
        view = meeting_view(created(h323_password=""), get_zone(TZ))
        self.assertEqual(view["crc"], "81234567890@zoomcrc.com")
        self.assertTrue(any("h323_password" in w for w in view["warnings"]))

    def test_no_meeting_id_is_no_crc_and_a_warning(self):
        view = meeting_view(created(id=None), get_zone(TZ))
        self.assertIsNone(view["crc"])
        self.assertTrue(any("No CRC string" in w for w in view["warnings"]))


class CreateTests(unittest.TestCase):
    def test_create_checks_the_host_then_posts_the_forced_settings(self):
        fake = licensed_fake()
        view = meetings(zoom_config(), fake).create(ONE_OFF)
        paths = [(r.get_method(), r.full_url.split("/v2", 1)[1])
                 for r in fake.api_requests()]
        self.assertEqual(paths, [("GET", f"/users/{HOST}"),
                                 ("POST", f"/users/{HOST}/meetings")])
        sent = json.loads(fake.api_requests()[1].data)
        self.assertEqual(sent["settings"], applied_settings())
        self.assertEqual(view["crc"], "81234567890.445566@zoomcrc.com")

    def test_a_host_who_is_not_licensed_gets_no_meeting(self):
        for user_type, status, words in ((1, "active", "Basic"),
                                         (2, "inactive", "inactive")):
            with self.subTest(user_type=user_type, status=status):
                fake = licensed_fake(user_type, status)
                with self.assertRaises(MeetingRequestError) as ctx:
                    meetings(zoom_config(), fake).create(ONE_OFF)
                self.assertIn(words, str(ctx.exception))
                self.assertEqual(len(fake.api_requests()), 1)

    def test_an_unknown_host_is_named(self):
        fake = FakeZoom()                     # every path answers 404
        with self.assertRaises(MeetingRequestError) as ctx:
            meetings(zoom_config(), fake).create(ONE_OFF)
        self.assertIn(f"No Zoom user {HOST}", str(ctx.exception))

    def test_bad_input_makes_no_zoom_call(self):
        fake = licensed_fake()
        with self.assertRaises(MeetingRequestError):
            meetings(zoom_config(), fake).create({**ONE_OFF, "topic": ""})
        self.assertEqual(fake.requests, [])


class CredentialTests(unittest.TestCase):
    def test_no_credentials_is_not_configured_and_makes_no_call(self):
        config = SentinelConfig(timezone=TZ)
        fake = FakeZoom()
        zm = meetings(config, fake)
        self.assertFalse(zm.configured())
        with self.assertRaises(ZoomNotConfigured):
            zm.get("81234567890")
        self.assertEqual(fake.requests, [])

    def test_the_zoom_block_is_used(self):
        fake = licensed_fake()
        zm = meetings(zoom_config(), fake)
        zm.get("81234567890")
        self.assertEqual(zm.client().account_id, "z-acct")

    def test_one_token_serves_several_requests(self):
        fake = licensed_fake()
        zm = meetings(zoom_config(), fake)
        zm.get("81234567890")
        zm.get("81234567890")
        self.assertEqual(len(fake.token_requests()), 1)

    def test_changed_credentials_build_a_new_client(self):
        config = zoom_config()
        zm = meetings(config, licensed_fake())
        first = zm.client()
        config.zoom = ZoomConfig("a2", "c2", "s2")
        self.assertIsNot(zm.client(), first)

    def test_a_refused_token_names_the_block_not_the_secret(self):
        fake = FakeZoom()
        fake.routes["token"] = [(400, {"reason": "Invalid client_id"}, {})]
        with self.assertRaises(ZoomError) as ctx:
            meetings(zoom_config(), fake).get("81234567890")
        self.assertIn("zoom block", str(ctx.exception))
        self.assertNotIn("z-secret", str(ctx.exception))

    def test_get_validates_the_meeting_id(self):
        fake = licensed_fake()
        with self.assertRaises(MeetingRequestError):
            meetings(zoom_config(), fake).get("12ab")
        self.assertEqual(fake.requests, [])
        view = meetings(zoom_config(), fake).get("812 3456 7890")
        self.assertEqual(view["meeting_id"], "81234567890")


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.fake = licensed_fake()
        self.config = zoom_config()
        self.config.web = make_test_web_config()
        self.service = SentinelService(config=self.config,
                                       db=DB(Path(":memory:")))
        fake = self.fake

        def factory(creds, **kwargs):
            return ZoomClient(creds.account_id, creds.client_id,
                              creds.client_secret, transport=fake,
                              clock=Clock(), **kwargs)
        with mock.patch.object(ZoomClient, "from_config", factory):
            self.app = create_app(self.service)
        self.client = authenticated_client(self.app)
        self.anon = self.app.test_client()

    def tearDown(self):
        self.service.db.close()

    def post(self, body, client=None, headers=None):
        return (client or self.client).post(
            "/api/zoom/meetings", json=body,
            headers=headers if headers is not None
            else {"X-CSRF-Token": TEST_CSRF_TOKEN})

    def test_bearer_may_create_a_meeting(self):
        response = self.post(ONE_OFF, self.anon, BEARER)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["crc"],
                         "81234567890.445566@zoomcrc.com")
        self.assertTrue(any("Zoom: created meeting 81234567890" in line
                            for line in self.service.log_lines()))

    def test_a_session_needs_csrf(self):
        self.assertEqual(self.post(ONE_OFF, headers={}).status_code, 403)
        self.assertEqual(self.post(ONE_OFF).status_code, 201)

    def test_no_auth_is_refused(self):
        self.assertEqual(self.post(ONE_OFF, self.anon, {}).status_code, 401)

    def test_the_tutoring_role_cannot_reach_it(self):
        office = authenticated_client(self.app, username=TEST_TUTORING_USER,
                                      password=TEST_TUTORING_PASSWORD)
        self.assertEqual(self.post(ONE_OFF, office).status_code, 403)
        self.assertEqual(office.get("/api/zoom/meetings/81234567890")
                         .status_code, 403)
        self.assertEqual(self.fake.requests, [])

    def test_bad_input_is_a_400_with_the_reason(self):
        response = self.post({**ONE_OFF, "end_time": "08:00"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("after start_time", response.get_json()["description"])

    def test_not_configured_is_a_503(self):
        self.config.zoom = ZoomConfig()
        response = self.post(ONE_OFF)
        self.assertEqual(response.status_code, 503)
        self.assertIn("not configured", response.get_json()["description"])

    def test_get_reads_back_and_404s_a_meeting_not_ours(self):
        response = self.anon.get("/api/zoom/meetings/81234567890",
                                 headers=BEARER)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["h323_password"], "445566")
        missing = self.anon.get("/api/zoom/meetings/89999999999",
                                headers=BEARER)
        self.assertEqual(missing.status_code, 404)

    def test_zoom_refusing_is_a_502(self):
        self.fake.routes[f"/users/{HOST}/meetings"] = [
            (400, {"code": 300, "message": "Invalid parameter"}, {})]
        response = self.post(ONE_OFF)
        self.assertEqual(response.status_code, 502)
        self.assertIn("Invalid parameter",
                      response.get_json()["description"])


if __name__ == "__main__":
    unittest.main()
