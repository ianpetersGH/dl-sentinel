"""Shared test fixtures: a config, a service, a logged-in client (#487).

``helpers.py`` holds the fakes; this module holds the things a test builds
its system under test from. They are plain functions, not pytest fixtures:
the suite is stdlib ``unittest`` with pytest only as the parallel runner.

* ``make_config`` -- a ``SentinelConfig`` over a two-room fleet unless told
  otherwise. ``sip``, ``auto_answer`` and ``switch`` dress the default rooms;
  ``devices=`` replaces them outright; every other keyword is a
  ``SentinelConfig`` field.
* ``room`` / ``switch_device`` -- one ``DeviceConfig`` each;
  ``default_rooms`` -- the two ``make_config`` uses.
* ``make_service`` -- a ``SentinelService`` over an in-memory database.
* ``authed_app`` -- a logged-in test client for ``create_app(service)``.
* ``WebTestCase`` -- service, app and logged-in client in ``setUp``.
* ``local_clock`` -- a scheduler ``now_fn`` over a test's wall clock.
* ``seed_session`` -- a call_sessions row with a chosen id, as an earlier
  process would have left it.
* ``add_occurrence`` -- an occurrence with the UTC window the materializer
  would have stored.
* ``leg_named`` -- one leg of an orchestrator Session, by name.
* ``finished_jobs`` -- a ``JobManager`` holding completed agent jobs.

The constants below are an anonymous fleet: no real school, room, address
or meeting.
"""

import threading
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from helpers import TEST_CSRF_TOKEN, authenticated_client, make_test_web_config
import re

from sentinel.config import (ConnectionType, DeviceConfig, FleetPolicyConfig,
                             SentinelConfig)
from sentinel.constants import DEFAULT_DIAL_DIRECTION
from sentinel.db import DB
from sentinel.jobs import JobManager
from sentinel.service import SentinelService
from sentinel.timeutil import parse_local, store_utc
from sentinel.web import create_app

ROOM_A, ROOM_B, ROOM_C = "Room A", "Room B", "Room C"
SWITCH = "Switch"
SCHOOL_A, SCHOOL_B, SCHOOL_C = "School A", "School B", "School C"
IP_A, IP_B, IP_C = "10.0.0.1", "10.0.0.2", "10.0.0.3"
SWITCH_IP = "10.0.0.9"
SIP_DOMAIN = "example.org"
SIP_A, SIP_B, SIP_C = (f"room-a@{SIP_DOMAIN}", f"room-b@{SIP_DOMAIN}",
                       f"room-c@{SIP_DOMAIN}")
VMR_ALIAS = "60099"
VMR_URI = f"{VMR_ALIAS}@{SIP_DOMAIN}"
MEETING_ID = "81234567890"
MEETING_ID_2 = "81234567891"
ZOOM_URI = f"{MEETING_ID}@zoomcrc.com"
TIMEZONE = "America/New_York"


def room(name=ROOM_A, ip=IP_A, school=SCHOOL_A, **fields):
    """One codec. Any other ``DeviceConfig`` field goes in ``fields``."""
    return DeviceConfig(name=name, school=school, ip=ip, **fields)


def switch_device(name=SWITCH, ip=SWITCH_IP, school=SCHOOL_C, **fields):
    """One ping-only device, which a class can never name."""
    return DeviceConfig(name=name, school=school, ip=ip, type="generic",
                        **fields)


def default_rooms(sip=False, auto_answer=False):
    """Rooms A and B, fresh each call: with ``sip`` each carries its SIP
    URI, and ``auto_answer`` is set on both."""
    return [
        room(ROOM_A, IP_A, SCHOOL_A, sip_uri=SIP_A if sip else "",
             auto_answer=auto_answer),
        room(ROOM_B, IP_B, SCHOOL_B, sip_uri=SIP_B if sip else "",
             auto_answer=auto_answer),
    ]


# The fleet policy production runs with (#473: config, not code), so tests
# see the behaviour the fleet sees. A test of the neutral default builds
# FleetPolicyConfig() itself.
FLEET_POLICY = FleetPolicyConfig(
    suppressed_diagnostics=("SIPListenPortAndOutboundMode",),
    volatile_settings=(re.compile(r"^Audio(?: \d+)? Input(?: \d+)? HDMI \d+ Mode(?: \d+)?$"),),
    listenport_warning="WARNING: SIP ListenPort: On disables Pexip dial-out for this fleet.",
    closure_excluded_schools=("Network Core",),
)


# Two made-up partners in the shape production configures its own (#473):
# one recognised by its VMR domain, one by its name on an external room.
CONNECTION_TYPES = (
    ConnectionType(key="riverview", label="RIVERVIEW",
                   title="Classes with a Riverview VMR, where Riverview schedules and dials.",
                   domains=("vc.riverview.example",)),
    ConnectionType(key="oakmere", label="OAKMERE",
                   title="Classes with a Zoom link provided by Oakmere.",
                   name_pattern=re.compile(r"\boakmere\b", re.IGNORECASE)),
)


def make_config(devices=None, *, sip=False, auto_answer=False, switch=False,
                **overrides):
    """A ``SentinelConfig``. Without ``devices``, rooms A and B: with
    ``sip`` each carries its SIP URI, ``auto_answer`` is set on both, and
    ``switch`` adds a generic device. ``devices=[]`` is an empty fleet."""
    if devices is None:
        devices = default_rooms(sip=sip, auto_answer=auto_answer)
        if switch:
            devices.append(switch_device())
    elif sip or auto_answer or switch:
        raise TypeError("sip/auto_answer/switch dress the default rooms; "
                        "set those fields on the devices passed instead")
    overrides.setdefault("web", make_test_web_config())
    overrides.setdefault("fleet_policy", FLEET_POLICY)
    overrides.setdefault("connection_types", CONNECTION_TYPES)
    return SentinelConfig(devices=devices, **overrides)


def local_clock(read, timezone=TIMEZONE):
    """A ``now_fn`` returning ``read()`` as an aware datetime: a naive
    value is wall-clock time in ``timezone``."""
    zone = ZoneInfo(timezone)

    def now():
        value = read()
        return value if value.tzinfo else value.replace(tzinfo=zone)
    return now


def seed_session(db, session_id, destination, created_at, state,
                 occurrence_id=None, destination_kind=None,
                 dial_direction=DEFAULT_DIAL_DIRECTION):
    """Write a call_sessions row with the id `session_id`, the way a
    process that ran earlier left it."""
    with db.locked():
        db.conn.execute(
            "INSERT INTO call_sessions (id, destination, created_at, state, "
            "occurrence_id, destination_kind, dial_direction) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_id, destination, created_at, state, occurrence_id,
             destination_kind, dial_direction))
        db.conn.commit()


def add_occurrence(db, series_id, date, timezone=TIMEZONE, **fields):
    """Add `series_id`'s occurrence on `date` with its window stored, as the
    materializer writes it: the series' local times read in `timezone`."""
    series = db.schedule.get_series(series_id)
    zone = ZoneInfo(timezone)
    start, _ = parse_local(date, series["start_time"], zone)
    end, _ = parse_local(date, series["end_time"], zone)
    db.schedule.add_occurrence(series_id, date, store_utc(start), store_utc(end),
                               **fields)


def leg_named(session, name):
    """The leg of `session` for room or site `name`."""
    return next(leg for leg in session.legs if leg.device_name == name)


def make_service(config=None, db=None):
    """A ``SentinelService`` over ``config`` (default ``make_config()``)
    and an in-memory database the caller closes."""
    return SentinelService(
        config=config if config is not None else make_config(),
        db=db if db is not None else DB(Path(":memory:")))


def authed_app(service, csrf_token=TEST_CSRF_TOKEN, **account):
    """A logged-in test client for ``create_app(service)``; the app is
    ``client.application``. ``account`` picks the login (admin otherwise)."""
    return authenticated_client(create_app(service), csrf_token, **account)


class WebTestCase(unittest.TestCase):
    """``self.service``, ``self.app`` and ``self.client`` over the fleet
    ``devices()`` returns (one room by default). The client is logged in
    with ``csrf_token`` unless ``logged_in`` is False. The database closes
    after the test."""

    csrf_token = TEST_CSRF_TOKEN
    logged_in = True

    def devices(self):
        return [room()]

    def setUp(self):
        self.service = make_service(make_config(self.devices()))
        self.addCleanup(self.service.db.close)
        if self.logged_in:
            self.client = authed_app(self.service, self.csrf_token)
            self.app = self.client.application
        else:
            self.app = create_app(self.service)
            self.client = self.app.test_client()


def finished_jobs(*jobs):
    """A ``JobManager`` whose completed list holds ``jobs``, each an
    ``(operation, outcome)`` pair run in order, so the last is newest. An
    exception outcome makes a failed job; anything else is the result."""
    threads = []

    def thread_factory(**kwargs):
        threads.append(threading.Thread(**kwargs))
        return threads[-1]

    manager = JobManager(thread_factory=thread_factory)
    for operation, outcome in jobs:
        def run(outcome=outcome):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        manager.start(operation, run)
        threads[-1].join()
    return manager
