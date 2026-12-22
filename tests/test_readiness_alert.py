"""The scheduler's T-10 readiness alert (#97).

#62 shipped the readiness computation and the board's green light, but the
computation ran only when someone fetched /api/board — an un-ready class that
nobody was looking at was still discovered at the bell. These tests are about
the proactive pass: it fires once, in the window, off the poller's fleet
snapshot, and never touches a codec.
"""

import unittest
from datetime import timedelta

from fixtures import make_config
from test_scheduler import TEST_DATE, TEST_DAY, SchedulingTestCase
from sentinel.constants import STATUS_DOWN, STATUS_IN_CALL, STATUS_OK
from sentinel.dialout_probe import PROBE_CONNECTED
from sentinel.scheduler import READINESS_LEAD_SEC


class ReadinessAlertTests(SchedulingTestCase):
    """Rooms are "Room A"/"Room B" from make_config; the class starts 09:00,
    so the T-10 window opens at 08:50 and closes at the bell."""

    T_MINUS_10 = TEST_DAY.replace(hour=8, minute=50)

    def fleet(self, room_a=STATUS_OK, room_b=STATUS_OK):
        return {"Room A": {"status": room_a, "call_info": None},
                "Room B": {"status": room_b, "call_info": None}}

    def sched(self, fleet=None, config=None, aliases=None, **kwargs):
        """A scheduler wired the way the service wires it, with the VMR alias
        cache pre-seeded as a materialize pass would leave it."""
        if config is None:
            config = make_config(sip=True, auto_answer=True)
        sched = self.scheduler(config=config,
                              fleet_fn=lambda: (self.fleet() if fleet is None
                                                else fleet),
                              **kwargs)
        sched.known_vmr_aliases = aliases
        return sched

    def occ_at(self, start="09:00", end="10:00", **kwargs):
        sid = self.add_series(start=start, end=end, **kwargs)
        return self.occurrence(sid)

    def messages(self, title="Class Not Ready"):
        return [m for t, m in self.alerter.alerts if t == title]

    # -- the alert itself ---------------------------------------------

    def test_a_down_room_is_alerted_ten_minutes_out(self):
        occ = self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = self.T_MINUS_10
        sched.tick()

        self.assertEqual(self.alerter.titles(), ["Class Not Ready"])
        message = self.messages()[0]
        self.assertIn("Room A is DOWN", message)
        self.assertIn("Algebra 2", message)
        self.assertIn("09:00", message)
        # Scoped to the occurrence, so the board and the alert log agree
        # about which class is in trouble.
        self.assertEqual(self.alerter.raised[0]["occurrence_id"], occ)
        # Critical, as the in-app alerting spec's classification table has it
        # — the panel colors it, which is what makes a ten-minute warning
        # land on a wall display nobody is obliged to be watching.
        self.assertEqual(self.alerter.raised[0]["severity"], "critical")
        self.assertEqual(self.status_of(occ), "pending")

    def test_a_busy_room_is_alerted(self):
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_b=STATUS_IN_CALL))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("Room B is busy in another call", self.messages()[0])

    # -- back-to-back classes in the same rooms (#550) ------------------

    def in_call_with(self, far_end):
        return {room: {"status": STATUS_IN_CALL,
                       "call_info": {"far_end": far_end}}
                for room in ("Room A", "Room B")}

    def earlier_class(self, end="08:57", status="active"):
        """Room A and Room B's previous class, on air at T-10."""
        sid = self.add_series(name="Micro", vmr="11111@example.org",
                              start="08:00", end=end)
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, status)
        return occ

    def test_rooms_still_in_the_class_before_are_not_busy(self):
        # 2026-11-30: Digital Arts 10:18-11:00 then Sports
        # Marketing 11:03 in the same rooms raised a critical at 10:53.
        self.earlier_class()
        self.occ_at()
        sched = self.sched(fleet=self.in_call_with("sip:11111@example.org"))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.messages(), [])

    def test_an_earlier_class_ending_after_the_bell_still_blocks(self):
        # Extended (or simply scheduled) past this bell: a real conflict.
        self.earlier_class(end="09:05")
        self.occ_at()
        sched = self.sched(fleet=self.in_call_with("sip:11111@example.org"))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("Room A is busy in another call", self.messages()[0])

    def test_a_call_that_is_not_the_earlier_class_is_still_busy(self):
        self.earlier_class()
        self.occ_at()
        sched = self.sched(fleet=self.in_call_with("sip:99999@example.org"))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("Room B is busy in another call", self.messages()[0])

    def test_an_earlier_class_already_torn_down_does_not_excuse_a_call(self):
        # Ended means its rooms should be free; a room still in that call
        # is stuck, which the stacked-call handling owns at the bell.
        occ = self.earlier_class()
        self.db.schedule.update_occurrence_status(occ, "completed")
        self.occ_at()
        sched = self.sched(fleet=self.in_call_with("sip:11111@example.org"))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("Room A is busy in another call", self.messages()[0])

    def test_a_missing_vmr_is_alerted(self):
        # The half of the value that #96 unlocked: with the alias cache
        # established, a VMR that Pexip does not have is a blocker.
        self.occ_at()
        sched = self.sched(aliases={"99999@example.org"})
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("VMR 12345@example.org missing on Pexip",
                      self.messages()[0])

    def test_every_reason_is_listed_not_just_the_first(self):
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN,
                                           room_b=STATUS_IN_CALL),
                           aliases={"99999@example.org"})
        self.clock = self.T_MINUS_10
        sched.tick()
        message = self.messages()[0]
        for reason in ("VMR 12345@example.org missing on Pexip",
                       "Room A is DOWN", "Room B is busy in another call"):
            self.assertIn(reason, message)

    def test_a_room_missing_from_config_is_alerted(self):
        self.occ_at(participants=("Room A", "Room Z"))
        sched = self.sched()
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("Room Z not in config", self.messages()[0])

    def test_a_ready_class_is_silent(self):
        self.occ_at()
        sched = self.sched(aliases={"12345@example.org"})
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    def test_an_unproven_room_does_not_alert(self):
        # `ready` means "no blocker was observed" — a room whose dial-out
        # reachability has never been demonstrated is not a blocker, or the
        # alert would fire for every class on a fleet with no probe history.
        self.occ_at()
        sched = self.sched(aliases={"12345@example.org"})
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    def test_a_recorded_probe_does_not_change_the_verdict(self):
        # Probes feed the tri-state, not `ready`: a verified room on an
        # otherwise-fine class stays silent.
        self.db.fleet.record_dialout_probe("Room A", TEST_DAY.isoformat(),
                                           PROBE_CONNECTED)
        self.occ_at()
        sched = self.sched(aliases={"12345@example.org"})
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    # -- the window ---------------------------------------------------

    def test_silent_before_the_window_opens(self):
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = TEST_DAY.replace(hour=8, minute=49)
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])
        # ...and fires as soon as it does.
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.titles(), ["Class Not Ready"])

    def test_the_window_opens_exactly_at_the_lead(self):
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        start = TEST_DAY.replace(hour=9, minute=0)
        self.clock = start - timedelta(seconds=READINESS_LEAD_SEC)
        sched.tick()
        self.assertEqual(self.alerter.titles(), ["Class Not Ready"])

    def test_no_readiness_alert_at_or_after_the_bell(self):
        # Past the bell the class is being dialled and the real leg outcomes
        # are the better answer — "Class Failed to Connect", not a preflight.
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertNotIn("Class Not Ready", self.alerter.titles())

    def test_a_service_that_started_late_does_not_backfill_the_warning(self):
        # First tick is already past the start: the class dials, and no
        # stale T-10 warning is raised about a moment that has passed.
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = TEST_DAY.replace(hour=9, minute=30)
        sched.tick()
        self.assertNotIn("Class Not Ready", self.alerter.titles())

    # -- rate limiting and hygiene ------------------------------------

    def test_fires_once_per_occurrence_not_once_per_tick(self):
        # The tick runs every 10 seconds and a down room stays down until
        # someone walks into it; 60 alerts would bury the one that matters.
        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        for minute, second in ((50, 0), (50, 10), (55, 0), (59, 50)):
            self.clock = TEST_DAY.replace(hour=8, minute=minute, second=second)
            sched.tick()
        # Only the readiness alerts: hand-advancing the fake clock several
        # minutes between ticks also trips the clock-jump check.
        self.assertEqual(len(self.messages()), 1)

    def test_a_room_that_recovers_after_the_check_is_not_re_checked(self):
        # One check per occurrence: the answer is not revisited, which is
        # also why it is a warning rather than a status change.
        fleet = self.fleet(room_a=STATUS_DOWN)
        self.occ_at()
        sched = self.sched(fleet=fleet)
        self.clock = self.T_MINUS_10
        sched.tick()
        fleet["Room A"]["status"] = STATUS_OK
        self.clock = TEST_DAY.replace(hour=8, minute=55)
        sched.tick()
        self.assertEqual(len(self.messages()), 1)

    def test_bookkeeping_is_pruned_when_the_occurrence_ends(self):
        # Audit F27: the one thread that must not die does not accumulate a
        # set entry per occurrence ever scheduled.
        occ = self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn(occ, sched._readiness_checked)

        self.clock = TEST_DAY.replace(hour=10, minute=1)
        sched.tick()
        self.assertNotIn(occ, sched._readiness_checked)

    def test_each_class_is_checked_on_its_own(self):
        self.occ_at(start="09:00", end="10:00")
        self.occ_at(name="Spanish 1", vmr="22222@example.org",
                    start="09:00", end="10:00")
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.titles(),
                         ["Class Not Ready", "Class Not Ready"])
        self.assertEqual(
            sorted(a["occurrence_id"] for a in self.alerter.raised),
            sorted(r["occurrence_id"]
                   for r in self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE)))

    # -- never a side effect ------------------------------------------

    def test_the_check_never_dials(self):
        # "It writes a readiness result and nothing else" — a preflight that
        # rang a codec would be worse than no preflight at all.
        occ = self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.orch.ops, [])
        self.assertEqual(self.status_of(occ), "pending")

    def test_an_unready_class_still_dials_at_the_bell(self):
        # The warning is advisory: the rooms may still dial in themselves,
        # so a T-10 blocker must not cancel the class.
        occ = self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.status_of(occ), "active")

    # -- degrading safely ---------------------------------------------

    def test_no_fleet_reader_means_no_check(self):
        # Every room would read as DOWN, so a scheduler with no fleet_fn
        # says nothing rather than alerting on every class.
        self.occ_at()
        sched = self.scheduler(config=make_config(sip=True, auto_answer=True))
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    def test_no_config_means_no_check(self):
        # Same direction for a missing device list: every room would read as
        # "not in config".
        self.occ_at()
        sched = self.scheduler(fleet_fn=self.fleet)
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    def test_an_empty_fleet_snapshot_alerts_honestly(self):
        # Distinct from having no reader: the poller has answered and the
        # rooms are not in it, which really is un-ready.
        self.occ_at()
        sched = self.sched(fleet={})
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertIn("Room A is DOWN", self.messages()[0])

    def test_an_unknown_alias_set_does_not_flag_the_vmr(self):
        # None is load-bearing (#96): an unreachable Pexip must not report
        # every class as missing its VMR.
        self.occ_at()
        sched = self.sched(aliases=None)
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    def test_a_raising_fleet_reader_does_not_kill_the_tick(self):
        occ = self.occ_at()

        def boom():
            raise RuntimeError("state lock exploded")

        sched = self.scheduler(config=make_config(sip=True, auto_answer=True), fleet_fn=boom)
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])
        # The tick completed, so the class still dials at the bell.
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.status_of(occ), "active")

    def test_an_unreadable_participant_list_is_left_to_the_dial(self):
        # _start_occurrence owns that alert; the preflight does not
        # duplicate it, and does not compute readiness over nothing.
        sid = self.add_series(start="09:00", end="10:00")
        self.db.conn.execute(
            "UPDATE series SET participants = 'not json' WHERE id = ?", (sid,))
        self.occurrence(sid)
        sched = self.sched()
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertEqual(self.alerter.alerts, [])

    def test_registered_aliases_reader_is_consulted(self):
        seen = []

        def registered():
            seen.append(True)
            return {"roomA@example.org"}

        self.occ_at()
        sched = self.sched(fleet=self.fleet(room_a=STATUS_DOWN),
                           registered_aliases_fn=registered)
        self.clock = self.T_MINUS_10
        sched.tick()
        self.assertTrue(seen)


if __name__ == "__main__":
    unittest.main()
