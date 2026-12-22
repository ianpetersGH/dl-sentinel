"""The board and T-10 check agree on handoffs and probe timestamp age."""
import os
import time
import unittest
from datetime import timedelta
from unittest import mock

from fixtures import local_clock, make_config
from sentinel.board import class_board
from sentinel.dialout_probe import PROBE_CONNECTED
from sentinel.readiness import compute_class_readiness
from sentinel.timeutil import get_zone, parse_local, store_utc
from test_scheduler import TEST_DATE, TEST_DAY, SchedulingTestCase


class BoardHandoffTests(SchedulingTestCase):
    def setUp(self):
        super().setUp()
        self.config = make_config(sip=True, auto_answer=True)
        self.clock = TEST_DAY.replace(hour=8, minute=50)
        self.now = local_clock(lambda: self.clock)()
        self.fleet = {room: {"status": "IN_CALL", "call_info": {
            "far_end": "sip:11111@example.org"}} for room in ("Room A", "Room B")}
        self.previous = self.occurrence(self.add_series(
            name="Previous class", vmr="11111@example.org", start="08:00", end="09:00"))
        self.db.schedule.update_occurrence_status(self.previous, "active")
        self.next = self.occurrence(self.add_series(name="Next class"))
        tz = get_zone(self.config.timezone)
        for occ in self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE):
            self.db.schedule.set_occurrence_instants(
                occ["occurrence_id"],
                store_utc(parse_local(TEST_DATE, occ["start_time"], tz)[0]),
                store_utc(parse_local(TEST_DATE, occ["end_time"], tz)[0]))

    def board_readiness(self):
        with mock.patch("sentinel.board.now_utc", return_value=self.now):
            board = class_board(self.db, self.config, [], self.fleet,
                                pexip_configured=True)
        return next(c["readiness"] for c in board["classes"]
                    if c["occurrence_id"] == self.next)

    def test_normal_back_to_back_handoff_is_ready_on_the_board(self):
        readiness = self.board_readiness()
        self.assertTrue(readiness["ready"], readiness)
        self.assertTrue(all(not room["busy"] for room in readiness["rooms"]))

    def test_extension_past_the_next_bell_still_blocks(self):
        with self.db.locked():
            self.db.conn.execute(
                "UPDATE occurrences SET ends_at_utc = ?, extended_by_sec = 300 WHERE id = ?",
                (store_utc(self.now + timedelta(minutes=15)), self.previous))
        readiness = self.board_readiness()
        self.assertFalse(readiness["ready"])
        self.assertIn("Room A is busy in another call", readiness["reasons"])

    def test_unrelated_call_is_not_a_handoff(self):
        self.fleet["Room A"]["call_info"]["far_end"] = "99999@example.org"
        self.assertIn("Room A is busy in another call", self.board_readiness()["reasons"])

    def test_ended_failed_class_does_not_excuse_a_lingering_call(self):
        self.db.schedule.update_occurrence_status(
            self.previous, "failed", ended_at=store_utc(self.now))
        self.assertFalse(self.board_readiness()["ready"])

    def test_closed_room_is_not_expected_to_handoff(self):
        with self.db.locked():
            self.db.conn.execute("UPDATE occurrences SET closed_rooms = ? WHERE id = ?",
                                 ('["Room A"]', self.previous))
        self.assertIn("Room A is busy in another call", self.board_readiness()["reasons"])

    @unittest.skipUnless(hasattr(time, "tzset"), "requires host timezone control")
    def test_board_and_scheduler_age_utc_probes_independent_of_host_zone(self):
        # New probes carry UTC. An LA host and NY classes must agree
        # on elapsed freshness at the exact seven-day boundary.
        try:
            with mock.patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
                time.tzset()
                self.fleet = {room: {"status": "OK"} for room in self.fleet}
                probe_at = (self.now
                            - timedelta(days=7) + timedelta(minutes=1))
                for room in self.fleet:
                    self.db.fleet.record_dialout_probe(room, probe_at.isoformat(), PROBE_CONNECTED)
                board = self.board_readiness()
                self.orch.pexip = object()
                scheduler = self.scheduler(config=self.config, fleet_fn=lambda: self.fleet)
                occ = next(o for o in self.db.schedule.get_pending_occurrences_for_day(TEST_DATE)
                           if o["occurrence_id"] == self.next)
                with mock.patch("sentinel.scheduler.compute_class_readiness",
                                wraps=compute_class_readiness) as check:
                    scheduler._maybe_check_readiness(occ, self.now, self.now + timedelta(minutes=10))
                scheduled = compute_class_readiness(**check.call_args.kwargs)
                self.assertEqual(board["dialout_state"], "verified")
                self.assertEqual(scheduled["dialout_state"], "verified")
        finally:
            time.tzset()
