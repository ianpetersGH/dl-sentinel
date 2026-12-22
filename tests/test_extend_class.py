"""Extending a running class from the board (#132).

Teardown used to fire at the scheduled end, period: a lesson running five
minutes over got cut off mid-sentence. These tests cover the three rules that
make pushing the end back safe — the class has to be running, the cap is
cumulative and measured from the *scheduled* end, and no other booking of an
involved room may be run over — plus the thing the whole design is for: the
extended end lives on the occurrence, so teardown, mid-class recovery and a
restarted service all follow it.
"""

import json
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fixtures import local_clock, make_config, make_service
from test_scheduler import TEST_DATE, TEST_DAY, FakeOrchestrator
from helpers import FakeAlerter, authenticated_client
from sentinel.constants import EXTENSION_CAP_SEC
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL, MODE_BRIDGED, MODE_DIRECT
from sentinel.extend import ExtensionRefused, extend_occurrence, plan_extension
from sentinel.scheduler import SchedulerThread
from sentinel.timeutil import get_zone, occurrence_window, parse_local, store_utc

TZ_NAME = "America/New_York"


class GatedOrchestrator(FakeOrchestrator):
    """Parks the scheduler's hangup of one session until the test releases
    it — the seconds a real teardown spends on codec and Pexip calls."""

    def __init__(self, gated_session):
        super().__init__()
        self.gated_session = gated_session
        self.reached = threading.Event()
        self.release = threading.Event()

    def teardown(self, session_id):
        if session_id == self.gated_session:
            self.reached.set()
            assert self.release.wait(5), "the test never released the hangup"
        return super().teardown(session_id)


class ExtendTestCase(unittest.TestCase):
    """A 09:00–10:00 class on TEST_DATE, in a real zone so the stored
    instants and the local wall clock are genuinely different values."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.tz = get_zone(TZ_NAME)
        self.log = []
        self.addCleanup(self.db.close)
        # An extension is refused once the class is past its end (#402), so
        # the clock sits inside the 09:00-10:00 class rather than on a wall
        # that passed TEST_DATE long ago.
        self.clock = [self.at(9, 5)]
        patch = mock.patch("sentinel.extend.now_utc", lambda: self.clock[0])
        patch.start()
        self.addCleanup(patch.stop)

    def at(self, hour, minute, second=0):
        """An aware local instant on TEST_DATE."""
        return TEST_DAY.replace(hour=hour, minute=minute, second=second,
                                tzinfo=self.tz)

    def series(self, name="Algebra 2", vmr="12345@example.org",
               start="09:00", end="10:00", participants=("Room A", "Room B")):
        return self.db.schedule.insert_series(name, vmr, start, end, "0,1,2,3,4,5,6",
                                              TEST_DATE, TEST_DATE,
                                              json.dumps(list(participants)))

    def occurrence(self, series_id, status="active", start="09:00",
                   end="10:00", date=TEST_DATE):
        starts, _ = parse_local(date, start, self.tz)
        ends, _ = parse_local(date, end, self.tz)
        self.db.schedule.add_occurrence(series_id, date, store_utc(starts),
                                        store_utc(ends))
        occ_id = next(r["occurrence_id"] for r in self.db.schedule.get_occurrences(date, date)
                      if r["series_id"] == series_id)
        self.db.schedule.update_occurrence_status(occ_id, status)
        return occ_id

    def live_class(self, **kwargs):
        """The common case: one running class, returned as (id, row)."""
        occ_id = self.occurrence(self.series(), **kwargs)
        return occ_id, self.db.calls.occurrence_detail(occ_id)

    def extend(self, occ, end_time, cap_sec=EXTENSION_CAP_SEC):
        return extend_occurrence(self.db, occ, end_time, self.tz,
                                 cap_sec=cap_sec, log_fn=self.log.append)

    def row(self, occ_id):
        return self.db.calls.occurrence_detail(occ_id)

    def local_end(self, occ_id):
        _, ends = occurrence_window(self.row(occ_id), self.tz)
        return ends.astimezone(self.tz).strftime("%H:%M")

    def refusal(self, occ, end_time, **kwargs):
        with self.assertRaises(ExtensionRefused) as caught:
            self.extend(occ, end_time, **kwargs)
        return caught.exception


class ExtendTests(ExtendTestCase):
    def test_the_end_moves_and_is_written_to_the_occurrence(self):
        occ_id, occ = self.live_class()
        new_end = self.extend(occ, "10:10")

        self.assertEqual(new_end.strftime("%H:%M"), "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")
        # On the occurrence, not the series — the class next Tuesday still
        # ends at 10:00.
        self.assertEqual(self.row(occ_id)["end_time"], "10:00")
        self.assertEqual(self.row(occ_id)["extended_by_sec"], 600)

    def test_repeated_extensions_accumulate_to_the_cap(self):
        occ_id, _ = self.live_class()
        for expected in ("10:10", "10:20", "10:30"):
            self.extend(self.row(occ_id), expected)
            self.assertEqual(self.local_end(occ_id), expected)
        self.assertEqual(self.row(occ_id)["extended_by_sec"], EXTENSION_CAP_SEC)

    def test_the_cap_is_measured_from_the_scheduled_end_not_the_last_one(self):
        # Three ten-minute steps land exactly on the cap; a fourth cannot,
        # even though each step on its own is small. This is the "a forgotten
        # class runs all afternoon" case the cap exists for.
        occ_id, _ = self.live_class()
        for end in ("10:10", "10:20", "10:30"):
            self.extend(self.row(occ_id), end)
        refusal = self.refusal(self.row(occ_id), "10:40")
        self.assertIn("at most 30 minutes", str(refusal))
        self.assertIn("10:30", str(refusal))
        self.assertIn("already extended by 30 minute", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:30")

    def test_one_jump_past_the_cap_is_refused(self):
        occ_id, occ = self.live_class()
        refusal = self.refusal(occ, "11:00")
        self.assertTrue(refusal.conflict is False)
        self.assertIn("The latest this one can go is 10:30", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_landing_exactly_on_the_cap_is_allowed(self):
        occ_id, occ = self.live_class()
        self.extend(occ, "10:30")
        self.assertEqual(self.local_end(occ_id), "10:30")

    # -- what is refused, and why ------------------------------------------

    def test_an_earlier_end_time_is_refused(self):
        # This is not "shorten the class": ending early is the End class
        # button, which hangs the rooms up rather than moving a deadline.
        occ_id, occ = self.live_class()
        refusal = self.refusal(occ, "09:45")
        self.assertIn("already runs until 10:00", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_the_same_end_time_is_refused(self):
        _, occ = self.live_class()
        self.assertIn("already runs until 10:00", str(self.refusal(occ, "10:00")))

    def test_a_time_that_is_not_a_time_is_refused(self):
        _, occ = self.live_class()
        for bad in ("half ten", "25:00", "10:70", ""):
            with self.subTest(end_time=bad):
                self.assertRaises(ExtensionRefused, self.extend, occ, bad)

    def test_a_class_that_is_not_running_cannot_be_extended(self):
        for status in ("pending", "completed", "missed"):
            with self.subTest(status=status):
                occ_id = self.occurrence(self.series(vmr=f"1234{status}"),
                                         status=status)
                refusal = self.refusal(self.row(occ_id), "10:10")
                self.assertIn(f"is {status}, not running", str(refusal))
                self.assertTrue(refusal.conflict)
                self.assertEqual(self.local_end(occ_id), "10:00")

    def test_a_torn_down_class_cannot_be_extended(self):
        # 'failed' and 'degraded' survive teardown as the durable status, so
        # status alone does not answer this — ended_at does.
        occ_id, _ = self.live_class(status="degraded")
        self.db.schedule.update_occurrence_status(occ_id, "degraded",
                                                  ended_at=datetime.now().isoformat())
        self.assertRaises(ExtensionRefused, self.extend, self.row(occ_id), "10:10")
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_a_teardown_that_lands_mid_request_wins(self):
        # The check passed, then the scheduler hung the class up before the
        # write. The guarded UPDATE must not put a finished row back in the
        # live set with a later end time.
        occ_id, occ = self.live_class()
        planned = plan_extension(self.db, occ, "10:10", self.tz)
        self.db.schedule.update_occurrence_status(occ_id, "completed",
                                                  ended_at=datetime.now().isoformat())
        refusal = self.refusal(self.row(occ_id) | {"status": "active",
                                                   "ended_at": None}, "10:10")
        self.assertIn("stopped running", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")
        self.assertEqual(planned[2], 600)      # the plan itself was fine

    def test_a_class_past_its_end_cannot_be_extended(self):
        # #402: the bell has gone and the scheduler is hanging the class up.
        # ended_at is written only once every room has hung up, so "not torn
        # down yet" does not mean "running".
        occ_id = self.occurrence(self.series(vmr="1234"))
        self.clock[0] = self.at(10, 0)
        refusal = self.refusal(self.row(occ_id), "10:10")
        self.assertIn("past its end", str(refusal))
        self.assertTrue(refusal.conflict)
        self.assertEqual(self.row(occ_id)["extended_by_sec"], 0)

    def test_the_bell_going_mid_request_wins(self):
        # The check ran a second before the bell and the write lands after
        # it. The write reads the clock again under the DB lock, the one the
        # scheduler's snapshot is taken under, so it cannot slip in after a
        # tick has already decided to end the class (#402).
        occ_id, occ = self.live_class()
        ticks = iter([self.at(9, 59, 59), self.at(10, 0)])
        with mock.patch("sentinel.extend.now_utc", lambda: next(ticks)):
            refusal = self.refusal(occ, "10:10")
        self.assertIn("stopped running", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    # -- conflicts ---------------------------------------------------------

    def test_a_shared_room_in_the_next_period_refuses_the_extension(self):
        occ_id, occ = self.live_class()
        self.occurrence(self.series(name="Spanish 1", vmr="22222@example.org",
                                    start="10:00", end="11:00",
                                    participants=("Room B", "Room C")),
                        status="pending", start="10:00", end="11:00")
        refusal = self.refusal(occ, "10:10")
        self.assertTrue(refusal.conflict)
        self.assertIn("Room B is booked for 'Spanish 1' at 10:00", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_the_refusal_names_every_colliding_room(self):
        _, occ = self.live_class()
        self.occurrence(self.series(name="Spanish 1", vmr="22222@example.org",
                                    start="10:00", end="11:00",
                                    participants=("Room A", "Room B")),
                        status="pending", start="10:00", end="11:00")
        self.assertIn("Room A, Room B are booked", str(self.refusal(occ, "10:05")))

    def test_the_vmr_being_booked_next_refuses_the_extension(self):
        # A different room list on the same alias is still a collision: two
        # classes would land in one conference.
        _, occ = self.live_class()
        self.occurrence(self.series(name="Chemistry", vmr="12345@example.org",
                                    start="10:00", end="11:00",
                                    participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        refusal = self.refusal(occ, "10:10")
        self.assertIn("VMR alias 12345@example.org is already booked", str(refusal))

    def test_an_unrelated_class_in_the_next_period_is_no_obstacle(self):
        occ_id, occ = self.live_class()
        self.occurrence(self.series(name="Physics", vmr="33333@example.org",
                                    start="10:00", end="11:00",
                                    participants=("Room C", "Room D")),
                        status="pending", start="10:00", end="11:00")
        self.extend(occ, "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")

    def test_stopping_exactly_where_the_next_class_starts_is_allowed(self):
        # Back-to-back bookings hand over cleanly here (DIAL_LEAD_TIME_SEC is
        # 0 and teardown runs before the next dial), so touching is not a
        # collision — running one minute past it is.
        occ_id, occ = self.live_class(end="10:00")
        self.occurrence(self.series(name="Spanish 1", vmr="22222@example.org",
                                    start="10:20", end="11:00",
                                    participants=("Room B",)),
                        status="pending", start="10:20", end="11:00")
        self.extend(occ, "10:20")
        self.assertEqual(self.local_end(occ_id), "10:20")
        self.assertIn("Room B is booked", str(self.refusal(self.row(occ_id), "10:21")))

    def test_a_class_already_over_is_not_a_conflict(self):
        # An earlier class in the same room this morning has been torn down;
        # it cannot be collided with.
        occ_id, occ = self.live_class()
        earlier = self.occurrence(self.series(name="Homeroom",
                                              vmr="44444@example.org",
                                              start="08:00", end="09:00"),
                                  status="completed", start="08:00", end="09:00")
        self.db.schedule.update_occurrence_status(earlier, "completed",
                                                  ended_at=datetime.now().isoformat())
        self.extend(occ, "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")

    def test_a_neighbour_that_was_itself_extended_is_seen_at_its_new_end(self):
        # The reason this checks occurrences rather than series times: the
        # neighbour has moved off its own schedule. Here the *earlier* class
        # ran over into the window this one wants.
        early_id = self.occurrence(self.series(name="Homeroom",
                                               vmr="44444@example.org",
                                               start="08:00", end="09:00",
                                               participants=("Room B",)),
                                   status="active", start="08:00", end="09:00")
        self.clock[0] = self.at(8, 55)          # before Homeroom's bell
        self.extend(self.row(early_id), "09:20")

        occ_id = self.occurrence(self.series(name="Study Hall",
                                             vmr="55555@example.org",
                                             start="09:20", end="09:50",
                                             participants=("Room B",)),
                                 status="active", start="09:20", end="09:50")
        # Extending Homeroom further now runs into Study Hall, which the
        # series-level view would have said nothing about either way.
        refusal = self.refusal(self.row(early_id), "09:30")
        self.assertIn("Room B is booked for 'Study Hall'", str(refusal))
        self.assertEqual(self.local_end(early_id), "09:20")
        self.assertEqual(self.local_end(occ_id), "09:50")

    def test_the_class_being_extended_is_never_its_own_conflict(self):
        # It overlaps its own booking by definition; excluding it is what
        # makes any extension possible at all.
        occ_id, occ = self.live_class()
        self.extend(occ, "10:10")
        self.extend(self.row(occ_id), "10:20")
        self.assertEqual(self.local_end(occ_id), "10:20")

    def test_an_unreadable_neighbour_does_not_break_the_check(self):
        occ_id, occ = self.live_class()
        other = self.series(name="Broken", vmr="66666@example.org",
                            start="10:00", end="11:00")
        self.db.conn.execute(
            "UPDATE series SET participants = 'not json' WHERE id = ?", (other,))
        self.occurrence(other, status="pending", start="10:00", end="11:00")
        # No shared rooms can be read off that row, and its VMR differs, so
        # the extension stands rather than the endpoint falling over.
        self.extend(occ, "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")


class ExternalDestinationExtendTests(ExtendTestCase):
    """Extending a class held on somebody else's bridge (#291, spec §8
    trap 2).

    `plan_extension` fed `occ["vmr_alias"]` into the occurrence conflict
    check, and a direct-external class stores `''` there — which that check
    already guarded against. So a Zoom-hosted class collided with *nothing*:
    two OAKMERE classes on one bridge could each be extended over the other,
    and the board would allow both. These tests pin the behaviour that is
    now created, not one that is restored.
    """

    def external_series(self, name, dest_id, start="09:00", end="10:00",
                        participants=("Room A", "Room B"),
                        mode=MODE_DIRECT, vmr=""):
        return self.db.schedule.insert_series(
            name, vmr, start, end, "0,1,2,3,4,5,6", TEST_DATE, TEST_DATE,
            json.dumps(list(participants)),
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=mode)

    def bridged_series(self, name, dest_id, vmr, **kwargs):
        """Bridged mode holds a conference of ours *and* the far end's
        bridge, so it can be extended over from either side."""
        return self.external_series(name, dest_id, mode=MODE_BRIDGED,
                                    vmr=vmr, **kwargs)

    def live_external_class(self, dest_id, **kwargs):
        occ_id = self.occurrence(self.external_series("OAKMERE SOC 150A",
                                                      dest_id), **kwargs)
        return occ_id, self.db.calls.occurrence_detail(occ_id)

    def setUp(self):
        super().setUp()
        self.oakmere = self.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901.4321..987654@zoomcrc.com")
        self.other = self.db.schedule.create_external_destination(
            "OAKMERE BIO 210", "10987654321@zoomcrc.com")

    def test_the_same_bridge_in_the_next_period_refuses_the_extension(self):
        occ_id, occ = self.live_external_class(self.oakmere)
        # Different rooms entirely, so only the destination is shared —
        # exactly the case the blank alias used to let through.
        self.occurrence(self.external_series("OAKMERE SOC 150B", self.oakmere,
                                             start="10:00", end="11:00",
                                             participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        refusal = self.refusal(occ, "10:10")
        self.assertTrue(refusal.conflict)
        self.assertIn("External room OAKMERE SOC 150A is already booked by "
                      "'OAKMERE SOC 150B' at 10:00", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_the_refusal_never_sends_anyone_to_look_on_pexip(self):
        """Naming a Zoom room a "VMR alias" sends whoever reads the refusal
        hunting for a conference that does not exist."""
        _, occ = self.live_external_class(self.oakmere)
        self.occurrence(self.external_series("OAKMERE SOC 150B", self.oakmere,
                                             start="10:00", end="11:00",
                                             participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        self.assertNotIn("VMR", str(self.refusal(occ, "10:10")))

    def test_a_different_bridge_in_the_next_period_is_no_obstacle(self):
        occ_id, occ = self.live_external_class(self.oakmere)
        self.occurrence(self.external_series("OAKMERE BIO 210", self.other,
                                             start="10:00", end="11:00",
                                             participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        self.extend(occ, "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")

    def test_a_vmr_class_is_no_obstacle_to_a_zoom_class(self):
        """Both store a destination the other does not use; before the fix
        the two blank aliases would not have met, but two *Zoom* classes
        would have — and this is the half that must stay quiet."""
        occ_id, occ = self.live_external_class(self.oakmere)
        self.occurrence(self.series(name="Chemistry", vmr="12345@example.org",
                                    start="10:00", end="11:00",
                                    participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        self.extend(occ, "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")

    def test_a_shared_room_still_refuses_a_zoom_class(self):
        """Room double-booking is untouched by any of this."""
        _, occ = self.live_external_class(self.oakmere)
        self.occurrence(self.external_series("OAKMERE BIO 210", self.other,
                                             start="10:00", end="11:00",
                                             participants=("Room B",)),
                        status="pending", start="10:00", end="11:00")
        self.assertIn("Room B is booked for 'OAKMERE BIO 210' at 10:00",
                      str(self.refusal(occ, "10:10")))

    def test_a_deleted_registry_row_falls_back_to_the_id(self):
        """The refusal still has to name something true when the room the
        operator picked is no longer in the registry."""
        occ_id, occ = self.live_external_class(self.oakmere)
        self.occurrence(self.external_series("OAKMERE SOC 150B", self.oakmere,
                                             start="10:00", end="11:00",
                                             participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        self.db.conn.execute("DELETE FROM external_destinations WHERE id = ?",
                             (self.oakmere,))
        refusal = self.refusal(occ, "10:10")
        self.assertIn(f"External room {self.oakmere} is already booked",
                      str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_a_bridged_neighbour_blocks_on_the_shared_bridge(self):
        """A bridged class holds the far-end room too — Pexip dials it out
        into the conference — so it is in the way of a direct class on the
        same room even though the two share no alias."""
        occ_id, occ = self.live_external_class(self.oakmere)
        self.occurrence(self.bridged_series("Bridged OAKMERE", self.oakmere,
                                            vmr="99999@example.org",
                                            start="10:00", end="11:00",
                                            participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        refusal = self.refusal(occ, "10:10")
        self.assertIn("External room OAKMERE SOC 150A is already booked by "
                      "'Bridged OAKMERE' at 10:00", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_a_bridged_class_is_blocked_on_its_conference(self):
        """The other half of what the set buys: an ordinary VMR class on
        the alias a bridged class provisioned is still a collision, and the
        refusal says so rather than naming the bridge."""
        occ_id = self.occurrence(self.bridged_series(
            "Bridged OAKMERE", self.oakmere, vmr="12345@example.org"))
        occ = self.db.calls.occurrence_detail(occ_id)
        self.occurrence(self.series(name="Chemistry",
                                    vmr="12345@example.org",
                                    start="10:00", end="11:00",
                                    participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        refusal = self.refusal(occ, "10:10")
        self.assertIn("VMR alias 12345@example.org is already booked by "
                      "'Chemistry' at 10:00", str(refusal))
        self.assertEqual(self.local_end(occ_id), "10:00")

    def test_a_bridged_class_sharing_neither_can_still_extend(self):
        occ_id = self.occurrence(self.bridged_series(
            "Bridged OAKMERE", self.oakmere, vmr="12345@example.org"))
        occ = self.db.calls.occurrence_detail(occ_id)
        self.occurrence(self.bridged_series("Other OAKMERE", self.other,
                                            vmr="99999@example.org",
                                            start="10:00", end="11:00",
                                            participants=("Room C",)),
                        status="pending", start="10:00", end="11:00")
        self.extend(occ, "10:10")
        self.assertEqual(self.local_end(occ_id), "10:10")


class ExtendedTeardownTests(ExtendTestCase):
    """The point of persisting the new end: everything downstream follows it,
    including a service that restarted in the middle."""

    def scheduler(self, clock):
        self.orch = FakeOrchestrator()
        self.alerter = FakeAlerter()
        return SchedulerThread(self.db, self.orch, self.log.append,
                               alerter=self.alerter,
                               now_fn=local_clock(lambda: clock[0]),
                               timezone_name=TZ_NAME)

    def test_teardown_waits_for_the_extended_end(self):
        occ_id, occ = self.live_class()
        self.extend(occ, "10:20")

        clock = [TEST_DAY.replace(hour=10, minute=5)]
        sched = self.scheduler(clock)
        sched.tick()
        # Past the original end, inside the extension: still running.
        self.assertIsNone(self.row(occ_id)["ended_at"])
        self.assertEqual(self.row(occ_id)["status"], "active")

        clock[0] = TEST_DAY.replace(hour=10, minute=20)
        sched.tick()
        self.assertIsNotNone(self.row(occ_id)["ended_at"])

    def test_a_restarted_service_still_tears_down_at_the_extended_time(self):
        # The acceptance criterion from the issue: a brand-new scheduler,
        # with none of the previous process's memory, reads the extension
        # off the row.
        occ_id, occ = self.live_class()
        self.extend(occ, "10:15")

        clock = [TEST_DAY.replace(hour=10, minute=10)]
        self.scheduler(clock).tick()            # "before the restart"
        self.assertIsNone(self.row(occ_id)["ended_at"])

        clock = [TEST_DAY.replace(hour=10, minute=16)]
        self.scheduler(clock).tick()            # a fresh thread, fresh state
        self.assertIsNotNone(self.row(occ_id)["ended_at"])

    def test_an_extended_class_is_not_swept_as_stale_next_day(self):
        # The stale sweep checks the real window before calling a leftover
        # row stale, and "the real window" has to mean the extended one.
        occ_id, occ = self.live_class()
        self.extend(occ, "10:30")
        clock = [TEST_DAY.replace(hour=10, minute=15)]
        sched = self.scheduler(clock)
        sched.tick()
        self.assertEqual(self.row(occ_id)["status"], "active")


class ExtendApiTests(unittest.TestCase):
    """The endpoint, its token gate, and what the board is told afterwards.

    The service reads the wall clock to decide what is on the board, and an
    extension reads it to refuse a class past its end (#402), so these pin
    it to 09:05 local on a fixed date: "one 09:00-10:00 class, running
    now", with the series times and the stored instants agreeing the way a
    materialize pass leaves them. Without that, the suite's answers would
    depend on the hour it was run at — and every extension would cross
    midnight for anyone running the tests late at night.
    """

    DATE = "2026-01-15"

    def setUp(self):
        from sentinel.config import DeviceConfig
        from sentinel.web import create_app

        self.token = "sekrit"
        config = make_config(timezone=TZ_NAME, devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2"),
        ])
        self.tz = get_zone(TZ_NAME)
        self.service = make_service(config)
        self.addCleanup(self.service.db.close)
        self.client = authenticated_client(create_app(self.service), self.token)

        self.now = [parse_local(self.DATE, "09:05", self.tz)[0]]
        for target in ("sentinel.board.now_utc", "sentinel.extend.now_utc"):
            patch = mock.patch(target, lambda: self.now[0])
            patch.start()
            self.addCleanup(patch.stop)

    def board(self):
        return self.client.get("/api/board").get_json()["classes"][0]

    def post(self, occ_id, body, token=None):
        headers = {}
        if token is not False:
            headers["X-CSRF-Token"] = token or self.token
        return self.client.post(f"/api/board/occurrences/{occ_id}/extend",
                                json=body, headers=headers)

    def add_class(self, name="Algebra 2", vmr="12345@example.org",
                  start="09:00", end="10:00", participants=("Room A", "Room B"),
                  status="active", session_id=None):
        db = self.service.db
        series_id = db.schedule.insert_series(name, vmr, start, end, "0,1,2,3,4,5,6",
                                              "2026-01-01", "2030-01-01",
                                              json.dumps(list(participants)))
        starts, _ = parse_local(self.DATE, start, self.tz)
        ends, _ = parse_local(self.DATE, end, self.tz)
        db.schedule.add_occurrence(series_id, self.DATE, store_utc(starts), store_utc(ends))
        occ_id = next(r["occurrence_id"]
                      for r in db.schedule.get_occurrences(self.DATE, self.DATE)
                      if r["series_id"] == series_id)
        db.schedule.update_occurrence_status(occ_id, status, session_id=session_id)
        return occ_id

    def live_class(self, **kwargs):
        occ_id = self.add_class(**kwargs)
        return occ_id, self.board()

    def tick_at_the_bell(self, orch):
        """A real scheduler tick five seconds past the 10:00 bell, on its own
        thread, as SchedulerThread runs it. The web thread's clock reads the
        same instant."""
        bell, _ = parse_local(self.DATE, "10:00", self.tz)
        self.now[0] = bell + timedelta(seconds=5)
        sched = SchedulerThread(self.service.db, orch, lambda m: None,
                                alerter=FakeAlerter(),
                                now_fn=local_clock(lambda: self.now[0]),
                                timezone_name=TZ_NAME)
        tick = threading.Thread(target=sched.tick, name="SchedulerThread")
        tick.start()
        self.addCleanup(tick.join, 5)
        self.addCleanup(orch.release.set)
        return tick

    def later(self, entry, minutes):
        end = datetime.strptime(entry["end_time"], "%H:%M") + timedelta(minutes=minutes)
        return end.strftime("%H:%M")

    def test_extending_moves_the_end_the_board_shows(self):
        occ_id, entry = self.live_class()
        scheduled = entry["end_time"]
        resp = self.post(occ_id, {"end_time": self.later(entry, 10)})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["end_time"], self.later(entry, 10))

        after = self.board()
        self.assertEqual(after["end_time"], self.later(entry, 10))
        self.assertEqual(after["scheduled_end_time"], scheduled)
        self.assertEqual(after["extended_by_sec"], 600)
        self.assertEqual(after["extension_cap_sec"], EXTENSION_CAP_SEC)

    def test_the_board_reports_the_cap_before_anyone_extends(self):
        _, entry = self.live_class()
        self.assertEqual(entry["extended_by_sec"], 0)
        self.assertEqual(entry["extension_cap_sec"], EXTENSION_CAP_SEC)
        # end_time and scheduled_end_time agree until an extension lands.
        self.assertEqual(entry["end_time"], entry["scheduled_end_time"])

    def test_the_endpoint_is_token_gated(self):
        occ_id, entry = self.live_class()
        for token in (False, "wrong"):
            with self.subTest(token=token):
                resp = self.post(occ_id, {"end_time": self.later(entry, 10)},
                                 token=token)
                self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.board()["end_time"], entry["end_time"])

    def test_an_unknown_occurrence_is_a_404(self):
        self.assertEqual(self.post(9999, {"end_time": "23:00"}).status_code, 404)

    def test_a_missing_or_malformed_end_time_is_a_400(self):
        occ_id, _ = self.live_class()
        for body in ({}, {"end_time": ""}, {"end_time": "later"},
                     {"end_time": "10"}):
            with self.subTest(body=body):
                self.assertEqual(self.post(occ_id, body).status_code, 400)

    def test_past_the_cap_is_a_400_with_the_latest_allowed_time(self):
        occ_id, entry = self.live_class()
        resp = self.post(occ_id, {"end_time": self.later(entry, 45)})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("The latest this one can go is",
                      resp.get_json()["description"])

    def test_a_conflict_is_a_409_naming_the_class_in_the_way(self):
        occ_id, entry = self.live_class()
        db = self.service.db
        # A second class on Room B starting when this one ends.
        start_next = entry["ends_at"]
        nxt = db.schedule.insert_series("Spanish 1", "22222@example.org",
                                        entry["end_time"], "23:59", "0,1,2,3,4,5,6",
                                        "2026-01-01", "2030-01-01",
                                        json.dumps(["Room B", "Room C"]))
        from sentinel.timeutil import parse_stored_utc
        ends = parse_stored_utc(start_next) + timedelta(hours=1)
        db.schedule.add_occurrence(nxt, entry["date"], start_next, store_utc(ends))

        resp = self.post(occ_id, {"end_time": self.later(entry, 10)})
        self.assertEqual(resp.status_code, 409)
        detail = resp.get_json()["description"]
        self.assertIn("Room B", detail)
        self.assertIn("Spanish 1", detail)
        self.assertEqual(self.board()["end_time"], entry["end_time"])

    def test_a_class_that_is_not_running_is_a_409(self):
        occ_id, entry = self.live_class(status="pending")
        resp = self.post(occ_id, {"end_time": self.later(entry, 10)})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("not running", resp.get_json()["description"])

    # -- the bell (#402) ---------------------------------------------------

    def test_an_extend_during_the_class_own_hangup_is_refused(self):
        # The tick has decided the class is over and is hanging it up, which
        # takes seconds; ended_at is written only after. The extension used
        # to be answered 200 "until 10:10" and the rooms dropped at 10:00.
        occ_id = self.add_class(session_id=701)
        orch = GatedOrchestrator(gated_session=701)
        orch.sessions[701] = "active"
        tick = self.tick_at_the_bell(orch)
        self.assertTrue(orch.reached.wait(5), "the tick never began the hangup")

        resp = self.post(occ_id, {"end_time": "10:10"})
        orch.release.set()
        tick.join(5)

        self.assertEqual(resp.status_code, 409)
        self.assertIn("past its end and is being hung up",
                      resp.get_json()["description"])
        row = self.service.db.calls.occurrence_detail(occ_id)
        self.assertIsNotNone(row["ended_at"])
        self.assertEqual(row["extended_by_sec"], 0)

    def test_an_extend_after_the_tick_snapshot_is_refused(self):
        # Two classes at one bell. The tick read both before tearing down
        # the first, and judges the second on the end it read then — so an
        # extension landing in between was accepted and then ignored.
        self.add_class(name="Homeroom", vmr="44444@example.org",
                       start="08:00", participants=("Room C",), session_id=801)
        occ_id = self.add_class(session_id=802)
        orch = GatedOrchestrator(gated_session=801)
        orch.sessions.update({801: "active", 802: "active"})
        tick = self.tick_at_the_bell(orch)
        self.assertTrue(orch.reached.wait(5), "the tick never began the hangup")

        resp = self.post(occ_id, {"end_time": "10:10"})
        orch.release.set()
        tick.join(5)

        self.assertEqual(resp.status_code, 409)
        self.assertEqual(orch.disconnects, [801, 802])
        self.assertEqual(
            self.service.db.calls.occurrence_detail(occ_id)["extended_by_sec"], 0)

    def test_an_extend_just_before_the_bell_still_goes_through(self):
        # The guard: a class that has not reached its end extends as it
        # always did, and the tick after the old bell leaves it running.
        occ_id = self.add_class(session_id=901)
        self.now[0], _ = parse_local(self.DATE, "09:59", self.tz)
        resp = self.post(occ_id, {"end_time": "10:10"})
        self.assertEqual(resp.status_code, 200)

        orch = GatedOrchestrator(gated_session=None)
        orch.sessions[901] = "active"
        self.tick_at_the_bell(orch).join(5)
        self.assertEqual(orch.disconnects, [])
        self.assertIsNone(self.service.db.calls.occurrence_detail(occ_id)["ended_at"])


if __name__ == "__main__":
    unittest.main()
