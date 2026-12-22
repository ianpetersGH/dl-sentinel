"""A class scheduled on somebody else's bridge, dialled direct (#291, spec §4).

Three claims, in the order the spec makes them:

* **§4, resolve at the bell.** The scheduler hands `connect_now` the
  registered bridge URI and the kind `external`, instead of the series'
  `vmr_alias` — which for a direct class is `''` and always was going to be.
  A VMR class must come out the other side unchanged, kind included.
* **§6, readiness.** Both callers of `compute_class_readiness` now say which
  kind of destination they are asking about, so a direct class is checked
  room-side only. PR4 shipped the parameters and wired neither caller; these
  are the tests that say the wiring exists.
* **§5, what a direct class keeps.** Start-of-class retry, mid-class re-dial
  and codec-side hangup all still work, because the legs of a direct session
  are ordinary codec legs. None of that needed new orchestration — which is
  exactly why it needs tests, since no external-destination session has ever
  had codec legs with a recovery budget before.

The fourth claim, that a direct session asks Pexip nothing, is asserted
against a Pexip client that is present and would happily answer: a fake that
was never configured would pass these tests for the wrong reason.
"""

import json
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from fixtures import make_config, make_service
from test_class_board import ScriptedCodec
from test_scheduler import TEST_DATE, TEST_DAY, SchedulingTestCase

from sentinel.config import DeviceConfig
from sentinel.constants import STATUS_OK
from sentinel.db import DB
from sentinel.destinations import (
    KIND_EXTERNAL,
    KIND_VMR,
    MODE_BRIDGED,
    MODE_DIRECT,
)
from sentinel.readiness import compute_class_readiness, compute_suggested_action
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_FAILED,
    Orchestrator,
)
from sentinel.teardown import end_occurrence, teardown_participants
from sentinel.timeutil import get_zone, now_utc, store_utc
from sentinel.web import create_app

from helpers import FakeAlerter, FakePexip, authenticated_client

# All four CRC shapes are round-tripped in test_destinations.py; the one
# used here is the fully-loaded one, because it is the shape whose passcode
# and host key a truncating log line would eat.
ZOOM_URI = "12345678901.6789..123456@zoomcrc.com"
ROOM_NAME = "OAKMERE SOC 150A"
# A bridge that is *not* Zoom. classify() only knows zoomcrc.com, so it
# reads this as KIND_VMR — which is the whole reason the registry stores a
# kind and the call log freezes one, and the reason every "we ask Pexip
# nothing" claim has to be tested against this string and not only a CRC
# URI (spec §2: the registry is generic, for a partner SIP bridge or a
# Teams CVI as much as for Zoom).
PARTNER_SIP = "soc150@bridge.oakmere.edu"
TOKEN = "sekrit"


class DirectExternalTestCase(SchedulingTestCase):
    """Rooms and clock come from test_scheduler: "Room A"/"Room B", a class
    at 09:00 on TEST_DATE, driven by tick() with an injected clock."""

    BELL = TEST_DAY.replace(hour=9, minute=0)

    def register(self, name=ROOM_NAME, destination=ZOOM_URI):
        return self.db.schedule.create_external_destination(name, destination)

    def external_series(self, dest_id, mode=MODE_DIRECT, vmr="",
                        name=ROOM_NAME):
        """A series pointing at a registered bridge. `vmr` stays `''` for a
        direct class — spec §4 is explicit that the blank is what keeps the
        materializer from provisioning a conference nobody wants."""
        return self.db.schedule.insert_series(
            name, vmr, "09:00", "10:00", "3", TEST_DATE, TEST_DATE,
            json.dumps(["Room A", "Room B"]),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=mode)

    def ring(self):
        sched = self.scheduler()
        self.clock = self.BELL
        sched.tick()
        return sched


class DirectExternalSchedulingTests(DirectExternalTestCase):
    """The bell (#291, spec §4)."""

    def test_a_direct_class_dials_the_registered_bridge(self):
        occ = self.occurrence(self.external_series(self.register()))
        self.ring()

        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], ZOOM_URI)])
        self.assertEqual(self.status_of(occ), "active")

    def test_a_direct_class_tells_the_orchestrator_the_bridge_is_not_ours(self):
        # The whole point of passing the kind rather than letting connect_now
        # classify: the dial-out fallback, participant verification and the
        # teardown conference disconnect all hang off it.
        self.occurrence(self.external_series(self.register()))
        self.ring()
        self.assertEqual(self.orch.destination_kinds, [KIND_EXTERNAL])

    def test_the_passcode_and_host_key_reach_the_codecs_intact(self):
        # #291 shows a destination in full everywhere. A class that will not
        # connect is diagnosed by reading what we dialled against the invite,
        # and the field that is wrong is always one of these two.
        self.occurrence(self.external_series(self.register()))
        self.ring()
        _rooms, dialled = self.orch.connects[0]
        self.assertIn(".6789..123456", dialled)

    # -- the modes that must not change --------------------------------

    def test_a_vmr_class_dials_exactly_as_it_did_before(self):
        occ = self.occurrence(self.add_series())
        self.ring()

        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        # None, not KIND_VMR: the resolver says 'vmr' for every series that
        # is not external-kind, and asserting that would override
        # connect_now's classify() on an alias field somebody typed a
        # zoomcrc.com URI into. Passing None leaves that dial reading exactly
        # as it does today.
        self.assertEqual(self.orch.destination_kinds, [None])
        self.assertEqual(self.status_of(occ), "active")

    def test_a_bridged_class_dials_its_own_vmr_not_the_bridge(self):
        # Spec §4: bridged provisions a real VMR, our rooms join it and Pexip
        # dials the bridge out into it (PR5). Nothing our codecs dial changes.
        self.occurrence(self.external_series(self.register(),
                                             mode=MODE_BRIDGED,
                                             vmr="12345@example.org"))
        self.ring()

        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.orch.destination_kinds, [None])

    # -- a registry row that is gone -----------------------------------

    def _orphaned(self):
        """A series pointing at a registry id that no longer resolves.

        The DB refuses to delete a row an active series references (spec §2),
        so in production this is a database edited around Sentinel — but the
        resolver is total precisely so the 08:59 materialization pass over
        every series in the district cannot be taken down by one of them.
        The bell is where the hole gets named.
        """
        return self.occurrence(self.external_series(dest_id=9999))

    def test_a_missing_registry_row_fails_the_class_without_dialling(self):
        occ = self._orphaned()
        self.ring()

        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "failed")

    def test_a_missing_registry_row_says_so_instead_of_looking_like_a_bad_dial(self):
        occ = self._orphaned()
        self.ring()

        self.assertEqual(self.alerter.titles(), ["Class Failed to Start"])
        message = self.alerter.alerts[0][1]
        self.assertIn("9999", message)
        self.assertIn("no longer registered", message)
        self.assertIn("No room was called", message)
        # connect_now's own refusal is what the operator must NOT be shown
        # here: it reads as a dial that failed and sends them to the codecs,
        # then to Pexip, for a class that never had anywhere to dial.
        self.assertNotIn("destination is required", message)
        self.assertEqual(self.alerter.raised[0]["occurrence_id"], occ)
        self.assertEqual(self.alerter.raised[0]["severity"], "critical")

    def test_one_broken_class_does_not_stop_the_others_starting(self):
        self._orphaned()
        self.occurrence(self.external_series(self.register()))
        self.ring()
        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], ZOOM_URI)])

    def test_a_vmr_series_with_a_blank_alias_is_not_told_about_an_external_room(self):
        # The new refusal is guarded on the kind, not on the destination
        # being empty: a VMR series that somehow holds a blank alias still
        # goes to connect_now and gets its own "destination is required",
        # rather than a message about a registry row it never had.
        self.occurrence(self.db.schedule.insert_series(
            "Algebra 2", "", "09:00", "10:00", "3", TEST_DATE, TEST_DATE,
            json.dumps(["Room A", "Room B"])))
        self.ring()

        self.assertEqual(self.orch.connects, [(["Room A", "Room B"], "")])
        # Not "no alert at all": the real connect_now raises "destination is
        # required" on a blank, which this scheduler's own handler turns into
        # a Class Failed to Start — asserting silence here would be
        # describing FakeOrchestrator rather than production. What must not
        # appear is the external-room wording, which would send the operator
        # hunting a registry row this series never had.
        for _title, message in self.alerter.alerts:
            self.assertNotIn("external room", message)
            self.assertNotIn("no longer registered", message)

    # -- one registry read, not one per class --------------------------

    def test_the_registry_is_read_once_per_tick_not_once_per_class(self):
        # Spec §2's stated reason for resolve_series_destination taking a
        # lookup at all: a whole day of classes resolves from one read.
        for n in range(3):
            self.occurrence(self.external_series(self.register(
                name=f"{ROOM_NAME} {n}"), ))
        with mock.patch.object(self.db.schedule, "list_external_destinations",
                               wraps=self.db.schedule.list_external_destinations) as read:
            self.ring()
        self.assertEqual(len(self.orch.connects), 3)
        self.assertEqual(read.call_count, 1)

    def test_a_tick_that_starts_nothing_does_not_read_the_registry(self):
        # The overwhelming majority of ticks. A query every ten seconds all
        # day to answer a question nobody asked is the other way to get the
        # "one read" rule wrong.
        self.occurrence(self.add_series())
        with mock.patch.object(self.db.schedule, "list_external_destinations",
                               wraps=self.db.schedule.list_external_destinations) as read:
            sched = self.scheduler()
            self.clock = TEST_DAY.replace(hour=8, minute=0)
            sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(read.call_count, 0)

    # -- the class that failed to connect ------------------------------

    def test_a_failed_direct_class_names_the_room_it_could_not_reach(self):
        dest_id = self.register()
        occ = self.occurrence(self.external_series(dest_id))
        sched = self.ring()

        self.orch.sessions[max(self.orch.sessions)] = "failed"
        self.clock = self.BELL + timedelta(minutes=1)
        sched.tick()

        self.assertEqual(self.status_of(occ), "failed")
        message = next(m for t, m in self.alerter.alerts
                       if t == "Class Failed to Connect")
        # Without this the message ends "no room connected to ." — a page
        # that sends the operator looking for a VMR that never existed.
        self.assertIn(ROOM_NAME, message)
        self.assertNotIn("external room", message)

    def test_a_failed_vmr_class_still_names_its_alias(self):
        occ = self.occurrence(self.add_series())
        sched = self.ring()

        self.orch.sessions[max(self.orch.sessions)] = "failed"
        self.clock = self.BELL + timedelta(minutes=1)
        sched.tick()

        self.assertEqual(self.status_of(occ), "failed")
        self.assertIn("no room connected to 12345@example.org",
                      next(m for t, m in self.alerter.alerts
                           if t == "Class Failed to Connect"))


class DirectExternalReadinessWiringTests(DirectExternalTestCase):
    """The scheduler's T-10 check, wired to the destination kind (#291, §6).

    PR4 gave compute_class_readiness the `destination_kind` / `external_mode`
    parameters and wired no caller, so `direct_external` was always False in
    production and the VMR check was skipped only by the accident of a blank
    alias being falsy. These tests are the wiring.
    """

    T_MINUS_10 = TEST_DAY.replace(hour=8, minute=50)

    def preflight(self, aliases):
        """One T-10 pass with every room up and the alias cache established
        — so the only reason that can fire is the VMR one."""
        sched = self.scheduler(
            config=make_config(sip=True, auto_answer=True),
            fleet_fn=lambda: {"Room A": {"status": STATUS_OK, "call_info": None},
                              "Room B": {"status": STATUS_OK, "call_info": None}})
        sched.known_vmr_aliases = aliases
        self.clock = self.T_MINUS_10
        sched.tick()
        return [m for t, m in self.alerter.alerts if t == "Class Not Ready"]

    def kinds_asked_about(self):
        """What the T-10 pass told compute_class_readiness it was checking.

        White-box on purpose. A direct class skips the VMR check today
        whether or not these arrive, because its alias is `''` and the guard
        is falsy on it — so no outcome test can tell wired from unwired, and
        an outcome test alone would go on passing after someone rewrote the
        guard as `known_vmr_aliases is not None` and started reporting every
        OAKMERE class in the district not-ready at 08:50. The kind is the
        durable statement of intent; this asserts it is actually made.
        """
        with mock.patch("sentinel.scheduler.compute_class_readiness",
                        wraps=compute_class_readiness) as check:
            self.preflight(aliases={"12345@example.org"})
        kwargs = check.call_args.kwargs
        return kwargs["destination_kind"], kwargs["external_mode"]

    def test_the_preflight_says_a_direct_class_is_on_an_external_bridge(self):
        self.occurrence(self.external_series(self.register()))
        self.assertEqual(self.kinds_asked_about(), (KIND_EXTERNAL, MODE_DIRECT))

    def test_the_preflight_says_a_bridged_class_is_bridged(self):
        self.occurrence(self.external_series(self.register(),
                                             mode=MODE_BRIDGED,
                                             vmr="12345@example.org"))
        self.assertEqual(self.kinds_asked_about(), (KIND_EXTERNAL, MODE_BRIDGED))

    def test_the_preflight_says_a_vmr_class_is_a_vmr_class(self):
        self.occurrence(self.add_series())
        self.assertEqual(self.kinds_asked_about(), (KIND_VMR, None))

    def test_a_direct_class_is_not_marked_unready_for_a_vmr_it_never_had(self):
        self.occurrence(self.external_series(self.register()))
        self.assertEqual(self.preflight(aliases={"12345@example.org"}), [])

    def test_a_bridged_class_still_fails_on_a_vmr_missing_from_pexip(self):
        # It provisions a real VMR that our rooms really do join, so that VMR
        # going missing is still a blocker (spec §6).
        self.occurrence(self.external_series(self.register(),
                                             mode=MODE_BRIDGED,
                                             vmr="55555@example.org"))
        messages = self.preflight(aliases={"12345@example.org"})
        self.assertEqual(len(messages), 1)
        self.assertIn("VMR 55555@example.org missing on Pexip", messages[0])

    def test_a_vmr_class_still_fails_on_a_vmr_missing_from_pexip(self):
        self.occurrence(self.add_series())
        messages = self.preflight(aliases={"99999@example.org"})
        self.assertEqual(len(messages), 1)
        self.assertIn("VMR 12345@example.org missing on Pexip", messages[0])

    def test_a_direct_class_is_still_checked_room_side(self):
        # Room-side *only* is not room-side *never*: a DOWN room is the whole
        # value of the T-10 pass, and a Zoom-hosted class has no Pexip to ask
        # afterwards.
        self.occurrence(self.external_series(self.register()))
        sched = self.scheduler(
            config=make_config(sip=True, auto_answer=True),
            fleet_fn=lambda: {"Room A": {"status": "DOWN", "call_info": None},
                              "Room B": {"status": STATUS_OK, "call_info": None}})
        sched.known_vmr_aliases = {"12345@example.org"}
        self.clock = self.T_MINUS_10
        sched.tick()

        message = next(m for t, m in self.alerter.alerts
                       if t == "Class Not Ready")
        self.assertIn("Room A is DOWN", message)


class BoardReadinessWiringTests(unittest.TestCase):
    """The board's readiness, wired the same way (#291, §6).

    The scheduler's pass raises an alert; this one is what turns the class
    board red, and an OAKMERE class permanently red for a conference nobody
    meant to provision is how a board stops being read at all.
    """

    def setUp(self):
        config = make_config(timezone="America/New_York", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2"),
        ])
        self.service = make_service(config)
        # Established, and deliberately holding neither the blank alias a
        # direct class carries nor the bridged class's own — so anything that
        # asks the VMR question at all reports missing.
        self.service._known_vmr_aliases = {"12345@example.org"}
        # Both rooms up, so the only reason that can fire is the VMR one and
        # `ready` means what these tests say it means. Nothing has polled in
        # a unit test, and an unpolled room reads DOWN.
        self.service._latest = {
            "Room A": {"status": STATUS_OK, "call_info": None},
            "Room B": {"status": STATUS_OK, "call_info": None},
        }
        self.client = authenticated_client(create_app(self.service), TOKEN)

    def tearDown(self):
        self.service.db.close()

    def board_entry(self, **series_kwargs):
        db = self.service.db
        start = now_utc() - timedelta(minutes=5)
        end = start + timedelta(hours=1)
        series_kwargs.setdefault("vmr_alias", "")
        series_id = db.schedule.insert_series(
            "OAKMERE SOC 150", series_kwargs.pop("vmr_alias"), "09:00", "10:00",
            "0,1,2,3,4,5,6", "2026-01-01", "2030-01-01",
            json.dumps(["Room A", "Room B"]), **series_kwargs)
        date = start.astimezone(
            get_zone(self.service.config.timezone)).strftime("%Y-%m-%d")
        db.schedule.add_occurrence(series_id, date, store_utc(start), store_utc(end))
        board = self.client.get("/api/board").get_json()
        return board["classes"][0]

    def kinds_asked_about(self, **series_kwargs):
        """What the board told compute_class_readiness it was checking —
        white-box for the same reason the scheduler's counterpart is."""
        with mock.patch("sentinel.board.compute_class_readiness",
                        wraps=compute_class_readiness) as check:
            self.board_entry(**series_kwargs)
        kwargs = check.call_args.kwargs
        return kwargs["destination_kind"], kwargs["external_mode"]

    def test_the_board_says_a_direct_class_is_on_an_external_bridge(self):
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME,
                                                                       ZOOM_URI)
        self.assertEqual(
            self.kinds_asked_about(destination_kind=KIND_EXTERNAL,
                                   external_destination_id=dest_id,
                                   external_mode=MODE_DIRECT),
            (KIND_EXTERNAL, MODE_DIRECT))

    def test_the_board_says_a_bridged_class_is_bridged(self):
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME,
                                                                       ZOOM_URI)
        self.assertEqual(
            self.kinds_asked_about(vmr_alias="12345@example.org",
                                   destination_kind=KIND_EXTERNAL,
                                   external_destination_id=dest_id,
                                   external_mode=MODE_BRIDGED),
            (KIND_EXTERNAL, MODE_BRIDGED))

    def test_the_board_says_a_vmr_class_is_a_vmr_class(self):
        self.assertEqual(
            self.kinds_asked_about(vmr_alias="12345@example.org"),
            (KIND_VMR, None))

    def test_a_direct_class_is_not_red_for_a_vmr_it_never_had(self):
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME,
                                                                       ZOOM_URI)
        readiness = self.board_entry(
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)["readiness"]

        self.assertTrue(readiness["ready"])
        self.assertEqual(readiness["reasons"], [])
        self.assertTrue(readiness["vmr_exists"])

    def test_direct_readiness_has_no_pexip_warnings_during_dual_run(self):
        self.service.orchestrator.pexip = FakePexip()
        self.service._registered_aliases = set()
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME, ZOOM_URI)
        readiness = self.board_entry(
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=MODE_DIRECT)["readiness"]
        self.assertTrue(readiness["ready"])
        self.assertEqual(readiness["dialout_warnings"], [])
        self.assertEqual(readiness["dialout_state"], "unproven")

    def test_a_bridged_class_still_goes_red_for_a_missing_vmr(self):
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME,
                                                                       ZOOM_URI)
        readiness = self.board_entry(
            vmr_alias="55555@example.org", destination_kind=KIND_EXTERNAL,
            external_destination_id=dest_id,
            external_mode=MODE_BRIDGED)["readiness"]

        self.assertFalse(readiness["ready"])
        self.assertIn("VMR 55555@example.org missing on Pexip",
                      readiness["reasons"])

    def test_a_vmr_class_still_goes_red_for_a_missing_vmr(self):
        readiness = self.board_entry(
            vmr_alias="55555@example.org")["readiness"]

        self.assertFalse(readiness["ready"])
        self.assertIn("VMR 55555@example.org missing on Pexip",
                      readiness["reasons"])


class DirectSessionBehaviourTests(unittest.TestCase):
    """What a direct class keeps, and what it must not reach for (spec §5).

    A real Orchestrator over a real DB, with Pexip *configured* — the point
    of these is that our own code declines to ask it, not that there was
    nobody to ask.
    """

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=True),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org", auto_answer=True),
        ])
        self.codec = ScriptedCodec()
        self.pexip = FakePexip()
        self.alerter = FakeAlerter()
        self.mono = [1000.0]
        self.orch = Orchestrator(self.config, self.codec, self.db,
                                 lambda m: None, alerter=self.alerter,
                                 pexip_client=self.pexip,
                                 sleep_fn=lambda s: None,
                                 monotonic_fn=lambda: self.mono[0])
        self.addCleanup(self.db.close)

    def direct_class(self, rooms=("Room A", "Room B"), auto_reconnect=True,
                     occurrence_id=1):
        """The session the scheduler now builds for a direct class: the
        bridge URI, and the kind that says it is not ours."""
        for room in rooms:
            self.codec.set_in_call(room, room not in self.codec.dial_fails)
        return self.orch.connect_now(
            list(rooms), ZOOM_URI, occurrence_id=occurrence_id,
            background=False, destination_kind=KIND_EXTERNAL,
            auto_reconnect=auto_reconnect)

    def monitor(self, sid, advance=300):
        result = self.orch.monitor_session(sid, background=False)
        self.mono[0] += advance
        return result

    def leg(self, sid, room="Room A"):
        return next(leg for leg in self.db.calls.session_legs(sid)
                    if leg["device_name"] == room)

    # -- the session itself --------------------------------------------

    def test_the_session_records_the_bridge_and_the_external_kind(self):
        sid = self.direct_class()
        row = next(s for s in self.db.calls.load_open_sessions() if s["id"] == sid)
        self.assertEqual(row["destination"], ZOOM_URI)
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)

    def test_every_room_dials_the_bridge_itself(self):
        self.direct_class()
        self.assertEqual(sorted(self.codec.dialed),
                         [("Room A", ZOOM_URI), ("Room B", ZOOM_URI)])

    def test_the_legs_are_ordinary_codec_legs_not_external_ones(self):
        # The distinction the whole of §5 rests on. An *external site* leg
        # (#127) carries an external_destination and is Pexip's to dial; a
        # direct class's legs are our own rooms and carry none, which is what
        # keeps retry, re-dial and hangup applying to them unchanged.
        sid = self.direct_class()
        self.assertEqual([leg["external_destination"]
                          for leg in self.db.calls.session_legs(sid)], [None, None])

    # -- §5 row 1: start-of-class retry --------------------------------

    def test_a_room_that_never_joined_is_retried_into_the_bridge(self):
        self.codec.dial_fails.add("Room A")
        sid = self.direct_class()
        self.assertEqual(self.leg(sid)["state"], LEG_FAILED)

        self.codec.dial_fails.discard("Room A")
        self.assertEqual(self.monitor(sid)["recovered"], ["Room A"])
        self.assertEqual(self.leg(sid)["state"], LEG_CONNECTED)
        self.assertEqual(self.codec.dialed[-1], ("Room A", ZOOM_URI))

    def test_the_start_of_class_retry_is_uncapped_for_a_room_that_never_joined(self):
        # Spec §8 walkthrough decision 9, and the reason a direct class is
        # not worse off: the room keeps being retried until the period ends.
        self.codec.dial_fails.add("Room A")
        sid = self.direct_class()
        for _ in range(4):
            self.monitor(sid)
        self.assertEqual(self.leg(sid)["recovery_exhausted"], 0)

        self.codec.dial_fails.discard("Room A")
        self.assertEqual(self.monitor(sid)["recovered"], ["Room A"])

    # -- §5 row 2: mid-class re-dial -----------------------------------

    def test_a_room_that_drops_mid_class_is_dialled_back_into_the_bridge(self):
        sid = self.direct_class()
        self.assertEqual(self.leg(sid)["state"], LEG_CONNECTED)

        self.codec.set_in_call("Room A", False)
        self.assertEqual(self.monitor(sid)["recovered"], ["Room A"])

        leg = self.leg(sid)
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertEqual(self.codec.dialed[-1], ("Room A", ZOOM_URI))

    def test_the_mid_class_redial_is_bounded_and_alerts_once(self):
        sid = self.direct_class()
        self.codec.set_in_call("Room A", False)
        self.codec.dial_fails.add("Room A")
        for _ in range(4):
            self.monitor(sid)

        self.assertEqual(self.leg(sid)["state"], LEG_FAILED)
        self.assertEqual(self.alerter.titles(), ["Room Lost From Class"])

    def test_auto_reconnect_off_leaves_a_direct_class_room_alone(self):
        # #114 is a series-level decision and knows nothing about
        # destinations; a Zoom-hosted class must honour it the same way.
        sid = self.direct_class(auto_reconnect=False)
        dialled = len(self.codec.dialed)

        self.codec.set_in_call("Room A", False)
        self.assertEqual(self.monitor(sid), {"recovered": [], "lost": []})
        self.assertEqual(len(self.codec.dialed), dialled)

    # -- §5 row 3: codec-side hangup -----------------------------------

    def test_teardown_hangs_up_every_codec(self):
        sid = self.direct_class()
        self.assertEqual(self.orch.teardown(sid), [])
        self.assertEqual(sorted(n for n, _ in self.codec.disconnected),
                         ["Room A", "Room B"])

    def test_teardown_asks_pexip_nothing(self):
        # orchestrator.py's conference disconnect is guarded by
        # session.is_external — verified here rather than assumed, against a
        # Pexip that is configured and would have answered.
        sid = self.direct_class()
        self.orch.teardown(sid)
        self.assertEqual(self.pexip.conference_disconnects, [])
        self.assertEqual(self.pexip.participant_disconnects, [])

    def test_a_direct_sessions_rooms_are_not_filtered_out_of_the_hangup_list(self):
        # teardown.py:30 filters *external-site* legs (#127) out of the codec
        # hangup list, because Pexip dialled them and there is no codec to
        # command. A direct class's legs are rooms with no
        # external_destination, so the filter must not touch them — filtering
        # by session kind instead of per-leg would leave two classrooms on
        # air with nothing to hang them up.
        sid = self.direct_class()
        self.assertEqual(
            sorted(teardown_participants(self.db, sid, fallback=[])),
            ["Room A", "Room B"])

    # -- what a direct class genuinely gives up (spec §5) --------------

    def test_pexip_never_verifies_a_room_in_a_direct_class(self):
        sid = self.direct_class()
        self.assertTrue(self.pexip.sees)        # it would have said yes
        self.assertEqual([leg["pexip_verified"] for leg in self.db.calls.session_legs(sid)],
                         [0, 0])

    def test_there_is_no_pexip_dial_out_fallback_for_a_direct_class(self):
        # Both rooms have a SIP URI and auto-answer, which is everything the
        # fallback needs except a conference of ours to pull them into.
        self.codec.dial_fails.update({"Room A", "Room B"})
        self.direct_class()
        self.assertEqual(self.pexip.dialouts, [])

    def test_a_vmr_class_still_gets_the_conference_disconnect(self):
        # The control: the guard is on the destination kind, not on this
        # build having quietly turned the Pexip half of teardown off.
        self.codec.set_in_call("Room A", True)
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    occurrence_id=2, background=False,
                                    destination_kind=KIND_VMR)
        self.orch.teardown(sid)
        self.assertEqual(self.pexip.conference_disconnects, ["12345"])


class SuggestedActionForADirectLegTests(unittest.TestCase):
    """What the board offers per leg (#291, spec §5).

    Spec §5 opens "stated plainly, because the class board must not imply
    otherwise", and lists participant verification as *no* for a direct
    class. Pexip is not in the call, so `pexip_verified` is False on every
    leg of one for the whole period — as a definition, not a finding. Ranked
    ahead of `is_external`, as it was, that turned a healthy fully-connected
    Zoom class into two rooms flagged "Verify call — unconfirmed by Pexip",
    all period, with the clean "Connected" state below it unreachable.
    """

    def action(self, **kw):
        kw.setdefault("leg_state", "connected")
        kw.setdefault("device_status", STATUS_OK)
        kw.setdefault("error", None)
        kw.setdefault("attempts", 1)
        kw.setdefault("auto_answer", True)
        kw.setdefault("has_sip_uri", True)
        kw.setdefault("pexip_verified", False)
        return compute_suggested_action(**kw)

    def test_a_connected_leg_on_an_external_bridge_is_simply_connected(self):
        result = self.action(is_external=True)
        self.assertIsNone(result["action"])
        self.assertEqual(result["label"], "Connected")
        self.assertEqual(result["blocked_reason"], "external bridge call")

    def test_it_does_not_claim_a_verification_nobody_made(self):
        # The clean state's own wording has to stop saying "and verified" on
        # a call our Pexip is not in.
        self.assertNotIn("verified", self.action(is_external=True)["why"])

    def test_a_connected_vmr_leg_pexip_cannot_confirm_is_still_flagged(self):
        # The control. This is a real finding on our own node — the room says
        # it is in the call and the node does not list it — and #230's
        # re-check exists because of it.
        result = self.action(is_external=False)
        self.assertEqual(result["action"], "check_codec")
        self.assertEqual(result["label"], "Verify call — unconfirmed by Pexip")

    def test_a_verified_vmr_leg_is_still_connected_and_verified(self):
        result = self.action(is_external=False, pexip_verified=True)
        self.assertIsNone(result["action"])
        self.assertIn("verified", result["why"])

    def test_a_room_the_poller_sees_down_still_outranks_everything(self):
        # Ordering above the verification branch is untouched: a codec the
        # fleet says is off air is the more useful thing to say, on either
        # kind of call.
        result = self.action(is_external=True, device_status="DOWN")
        self.assertEqual(result["action"], "check_codec")
        self.assertIn("poller sees room DOWN", result["label"])


class DirectClassBoardTests(unittest.TestCase):
    """The board for a Zoom-hosted class, end to end through /api/board.

    Two things are proved here that a unit test cannot: that a live direct
    session renders clean, and that the board reads the destination kind off
    the *occurrence row* rather than the session — because before the bell,
    and after a restart, there is no session to read it off.
    """

    def setUp(self):
        self.config = make_config(timezone="America/New_York",
                                  dial_direction="codec",
                                  devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=True),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org", auto_answer=True),
        ])
        self.service = make_service(self.config)
        self.codec = ScriptedCodec()
        self.pexip = FakePexip()
        self.service.orchestrator = self.orch = Orchestrator(
            self.config, self.codec, self.service.db, lambda m: None,
            pexip_client=self.pexip, sleep_fn=lambda s: None,
            monotonic_fn=lambda: 1000.0)
        self.service._latest = {
            "Room A": {"status": STATUS_OK, "call_info": None},
            "Room B": {"status": STATUS_OK, "call_info": None},
        }
        self.client = authenticated_client(create_app(self.service), TOKEN)
        self.addCleanup(self.service.db.close)

    def schedule(self, vmr_alias="", **series_kwargs):
        db = self.service.db
        start = now_utc() - timedelta(minutes=5)
        end = start + timedelta(hours=1)
        series_id = db.schedule.insert_series(
            "OAKMERE SOC 150", vmr_alias, "09:00", "10:00", "0,1,2,3,4,5,6",
            "2026-01-01", "2030-01-01", json.dumps(["Room A", "Room B"]),
            **series_kwargs)
        date = start.astimezone(
            get_zone(self.config.timezone)).strftime("%Y-%m-%d")
        db.schedule.add_occurrence(series_id, date, store_utc(start), store_utc(end))
        return db.schedule.get_occurrences(date, date)[0]["occurrence_id"]

    def direct_series(self, mode=MODE_DIRECT, vmr_alias="",
                      destination=ZOOM_URI):
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME,
                                                                       destination)
        return self.schedule(vmr_alias=vmr_alias,
                             destination_kind=KIND_EXTERNAL,
                             external_destination_id=dest_id,
                             external_mode=mode)

    def dial(self, occ_id, destination, kind, status="active"):
        sid = self.orch.connect_now(["Room A", "Room B"], destination,
                                    occurrence_id=occ_id, background=False,
                                    destination_kind=kind)
        self.service.db.schedule.update_occurrence_status(occ_id, status,
                                                          session_id=sid)
        return sid

    def forget_the_live_session(self):
        """A fresh orchestrator over the same DB, deliberately without
        restore_sessions() — the board's view after a restart, and the same
        shape as before the bell: persisted legs, no session object."""
        self.service.orchestrator = Orchestrator(
            self.config, self.codec, self.service.db, lambda m: None,
            pexip_client=self.pexip, sleep_fn=lambda s: None,
            monotonic_fn=lambda: 1000.0)

    def legs(self):
        board = self.client.get("/api/board").get_json()
        self.assertEqual(len(board["classes"]), 1, board)
        return board["classes"][0]["legs"]

    # -- a running direct class renders clean --------------------------

    def test_a_healthy_zoom_class_shows_both_rooms_connected(self):
        occ = self.direct_series()
        self.dial(occ, ZOOM_URI, KIND_EXTERNAL)

        for leg in self.legs():
            self.assertEqual(leg["leg_state"], "connected")
            self.assertIsNone(leg["pexip_verified"])
            self.assertIsNone(leg["suggested_action"]["action"], leg)
            self.assertEqual(leg["suggested_action"]["label"], "Connected")

    def test_a_healthy_zoom_class_renders_the_same_from_the_call_log(self):
        # _board_legs falls back to the persisted legs when the session is
        # gone, coercing pexip_verified with bool(...) — so the finding was
        # identical on that path and the fix has to be too.
        occ = self.direct_series()
        self.dial(occ, ZOOM_URI, KIND_EXTERNAL)
        self.forget_the_live_session()

        for leg in self.legs():
            self.assertIsNone(leg["pexip_verified"])
            self.assertIsNone(leg["suggested_action"]["action"], leg)

    def test_a_vmr_class_pexip_cannot_confirm_is_still_flagged(self):
        # The control, on the same board: FakePexip is told to see nobody, so
        # a real VMR class keeps its "unconfirmed by Pexip" finding.
        self.pexip.sees = False
        occ = self.schedule(vmr_alias="12345@example.org")
        self.dial(occ, "12345@example.org", KIND_VMR)

        for leg in self.legs():
            self.assertEqual(leg["suggested_action"]["action"], "check_codec")

    def room_history(self, occ_id):
        # These tests cover projections, not date cutoffs. Call timestamps
        # use the host's naive clock, which can be a day ahead of the class
        # timezone on the UTC Windows runner. Query the persisted fixture day.
        session = self.service.db.calls.session_for_occurrence(occ_id)
        with mock.patch("sentinel.service.local_today",
                        return_value=session["created_at"][:10]):
            legs = self.client.get("/api/room/Room%20A").get_json()["legs"]
        self.assertEqual(len(legs), 1, legs)
        return legs

    def test_room_history_keeps_the_session_kind_after_series_changes(self):
        occ = self.direct_series()
        self.dial(occ, ZOOM_URI, KIND_EXTERNAL)
        with self.service.db.locked():
            self.service.db.conn.execute("UPDATE series SET destination_kind = 'vmr'")
        legs = self.room_history(occ)
        self.assertEqual(legs[0]["destination_kind"], KIND_EXTERNAL)
        self.assertFalse(legs[0]["pexip_verified"])
        self.forget_the_live_session()
        self.assertTrue(all(leg["pexip_verified"] is None for leg in self.legs()))

    def test_room_history_preserves_pexip_evidence_after_pexip_is_removed(self):
        occ = self.schedule(vmr_alias="12345@example.org")
        self.dial(occ, "12345@example.org", KIND_VMR)
        self.service.orchestrator.pexip = None
        legs = self.room_history(occ)
        self.assertEqual(legs[0]["destination_kind"], KIND_VMR)
        self.assertTrue(legs[0]["pexip_verified"])

    # -- the kind comes off the row, not off the session ---------------

    def strand(self, occ_id, sid):
        """A class whose rooms are recorded as never having got in, with no
        live session to read a kind off.

        The legs are forced into `failed` with no error rather than dialled
        into failure, because the board ranks a specific error above the
        dial-out offer: "unreachable:" is check_network and "rejected:" is
        redial, and neither reaches the branch under test. A room that is
        simply not in the class, cause unrecorded, is what does.
        """
        db = self.service.db
        for room in ("Room A", "Room B"):
            db.calls.update_leg(sid, room, state="failed", last_error=None,
                                connected_at=None)
        db.schedule.update_occurrence_status(occ_id, "failed", session_id=sid)
        self.forget_the_live_session()

    def test_a_direct_class_with_no_live_session_is_not_offered_pexip_dialout(self):
        # Both rooms have a SIP URI and auto-answer, so the dial-out branch
        # is exactly what the board used to reach for — for a class Pexip
        # cannot dial anyone into.
        occ = self.direct_series()
        self.strand(occ, self.dial(occ, ZOOM_URI, KIND_EXTERNAL))

        for leg in self.legs():
            self.assertEqual(leg["leg_state"], "failed")
            self.assertNotEqual(leg["suggested_action"]["action"], "dialout")
            self.assertEqual(leg["suggested_action"]["blocked_reason"],
                             "external bridge call")

    def test_a_bridged_class_with_no_live_session_still_offers_pexip_dialout(self):
        # Bridged is external-*kind* and is emphatically not this case: it
        # provisions a real VMR of ours and Pexip really can pull a room into
        # it. Reading the kind alone off the row would have broken it.
        occ = self.direct_series(mode=MODE_BRIDGED,
                                 vmr_alias="12345@example.org")
        self.strand(occ, self.dial(occ, "12345@example.org", KIND_VMR))

        for leg in self.legs():
            self.assertEqual(leg["suggested_action"]["action"], "dialout")
            self.assertIsNone(leg["suggested_action"]["blocked_reason"])

    def test_a_vmr_class_with_no_live_session_still_offers_pexip_dialout(self):
        occ = self.schedule(vmr_alias="12345@example.org")
        self.strand(occ, self.dial(occ, "12345@example.org", KIND_VMR))

        for leg in self.legs():
            self.assertEqual(leg["suggested_action"]["action"], "dialout")

    def test_with_no_pexip_a_vmr_class_offers_re_dial_not_pull_in(self):
        # #569: with no Pexip client there is no Pull in to offer, and no
        # Pexip to have failed to confirm a leg.
        self.pexip = None
        occ = self.schedule(vmr_alias="12345@example.org")
        self.strand(occ, self.dial(occ, "12345@example.org", KIND_VMR))

        for leg in self.legs():
            self.assertEqual(leg["suggested_action"]["action"], "redial")
            self.assertEqual(leg["suggested_action"]["blocked_reason"],
                             "no Pexip configured")
            # The prior positive evidence survives removing the Pexip client.
            self.assertTrue(leg["pexip_verified"])


class ForcedTeardownOfANonZoomBridgeTests(unittest.TestCase):
    """Teardown from persisted state trusts the frozen kind, not classify().

    The path: the service restarts, the session is not restored, and at the
    end of the period `end_occurrence` falls through to `force_disconnect`.
    That used to decide whether to end a conference with
    `classify(destination)` — and classify() only knows zoomcrc.com, so a
    class held direct on a partner SIP bridge read back as one of ours and
    had `disconnect_conference("soc150")` fired at our own Management Node.

    Every test here uses a non-Zoom bridge on purpose. A CRC URI passes on
    the old code, which is what let this through.
    """

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
        ])
        self.codec = ScriptedCodec()
        self.pexip = FakePexip()
        self.log = []
        self.orch = Orchestrator(self.config, self.codec, self.db,
                                 self.log.append, pexip_client=self.pexip,
                                 sleep_fn=lambda s: None,
                                 monotonic_fn=lambda: 1000.0)
        self.addCleanup(self.db.close)

    # -- force_disconnect itself ---------------------------------------

    def test_a_frozen_external_kind_keeps_pexip_out_of_it(self):
        failures = self.orch.force_disconnect(["Room A"], PARTNER_SIP,
                                              destination_kind=KIND_EXTERNAL)
        self.assertEqual(self.pexip.conference_disconnects, [])
        self.assertTrue(failures)
        self.assertEqual(self.codec.disconnected, [])

    def test_a_frozen_vmr_kind_without_call_identity_stays_unconfirmed(self):
        failures = self.orch.force_disconnect(["Room A"], "12345@example.org",
                                              destination_kind=KIND_VMR)
        self.assertTrue(failures)
        self.assertEqual(self.pexip.conference_disconnects, [])

    def test_without_a_kind_or_call_identity_cleanup_stays_unconfirmed(self):
        failures = self.orch.force_disconnect(["Room A"], "12345@example.org", destination_kind=None)
        self.assertTrue(failures)
        self.assertEqual(self.pexip.conference_disconnects, [])

    # -- and through end_occurrence, which is what actually runs --------

    def _abandoned_class(self, destination, kind, **series_kwargs):
        """A class whose call log survives but whose session does not — the
        restart that force_disconnect exists for."""
        series_id = self.db.schedule.insert_series(
            "OAKMERE SOC 150", series_kwargs.pop("vmr_alias", ""), "09:00",
            "10:00", "0,1,2,3,4,5,6", "2026-01-01", "2030-01-01",
            json.dumps(["Room A"]), **series_kwargs)
        self.db.schedule.add_occurrence(series_id, "2026-01-15")
        occ_id = self.db.schedule.get_occurrences("2026-01-15",
                                                  "2026-01-15")[0]["occurrence_id"]
        self.codec.set_in_call("Room A", True)
        sid = self.orch.connect_now(["Room A"], destination,
                                    occurrence_id=occ_id, background=False,
                                    destination_kind=kind, dial_direction="codec")
        self.db.schedule.update_occurrence_status(occ_id, "active", session_id=sid)
        # ScriptedCodec returns and reports the same owned CallId 42.
        # A fresh orchestrator with no restore_sessions(): has_session() is
        # False, so end_occurrence takes the forced-teardown branch.
        self.orch = Orchestrator(self.config, self.codec, self.db,
                                 self.log.append, pexip_client=self.pexip,
                                 sleep_fn=lambda s: None,
                                 monotonic_fn=lambda: 1000.0)
        return next(r for r in self.db.schedule.get_occurrences("2026-01-15",
                                                                "2026-01-15")
                    if r["occurrence_id"] == occ_id)

    def test_a_partner_bridge_class_is_not_disconnected_on_our_own_node(self):
        dest_id = self.db.schedule.create_external_destination(ROOM_NAME, PARTNER_SIP)
        occ = self._abandoned_class(
            PARTNER_SIP, KIND_EXTERNAL, destination_kind=KIND_EXTERNAL,
            external_destination_id=dest_id, external_mode=MODE_DIRECT)

        failures = end_occurrence(self.db, self.orch, occ,
                                  participants=["Room A"],
                                  log_fn=self.log.append)

        self.assertEqual(self.pexip.conference_disconnects, [])
        self.assertEqual(failures, [])
        # The room is still taken off air, which is the failure this whole
        # path exists to prevent.
        self.assertIn("Room A", [n for n, _ in self.codec.disconnected])

    def test_a_vmr_class_torn_down_from_persisted_state_ends_only_owned_calls(self):
        occ = self._abandoned_class("12345@example.org", KIND_VMR,
                                    vmr_alias="12345@example.org")

        end_occurrence(self.db, self.orch, occ, participants=["Room A"],
                       log_fn=self.log.append)

        self.assertEqual(self.pexip.conference_disconnects, [])
        self.assertEqual(self.codec.disconnected, [("Room A", "42")])
        self.assertEqual(self.db.calls.occurrence_detail(occ["occurrence_id"])
                         ["session"]["state"], "disconnected")


if __name__ == "__main__":
    unittest.main()
