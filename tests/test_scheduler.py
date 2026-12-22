"""Materializer expansion and SchedulerThread occurrence transitions.

The scheduler is driven by tick() with an injected clock rather than by
starting the thread, so every transition is deterministic and no test sleeps.
"""

import contextlib
import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sentinel.timeutil as timeutil_module
import test_stacked
from fixtures import leg_named, local_clock, make_config, seed_session
from helpers import FakeAlerter, edit_mid_materialize, fast_clock
from helpers import FakePexipConfig as FakePexip
from helpers import CallListCodec, NodePexip
from sentinel import reports
from sentinel.constants import SERVICE_EVENT_DEVICE, SEV_CRITICAL, SEV_WARNING
from sentinel.scheduler import MIDCALL_CHECK_SEC
from sentinel.db import DB
from sentinel.materialize import Materializer
from sentinel.orchestrator import Orchestrator
from sentinel.pexip import PexipError
from sentinel.scheduler import SchedulerThread


# A fixed date in the past, so the real-clock Materializer inside tick()
# finds nothing to expand and cannot interfere with hand-built occurrences.
TEST_DAY = datetime(2026, 1, 15)          # a Thursday (weekday 3)
TEST_DATE = "2026-01-15"


class FakeOrchestrator:
    operation = staticmethod(contextlib.nullcontext)
    occurrence_command = staticmethod(lambda _occurrence_id: contextlib.nullcontext())

    def __init__(self):
        self.pexip = None
        self.connects = []
        self.occurrence_ids = []
        self.auto_reconnects = []
        self.ends_in_secs = []
        self.destination_kinds = []
        self.external_sites = []
        self.disconnects = []
        self.forced = []
        self.forced_kinds = []
        self.sessions = {}
        self._next_id = 500
        self.connect_error = None
        self.force_failures = []
        self.teardown_failures = []
        self.quality_degraded = []
        self.quality_samples = 0
        self.adhoc_ids = []
        self.monitor_calls = []
        self.monitor_ends = []
        # Every connect/teardown/force in call order, for the back-to-back
        # tests: "torn down before dialled" is an ordering claim, and the
        # per-kind lists above cannot express it.
        self.ops = []

    def connect_now(self, participants, destination, occurrence_id=None,
                    auto_reconnect=True, external_sites=None,
                    destination_kind=None, ends_in_sec=None):
        if self.connect_error:
            raise RuntimeError(self.connect_error)
        self._next_id += 1
        self.connects.append((list(participants), destination))
        self.external_sites.append(list(external_sites or []))
        self.occurrence_ids.append(occurrence_id)
        self.auto_reconnects.append(auto_reconnect)
        self.ends_in_secs.append(ends_in_sec)
        # What the scheduler resolved this class' destination to (#291).
        # None for a VMR class, which is what leaves the real connect_now
        # classifying the string exactly as it did before.
        self.destination_kinds.append(destination_kind)
        self.ops.append(("connect", destination))
        self.sessions[self._next_id] = "connecting"
        return self._next_id

    def has_session(self, session_id):
        return session_id in self.sessions

    def session_state(self, session_id):
        return self.sessions.get(session_id)

    def all_rooms_held_for_p2p(self, session_id):
        return False

    def disconnect(self, session_id):
        if session_id not in self.sessions:
            raise ValueError(f"unknown session: {session_id}")
        self.disconnects.append(session_id)
        return True

    def teardown(self, session_id):
        if session_id not in self.sessions:
            raise ValueError(f"unknown session: {session_id}")
        self.disconnects.append(session_id)
        self.ops.append(("teardown", session_id))
        return list(self.teardown_failures)

    def sample_quality(self, session_id, background=False):
        self.quality_samples += 1
        return None if background else list(self.quality_degraded)

    def degraded_legs(self, session_id):
        return list(self.quality_degraded)

    def adhoc_session_ids(self):
        return list(self.adhoc_ids)

    def monitor_session(self, session_id, background=True, ends_in_sec=None):
        self.monitor_calls.append(session_id)
        self.monitor_ends.append(ends_in_sec)

    def teardown_persisted(self, row):
        return self.force_disconnect(
            [leg["device_name"] for leg in row["legs"]
             if not leg.get("external_destination")],
            row["destination"], destination_kind=row.get("destination_kind"))

    def force_disconnect(self, participants, destination, *,
                         destination_kind=None):
        # The kind the call log froze, which teardown.py now hands over
        # instead of leaving force_disconnect to classify() the string (#291).
        self.forced_kinds.append(destination_kind)
        self.forced.append((list(participants), destination))
        self.ops.append(("force_disconnect", destination))
        return list(self.force_failures)


class SchedulingTestCase(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.orch = FakeOrchestrator()
        self.alerter = FakeAlerter()
        self.log = []
        self.clock = TEST_DAY

    def tearDown(self):
        self.db.close()

    def scheduler(self, config=None, fleet_fn=None,
                  registered_aliases_fn=None):
        return SchedulerThread(self.db, self.orch, self.log.append,
                               alerter=self.alerter, config=config,
                               now_fn=local_clock(lambda: self.clock),
                               fleet_fn=fleet_fn,
                               registered_aliases_fn=registered_aliases_fn)

    def add_series(self, name="Algebra 2", vmr="12345@example.org",
                   start="09:00", end="10:00", days="3",
                   start_date=TEST_DATE, end_date=TEST_DATE,
                   participants=("Room A", "Room B"), auto_reconnect=True,
                   host_view=None, external_sites=None, paused=False):
        return self.db.schedule.insert_series(name, vmr, start, end, days,
                                              start_date, end_date,
                                              json.dumps(list(participants)),
                                              auto_reconnect=auto_reconnect,
                                              host_view=host_view,
                                              external_sites=(json.dumps(external_sites)
                                                              if external_sites else None),
                                              paused=paused)

    def occurrence(self, series_id, date=TEST_DATE):
        s = self.db.schedule.get_series(series_id)
        status = "paused" if s and s.get("paused") else "pending"
        self.db.schedule.add_occurrence(series_id, date, status=status)
        # Matched by series_id, not just [0]: two series sharing a date
        # (e.g. a stale-backlog test with several series on the same day)
        # would otherwise silently hand back the same occurrence every time.
        return next(r["occurrence_id"] for r in self.db.schedule.get_occurrences(date, date)
                    if r["series_id"] == series_id)

    def status_of(self, occurrence_id):
        rows = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        return next(r["status"] for r in rows
                    if r["occurrence_id"] == occurrence_id)


class MaterializerTests(SchedulingTestCase):
    def _future_series(self, days, span_days=7, **kw):
        start = datetime.now()
        end = start + timedelta(days=span_days)
        return self.add_series(days=days,
                               start_date=start.strftime("%Y-%m-%d"),
                               end_date=end.strftime("%Y-%m-%d"), **kw)

    def test_expands_only_matching_weekdays(self):
        weekday = datetime.now().weekday()
        sid = self._future_series(days=str(weekday))
        Materializer(self.db, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertTrue(rows)
        self.assertTrue(all(
            datetime.strptime(r["date"], "%Y-%m-%d").weekday() == weekday
            for r in rows))
        self.assertTrue(all(r["series_id"] == sid for r in rows))

    def test_is_idempotent(self):
        self._future_series(days=str(datetime.now().weekday()))
        mat = Materializer(self.db, log_fn=self.log.append)
        mat.run()
        first = len(self.db.schedule.get_occurrences("2000-01-01", "2100-01-01"))
        mat.run()
        self.assertEqual(len(self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")),
                         first)

    def test_respects_horizon(self):
        self._future_series(days="0,1,2,3,4,5,6", span_days=365)
        Materializer(self.db, horizon_days=3, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertLessEqual(len(rows), 4)      # today + 3 days

    def test_skips_exception_days(self):
        weekday = datetime.now().weekday()
        self._future_series(days=str(weekday))
        skipped = None
        for offset in range(0, 14):
            day = datetime.now() + timedelta(days=offset)
            if day.weekday() == weekday:
                skipped = day.strftime("%Y-%m-%d")
                break
        self.db.schedule.add_exception_day(skipped, "Snow day")
        Materializer(self.db, log_fn=self.log.append).run()
        dates = [r["date"] for r in self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")]
        self.assertNotIn(skipped, dates)

    def test_expands_paused_series_with_paused_status(self):
        weekday = str(datetime.now().weekday())
        self._future_series(days=weekday, paused=True)
        Materializer(self.db, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertGreaterEqual(len(rows), 1)
        for r in rows:
            self.assertEqual(r["status"], "paused")

    def test_malformed_series_is_skipped_not_raised(self):
        # A bad days_of_week used to raise out of the scheduler thread and
        # kill it permanently — on this run and on every restart after.
        self.db.schedule.insert_series("Broken", "1@x", "09:00", "10:00", "not-a-day",
                                       TEST_DATE, TEST_DATE, json.dumps(["Room A"]))
        good = self._future_series(days=str(datetime.now().weekday()),
                                   name="Good", vmr="2@x")
        Materializer(self.db, log_fn=self.log.append).run()   # must not raise
        rows = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")
        self.assertTrue(rows)
        self.assertTrue(all(r["series_id"] == good for r in rows))

    def test_malformed_date_is_skipped_not_raised(self):
        self.db.schedule.insert_series("Broken", "1@x", "09:00", "10:00", "0",
                                       "not-a-date", TEST_DATE, json.dumps(["Room A"]))
        Materializer(self.db, log_fn=self.log.append).run()

    def test_uses_the_configured_timezone_not_the_host_clock(self):
        # F12: Materializer.run used to seed "today" from the bare host
        # clock (datetime.now()) instead of the configured timezone.
        # 02:00 UTC on 2026-03-05 is still 2026-03-04 evening in
        # America/New_York (UTC-5 before that spring's DST change) — a
        # one-off series for "today" in NY (03-04) must still materialize
        # even though the UTC calendar date has already rolled over.
        fixed = datetime(2026, 3, 5, 2, 0, tzinfo=timezone.utc)
        original = timeutil_module.now_utc
        timeutil_module.now_utc = lambda: fixed
        try:
            self.add_series(days="2", start_date="2026-03-04",
                            end_date="2026-03-04")     # a Wednesday
            created = Materializer(self.db, log_fn=self.log.append,
                                   timezone_name="America/New_York").run()
            self.assertEqual(created, 1)
            rows = self.db.schedule.get_occurrences("2026-03-04", "2026-03-04")
            self.assertEqual(len(rows), 1)
        finally:
            timeutil_module.now_utc = original


class MaterializeVsEditTests(SchedulingTestCase):
    """A schedule edit that lands while a materialize pass is inserting
    (#407). Each of these drops unfired rows for the next pass to rebuild;
    the pass already running used to put them straight back from its stale
    reading, and add_occurrence never overwrites, so no later pass fixed
    them. The edit now waits for the pass and wins."""

    def setUp(self):
        super().setUp()
        tz = timeutil_module.DEFAULT_TIMEZONE
        today = datetime.strptime(timeutil_module.local_today(tz), "%Y-%m-%d")
        self.today = today.strftime("%Y-%m-%d")
        self.date = (today + timedelta(days=2)).strftime("%Y-%m-%d")
        self.sid = self.add_series(
            days="0,1,2,3,4,5,6", start_date=self.today,
            end_date=(today + timedelta(days=7)).strftime("%Y-%m-%d"))
        self.materialize()                   # the rows already exist

    def materialize(self):
        Materializer(self.db, log_fn=self.log.append).run()

    def edit_mid_pass(self, edit):
        edit_mid_materialize(
            self.db, Materializer(self.db, log_fn=self.log.append), edit)
        self.materialize()                   # the pass the edit triggers

    def test_a_no_school_day_added_mid_pass_keeps_its_classes_off(self):
        self.edit_mid_pass(lambda: self.db.schedule.add_exception_day(self.date, "Snow"))
        self.assertEqual(self.db.schedule.get_occurrences(self.date, self.date), [])
        self.assertEqual(self.db.schedule.get_pending_occurrences_for_day(self.date), [])

    def test_a_time_edit_mid_pass_moves_the_bell(self):
        s = self.db.schedule.get_series(self.sid)
        self.edit_mid_pass(lambda: self.db.schedule.update_series(
            self.sid, s["name"], s["vmr_alias"], "13:00", "14:00",
            s["days_of_week"], s["start_date"], s["end_date"],
            s["participants"], self.today))
        (occ,) = self.db.schedule.get_occurrences(self.date, self.date)
        starts, _ = timeutil_module.parse_local(self.date, "13:00",
                                                timeutil_module.get_zone())
        self.assertEqual(occ["starts_at_utc"], timeutil_module.store_utc(starts))

    def test_a_series_retired_mid_pass_stays_retired(self):
        self.edit_mid_pass(
            lambda: self.db.schedule.deactivate_series(self.sid, self.today))
        self.assertEqual(self.db.schedule.get_pending_occurrences_for_day(self.date), [])


class CancelledOccurrenceTests(SchedulingTestCase):
    """One class called off on one date (#312).

    The rule in `cancellations` is the truth and the occurrence row is the
    projection of it, so every test here is really asking the same
    question: does the rule still win after the materializer has run
    again?
    """

    def setUp(self):
        super().setUp()
        # The materializer only ever looks forward, so these dates are
        # relative to the real clock rather than TEST_DAY, which is in the
        # past. The scheduler-tick tests below keep TEST_DATE: they build
        # the occurrence by hand and drive a fake clock.
        day = datetime.now() + timedelta(days=3)
        self.future = day.strftime("%Y-%m-%d")
        self.future_dow = str(day.weekday())

    def future_series(self, **kw):
        return self.add_series(days=self.future_dow, start_date=self.future,
                               end_date=self.future, **kw)

    def test_a_rule_materializes_a_cancelled_row(self):
        sid = self.future_series()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        Materializer(self.db, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences(self.future, self.future)
        self.assertEqual([r["status"] for r in rows], ["cancelled"])
        self.assertEqual(rows[0]["cancel_reason"], "field trip")

    def test_two_passes_are_idempotent(self):
        sid = self.future_series()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        mat = Materializer(self.db, log_fn=self.log.append)
        mat.run()
        mat.run()
        rows = self.db.schedule.get_occurrences(self.future, self.future)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "cancelled")

    def test_cancelling_an_existing_row_survives_a_later_pass(self):
        # The acceptance case: the row is cancelled first and the
        # materializer runs afterwards, which is what a nightly pass or a
        # restart does. add_occurrence never overwrites, so it stays.
        sid = self.future_series()
        Materializer(self.db, log_fn=self.log.append).run()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        Materializer(self.db, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences(self.future, self.future)
        self.assertEqual([r["status"] for r in rows], ["cancelled"])

    def test_a_paused_series_cancels_too(self):
        sid = self.future_series(paused=True)
        self.db.schedule.add_cancellation(sid, self.future)
        Materializer(self.db, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences(self.future, self.future)
        self.assertEqual([r["status"] for r in rows], ["cancelled"])

    def test_an_exception_day_wins_over_a_cancellation(self):
        # The district is shut: no row at all, not a cancelled one.
        sid = self.future_series()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        self.db.schedule.add_exception_day(self.future, "snow day")
        Materializer(self.db, log_fn=self.log.append).run()
        self.assertEqual(self.db.schedule.get_occurrences(self.future, self.future), [])

    def test_an_exception_day_clears_a_cancelled_row(self):
        sid = self.future_series()
        Materializer(self.db, log_fn=self.log.append).run()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        # The count is what the snow day itself called off, so the class
        # already cancelled by hand is not in it — but its row goes.
        self.assertEqual(self.db.schedule.add_exception_day(self.future, "snow day"), 0)
        self.assertEqual(self.db.schedule.get_occurrences(self.future, self.future), [])

    def test_editing_the_series_regenerates_the_cancelled_row(self):
        sid = self.future_series()
        Materializer(self.db, log_fn=self.log.append).run()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        self.db.schedule.update_series(sid, "Algebra 2", "12345@example.org",
                                       "10:00", "11:00", self.future_dow,
                                       self.future, self.future,
                                       json.dumps(["Room A"]), today=self.future)
        self.assertEqual(self.db.schedule.get_occurrences(self.future, self.future), [])
        Materializer(self.db, log_fn=self.log.append).run()
        rows = self.db.schedule.get_occurrences(self.future, self.future)
        self.assertEqual([r["status"] for r in rows], ["cancelled"])

    def test_retiring_the_series_clears_the_cancelled_row(self):
        sid = self.future_series()
        Materializer(self.db, log_fn=self.log.append).run()
        self.db.schedule.add_cancellation(sid, self.future, "field trip")
        cancelled, live = self.db.schedule.deactivate_series(sid, today=self.future)
        self.assertEqual(cancelled, 1)
        self.assertFalse(live)
        self.assertEqual(self.db.schedule.get_occurrences(self.future, self.future), [])

    def test_a_cancelled_class_is_never_dialled(self):
        # The acceptance case: cancelling stops dialling. 'cancelled' is in
        # neither status grouping, so the tick never claims the row — and
        # the window closing must not mark it missed either.
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.add_cancellation(sid, TEST_DATE, "field trip")
        self.assertEqual(self.status_of(occ), "cancelled")
        sched = self.scheduler()

        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "cancelled")

        self.clock = TEST_DAY.replace(hour=10, minute=5)
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "cancelled")

    def test_a_restored_class_dials_normally(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.add_cancellation(sid, TEST_DATE, "field trip")
        self.db.schedule.remove_cancellation(sid, TEST_DATE)
        self.assertEqual(self.status_of(occ), "pending")
        sched = self.scheduler()

        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.status_of(occ), "active")


class SyncVmrTests(SchedulingTestCase):
    def test_creates_only_missing_aliases(self):
        self.add_series(name="Algebra", vmr="11111@x")
        self.add_series(name="Ecology", vmr="22222@x", start="11:00", end="12:00")
        pexip = FakePexip(conferences=[
            {"name": "Whatever", "aliases": [{"alias": "11111@x"}]},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [("Ecology", ["22222@x"])])

    def test_sync_vmrs_skips_paused_series(self):
        self.add_series(name="Paused Series", vmr="99999@x", paused=True)
        pexip = FakePexip(conferences=[])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])

    def test_layout_falls_back_to_the_configured_default(self):
        self.add_series(name="Algebra", vmr="11111@x")
        pexip = FakePexip(default_host_view="four_mains_zero_pips")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        # guest_view stays unset: Pexip reads that as "inherit the host
        # view", which is the behaviour a class wants.
        self.assertEqual(pexip.created_views,
                         [("Algebra", "four_mains_zero_pips", None)])

    def test_series_layout_overrides_the_configured_default(self):
        self.add_series(name="Algebra", vmr="11111@x",
                        host_view="nine_mains_zero_pips")
        pexip = FakePexip(default_host_view="four_mains_zero_pips")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created_views,
                         [("Algebra", "nine_mains_zero_pips", None)])

    def test_no_layout_configured_sends_nothing(self):
        # Pexip's own default then applies, exactly as before #116.
        self.add_series(name="Algebra", vmr="11111@x")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created_views, [("Algebra", None, None)])

    def test_layout_change_never_touches_an_existing_vmr(self):
        # Create-time only (#116): the alias repair below is still the only
        # thing that PATCHes a conference that already exists.
        self.add_series(name="Algebra", vmr="11111@x",
                        host_view="nine_mains_zero_pips")
        pexip = FakePexip(conferences=[
            {"name": "Algebra", "aliases": [{"alias": "11111@x"}]},
        ], default_host_view="four_mains_zero_pips")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])
        self.assertEqual(pexip.alias_updates, [])

    def test_two_series_sharing_a_vmr_create_it_once(self):
        # Keyed on name, this produced two conferences with the same alias
        # and a 4xx from Pexip on the second.
        self.add_series(name="Algebra P3", vmr="33333@x")
        self.add_series(name="Algebra P4", vmr="33333@x", start="11:00", end="12:00")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(len(pexip.created), 1)
        self.assertEqual(pexip.created[0][1], ["33333@x"])

    def test_list_failure_alerts_instead_of_passing_silently(self):
        self.add_series(vmr="44444@x")
        pexip = FakePexip(list_error="mgmt node unreachable")
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append((t, m)))
        self.assertEqual([t for t, _ in alerts], ["VMR Reconciliation Failed"])
        self.assertEqual(pexip.created, [])
        # Reporting spec §5.7: a failure that only ever alerted couldn't be
        # counted after the fact. This is the durable record it now leaves.
        kinds = [e[1] for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)]
        self.assertIn("vmr_reconciliation_failed", kinds)

    def test_create_failure_alerts(self):
        self.add_series(name="Algebra", vmr="55555@x")
        pexip = FakePexip()
        pexip.create_conference = lambda *a, **kw: (_ for _ in ()).throw(
            RuntimeError("409 duplicate"))
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append((t, m)))
        self.assertEqual([t for t, _ in alerts], ["VMR Provisioning Failed"])
        kinds = [e[1] for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)]
        self.assertIn("vmr_provisioning_failed", kinds)

    def test_bare_alias_provisions_both_forms_when_domain_known(self):
        # A codec SIP-registered under example.org dialing "60001" sends the
        # INVITE as 60001@example.org; a VMR carrying only the bare alias
        # never matches it.
        self.add_series(name="Repro", vmr="60001")
        pexip = FakePexip(sip_domain="example.org")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created,
                         [("Repro", ["60001", "60001@example.org"])])

    def test_existing_vmr_missing_domain_form_gets_it_added(self):
        # Repairs VMRs provisioned before the dual-form fix.
        self.add_series(name="Repro", vmr="60001")
        pexip = FakePexip(sip_domain="example.org", conferences=[
            {"name": "Repro", "id": 7, "aliases": [{"alias": "60001"}]},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])
        self.assertEqual(pexip.alias_updates,
                         [("Repro", ["60001@example.org"])])

    def test_existing_vmr_with_both_forms_is_left_alone(self):
        self.add_series(name="Repro", vmr="60001")
        pexip = FakePexip(sip_domain="example.org", conferences=[
            {"name": "Repro", "id": 7,
             "aliases": [{"alias": "60001"}, {"alias": "60001@example.org"}]},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])
        self.assertEqual(pexip.alias_updates, [])

    def test_domain_qualified_series_alias_is_not_doubled(self):
        self.add_series(name="Algebra", vmr="12345@example.org")
        pexip = FakePexip(sip_domain="example.org")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [("Algebra", ["12345@example.org"])])

    def test_without_a_domain_only_the_bare_form_is_created(self):
        self.add_series(name="Repro", vmr="60001")
        pexip = FakePexip()   # sip_domain unknown
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [("Repro", ["60001"])])

    def test_alias_update_failure_alerts(self):
        self.add_series(name="Repro", vmr="60001")
        pexip = FakePexip(sip_domain="example.org", conferences=[
            {"name": "Repro", "id": 7, "aliases": [{"alias": "60001"}]},
        ])
        pexip.add_conference_aliases = lambda *a, **kw: (_ for _ in ()).throw(
            RuntimeError("403 forbidden"))
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append((t, m)))
        self.assertEqual([t for t, _ in alerts], ["VMR Provisioning Failed"])
        kinds = [e[1] for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)]
        self.assertIn("vmr_provisioning_failed", kinds)


class ManagedVmrTests(SchedulingTestCase):
    """VMRs declared through the UI rather than inferred from an alias (#34)."""

    def vmr(self, name="Spanish II", alias="60001", **kw):
        return self.db.schedule.insert_vmr(name, alias, **kw)

    def test_a_declared_vmr_is_provisioned_with_its_pin_and_layouts(self):
        vid = self.vmr(pin="4821", host_view="nine_mains_zero_pips",
                       guest_view="one_main_seven_pips")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [("Spanish II", ["60001"])])
        self.assertEqual(pexip.created_pins, [("Spanish II", "4821")])
        self.assertEqual(pexip.created_views,
                         [("Spanish II", "nine_mains_zero_pips",
                           "one_main_seven_pips")])
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["provision_state"], "created")
        self.assertEqual(row["pexip_conference_id"], "1")

    def test_a_vmr_needs_no_series_to_be_provisioned(self):
        # The whole point of the table: define the room first, put a class
        # in it afterwards. Before #34 an alias with no series was invisible.
        self.vmr(alias="60002")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(len(pexip.created), 1)

    def test_a_series_on_a_managed_alias_is_not_created_twice(self):
        self.vmr(name="Spanish II", alias="60001")
        self.add_series(name="Spanish II P3", vmr="60001")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        # Once, under the VMR's own name — not again under the series'.
        self.assertEqual(pexip.created, [("Spanish II", ["60001"])])

    def test_an_unmanaged_series_alias_still_gets_the_safety_net(self):
        self.vmr(alias="60001")
        self.add_series(name="Imported", vmr="70001")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(sorted(a for _, (a,) in
                                ((n, tuple(al)) for n, al in pexip.created)),
                         ["60001", "70001"])

    def test_create_failure_records_the_reason_on_the_row(self):
        vid = self.vmr()
        pexip = FakePexip(create_error="409 alias in use")
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append((t, m)))
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["provision_state"], "error")
        self.assertIn("409 alias in use", row["provision_error"])
        self.assertEqual([t for t, _ in alerts], ["VMR Provisioning Failed"])
        kinds = [e[1] for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)]
        self.assertIn("vmr_provisioning_failed", kinds)

    def test_a_failed_vmr_is_not_also_created_by_the_fallback_pass(self):
        # Otherwise the safety net would immediately re-attempt the same
        # create under the series' name and produce a second failure.
        self.vmr(alias="60001")
        self.add_series(name="Spanish II P3", vmr="60001")
        pexip = FakePexip(create_error="boom")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])

    def test_an_existing_conference_marks_the_row_created(self):
        vid = self.vmr()
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}]},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["provision_state"], "created")
        self.assertEqual(row["pexip_conference_id"], "7")

    def test_a_vanished_managed_vmr_alerts_and_is_recreated(self):
        # Spec §4.2 verify check. Recreated because a class with no room is
        # the worse outcome, but never silently.
        vid = self.vmr()
        self.db.schedule.set_vmr_provision_state(vid, "created", conference_id=7)
        pexip = FakePexip()
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append((t, m)))
        self.assertEqual([t for t, _ in alerts], ["Managed VMR Missing"])
        self.assertEqual(pexip.created, [("Spanish II", ["60001"])])
        kinds = [e[1] for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)]
        self.assertIn("vmr_missing", kinds)

    def test_a_pending_vmr_that_is_absent_does_not_alert(self):
        # It has never been created, so nothing has gone missing — this is
        # the ordinary first pass after someone saved the form.
        self.vmr()
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            FakePexip(), alert_fn=lambda t, m: alerts.append((t, m)))
        self.assertEqual(alerts, [])

    def test_an_edit_reaches_pexip_on_the_next_pass(self):
        # web.py writes the row and triggers a materialize rather than
        # calling Pexip on the request thread (#56); this is the other half.
        self.vmr(name="Spanish II", pin="4821")
        pexip = FakePexip(conferences=[
            {"name": "Old Name", "id": 7, "pin": "1111",
             "aliases": [{"alias": "60001"}]},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates,
                         [(7, {"name": "Spanish II", "pin": "4821"})])

    def test_a_vmr_matching_pexip_is_not_patched(self):
        self.vmr(name="Spanish II")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}]},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [])

    def test_a_blank_layout_leaves_pexips_default_alone(self):
        # Pexip reports its own default for a room given no layout, so a
        # blank row must not read as drift (every sync used to PATCH null).
        self.vmr(name="Spanish II")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}],
             "host_view": "one_main_seven_pips", "guest_view": None},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [])

    def test_a_blank_layout_keeps_a_layout_set_by_hand_on_pexip(self):
        self.vmr(name="Spanish II")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}],
             "host_view": "four_mains_zero_pips",
             "guest_view": "one_main_seven_pips"},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [])

    def test_the_config_default_does_not_reshape_an_existing_vmr(self):
        self.vmr(name="Spanish II")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}],
             "host_view": "one_main_seven_pips"},
        ], default_host_view="four_mains_zero_pips",
           default_guest_view="four_mains_zero_pips")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [])

    def test_a_layout_set_on_the_vmr_reaches_pexip(self):
        self.vmr(name="Spanish II", host_view="nine_mains_zero_pips",
                 guest_view="four_mains_zero_pips")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}],
             "host_view": "one_main_seven_pips", "guest_view": None},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [
            (7, {"host_view": "nine_mains_zero_pips",
                 "guest_view": "four_mains_zero_pips"})])

    def test_a_layout_matching_pexip_is_not_patched(self):
        self.vmr(name="Spanish II", host_view="nine_mains_zero_pips")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}],
             "host_view": "nine_mains_zero_pips"},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [])

    def test_a_blank_pin_still_clears_one_set_on_pexip(self):
        # Unlike a layout, no PIN is a setting: the room must be open.
        self.vmr(name="Spanish II")
        pexip = FakePexip(conferences=[
            {"name": "Spanish II", "id": 7, "aliases": [{"alias": "60001"}],
             "pin": "4821"},
        ])
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.updates, [(7, {"pin": None})])

    def test_a_failed_patch_does_not_alert(self):
        # The room exists and is dialable, which is what the bell needs.
        self.vmr(name="Renamed")
        pexip = FakePexip(conferences=[
            {"name": "Old", "id": 7, "aliases": [{"alias": "60001"}]},
        ])
        pexip.update_conference = lambda *a, **kw: (_ for _ in ()).throw(
            RuntimeError("403"))
        alerts = []
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append((t, m)))
        self.assertEqual(alerts, [])

    def test_a_retired_vmr_is_no_longer_reconciled(self):
        vid = self.vmr()
        self.db.schedule.retire_vmr(vid)
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created, [])

    def test_managed_vmr_gets_both_alias_forms(self):
        self.vmr(alias="60001")
        pexip = FakePexip(sip_domain="example.org")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created,
                         [("Spanish II", ["60001", "60001@example.org"])])

    def test_a_series_driven_vmr_is_tagged_without_a_record_id(self):
        # Series-driven VMRs are keyed by alias and shared when two series
        # use the same one, so there is no single record to point at — the
        # bare provenance marker is the whole of what is true (#145).
        self.add_series(name="Algebra", vmr="11111@x")
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created_tags, [("Algebra", "dl-sentinel")])

    def test_managed_vmr_layout_falls_back_to_the_config_default(self):
        self.vmr()
        pexip = FakePexip(default_host_view="four_mains_zero_pips")
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created_views,
                         [("Spanish II", "four_mains_zero_pips", None)])

    def test_a_managed_vmr_is_tagged_with_its_own_record_id(self):
        # The node holds hand-built rooms next to ours and nothing else tells
        # them apart, so anything that later reconciles or tidies up would
        # have no way to avoid a technician's work (#145).
        self.vmr()
        pexip = FakePexip()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(pexip.created_tags, [("Spanish II", "dl-sentinel:1")])

    def test_the_returned_alias_set_includes_managed_vmrs(self):
        # The board's readiness check consumes this (#96).
        self.vmr(alias="60001")
        known = Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            FakePexip())
        self.assertIn("60001", known)


class SyncVmrAliasSetTests(SchedulingTestCase):
    """What sync_vmrs hands back for the board's readiness check (#96)."""

    def test_returns_existing_and_newly_provisioned_aliases(self):
        self.add_series(name="Algebra", vmr="11111@x")
        self.add_series(name="Ecology", vmr="22222@x", start="11:00", end="12:00")
        pexip = FakePexip(conferences=[
            {"name": "Algebra", "aliases": [{"alias": "11111@x"}]},
        ])
        known = Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertEqual(known, {"11111@x", "22222@x"})

    def test_unreadable_pexip_returns_none_not_an_empty_set(self):
        # An empty set would read as "every VMR is missing" on the board.
        self.add_series(name="Algebra", vmr="11111@x")
        pexip = FakePexip()
        pexip.get_conferences = lambda: (_ for _ in ()).throw(OSError("down"))
        known = Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        self.assertIsNone(known)

    def test_no_pexip_client_returns_none(self):
        self.assertIsNone(
            Materializer(self.db, log_fn=self.log.append).sync_vmrs(None))


class FiringTests(SchedulingTestCase):
    def test_dials_at_the_bell_not_before(self):
        # Default behavior: DIAL_LEAD_TIME_SEC is 0, so the dial fires on
        # the first tick at or after the scheduled start — never ahead of
        # it, where it would collide with a class ending at the same
        # instant in the same room.
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()

        self.clock = TEST_DAY.replace(hour=8, minute=57)   # old lead time
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "pending")

        self.clock = TEST_DAY.replace(hour=8, minute=59, second=50)
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "pending")

        self.clock = TEST_DAY.replace(hour=9, minute=0)    # the bell
        sched.tick()
        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.status_of(occ), "active")

    def test_paused_series_is_not_dialled(self):
        sid = self.add_series(start="09:00", end="10:00", paused=True)
        occ = self.occurrence(sid)
        self.assertEqual(self.status_of(occ), "paused")
        sched = self.scheduler()

        # At the bell
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "paused")

        # After the class window: must not be marked missed
        self.clock = TEST_DAY.replace(hour=10, minute=5)
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "paused")

    def test_resumed_series_dials_normally(self):
        sid = self.add_series(start="09:00", end="10:00", paused=True)
        occ = self.occurrence(sid)
        self.assertEqual(self.status_of(occ), "paused")
        sched = self.scheduler()

        # Resume before the bell
        self.db.schedule.set_series_paused(sid, False, today=TEST_DATE)
        self.assertEqual(self.status_of(occ), "pending")

        # Tick at the bell: normal dial
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.status_of(occ), "active")

    def test_the_series_auto_reconnect_flag_reaches_the_dial(self):
        # #114: read from the series at dial time and handed to the
        # orchestrator, which freezes it onto the session — so a later edit
        # cannot change how the class already on air behaves.
        for flag in (True, False):
            with self.subTest(auto_reconnect=flag):
                self.orch.auto_reconnects.clear()
                sid = self.add_series(start="09:00", end="10:00",
                                      vmr=f"1234{int(flag)}@example.org",
                                      auto_reconnect=flag)
                self.occurrence(sid)
                self.clock = TEST_DAY.replace(hour=9, minute=0)
                self.scheduler().tick()
                self.assertEqual(self.orch.auto_reconnects, [flag])

    def test_the_series_external_sites_reach_the_dial(self):
        # #127: the colleges a DL Junction import recorded travel with the
        # class, so Pexip dials them into the same VMR the rooms join.
        sites = [{"site": "University of Brightview",
                  "destination": "12345678901@zoomcrc.com", "kind": "external"}]
        sid = self.add_series(start="09:00", end="10:00", external_sites=sites)
        self.occurrence(sid)
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        self.scheduler().tick()
        self.assertEqual(self.orch.external_sites, [sites])

    def test_unreadable_external_sites_do_not_stop_the_rooms_dialling(self):
        sid = self.add_series(start="09:00", end="10:00")
        self.db.conn.execute(
            "UPDATE series SET external_sites = 'not json' WHERE id = ?", (sid,))
        self.occurrence(sid)
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        self.scheduler().tick()
        self.assertEqual(self.orch.connects,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.orch.external_sites, [[]])

    def test_does_not_double_fire(self):
        sid = self.add_series(start="09:00", end="10:00")
        self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=10)
        sched.tick()
        sched.tick()
        sched.tick()
        self.assertEqual(len(self.orch.connects), 1)

    def test_claim_occurrence_prevents_double_dial_if_status_write_fails(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=8, minute=57)

        # Claim pending -> starting
        self.assertTrue(self.db.schedule.claim_occurrence(occ, expect="pending", to="starting"))
        self.assertEqual(self.status_of(occ), "starting")

        # Subsequent tick while in starting status does not trigger connect_now again
        sched.tick()
        self.assertEqual(self.orch.connects, [])

    def test_stranded_starting_occurrence_is_torn_down_at_end(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.db.schedule.claim_occurrence(occ, expect="pending", to="starting")

        self.clock = TEST_DAY.replace(hour=10, minute=1)
        sched.tick()
        # Stranded starting occurrence is swept and torn down at end_dt
        self.assertEqual(self.status_of(occ), "failed")

    def test_joins_late_when_started_mid_window(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=45)
        sched.tick()
        self.assertEqual(len(self.orch.connects), 1)
        self.assertEqual(self.status_of(occ), "active")

    def test_past_window_is_missed_and_alerts(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=1)
        sched.tick()
        self.assertEqual(self.orch.connects, [])
        self.assertEqual(self.status_of(occ), "missed")
        self.assertIn("Class Missed", self.alerter.titles())
        # Classified for the dashboard panel: a missed class is critical,
        # and carries the occurrence so the panel can group by class.
        raised = next(r for r in self.alerter.raised
                      if r["title"] == "Class Missed")
        self.assertEqual(raised["severity"], "critical")
        self.assertEqual(raised["occurrence_id"], occ)

    def test_connect_failure_marks_failed_and_alerts(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.orch.connect_error = "no such device"
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        self.assertEqual(self.status_of(occ), "failed")
        self.assertIn("Class Failed to Start", self.alerter.titles())

    def test_unparseable_window_is_skipped_without_killing_the_tick(self):
        sid = self.db.schedule.insert_series("Bad", "1@x", "09:00", "not-a-time", "3",
                                             TEST_DATE, TEST_DATE, json.dumps(["Room A"]))
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=30)
        sched.tick()                                   # must not raise
        self.assertEqual(self.status_of(occ), "pending")
        self.assertEqual(self.orch.connects, [])


class ReconciliationTests(SchedulingTestCase):
    def _fire(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        session_id = self.orch.connects and max(self.orch.sessions)
        return sched, occ, session_id

    def test_all_legs_failed_marks_occurrence_failed(self):
        # 'active' used to mean nothing more than "we asked the orchestrator",
        # because connect_now dials on a background thread.
        sched, occ, session_id = self._fire()
        self.orch.sessions[session_id] = "failed"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()
        self.assertEqual(self.status_of(occ), "failed")
        self.assertIn("Class Failed to Connect", self.alerter.titles())

    def test_partial_marks_degraded_once(self):
        sched, occ, session_id = self._fire()
        self.orch.sessions[session_id] = "partial"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()
        sched.tick()
        self.assertEqual(self.status_of(occ), "degraded")
        self.assertEqual(self.alerter.titles().count("Class Degraded"), 1)

    def _failed_class(self):
        sched, occ, session_id = self._fire()
        self.orch.sessions[session_id] = "failed"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()
        self.assertEqual(self.status_of(occ), "failed")
        return sched, occ, session_id

    def _assert_recovered_report(self):
        totals = reports.class_delivery(
            self.db, make_config([]), TEST_DATE, TEST_DATE)["totals"]
        self.assertEqual(totals["degraded"], 1)
        self.assertEqual(totals["failed"], 0)
        self.assertEqual(totals["success_rate"], 100.0)
        self.assertEqual(totals["clean_rate"], 0.0)

    def test_full_recovery_keeps_the_trouble_but_counts_as_delivered(self):
        sched, occ, session_id = self._failed_class()
        self.orch.sessions[session_id] = "active"
        self.clock = TEST_DAY.replace(hour=9, minute=4)
        sched.tick()
        sched.tick()
        self.assertEqual(self.status_of(occ), "degraded")
        # The failure alert remains evidence of the earlier trouble. Do not
        # claim that rooms are still missing by raising Class Degraded now.
        self.assertEqual(self.alerter.titles(), ["Class Failed to Connect"])

        self.clock = TEST_DAY.replace(hour=10)
        sched.tick()
        self.assertEqual(self.orch.disconnects, [session_id])
        self.assertEqual(self.status_of(occ), "degraded")
        self.assertTrue(self.db.calls.occurrence_detail(occ)["ended_at"])
        self._assert_recovered_report()

    def test_partial_then_full_recovery_stays_degraded(self):
        sched, occ, session_id = self._failed_class()
        self.orch.sessions[session_id] = "partial"
        self.clock = TEST_DAY.replace(hour=9, minute=4)
        sched.tick()
        self.assertEqual(self.status_of(occ), "degraded")
        self.orch.sessions[session_id] = "active"
        self.clock = TEST_DAY.replace(hour=9, minute=6)
        sched.tick()
        self.assertEqual(self.status_of(occ), "degraded")
        self.clock = TEST_DAY.replace(hour=10)
        sched.tick()
        self._assert_recovered_report()

    def test_recovery_seen_at_the_bell_reaches_the_final_report(self):
        sched, occ, session_id = self._failed_class()
        self.orch.sessions[session_id] = "active"
        # The last monitor finished after the previous scheduler tick.
        # There is no intermediate tick before teardown at the bell.
        self.clock = TEST_DAY.replace(hour=10)
        sched.tick()
        self.assertEqual(self.orch.disconnects, [session_id])
        self.assertEqual(self.status_of(occ), "degraded")
        self._assert_recovered_report()

    def test_ended_failure_is_not_rewritten_by_a_later_session_state(self):
        sched, occ, session_id = self._failed_class()
        ended_at = f"{TEST_DATE}T09:03:00"
        self.db.schedule.update_occurrence_status(occ, "failed", ended_at=ended_at)
        self.orch.sessions[session_id] = "active"
        self.clock = TEST_DAY.replace(hour=9, minute=4)
        sched.tick()
        # A direct call must respect the same ended marker as the tick query.
        sched._reconcile_occurrence(self.db.calls.occurrence_detail(occ))
        saved = self.db.calls.occurrence_detail(occ)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["ended_at"], ended_at)
        self.assertEqual(self.orch.disconnects, [])

    def test_clean_active_class_still_finishes_completed(self):
        sched, occ, session_id = self._fire()
        self.orch.sessions[session_id] = "active"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()
        self.assertEqual(self.status_of(occ), "active")
        self.clock = TEST_DAY.replace(hour=10)
        sched.tick()
        self.assertEqual(self.status_of(occ), "completed")

    def test_degraded_class_is_still_torn_down_at_the_bell(self):
        # A degraded class is still torn down at the bell like any other —
        # but its outcome must survive the teardown (spec §5.1's clean-rate
        # vs success-rate distinction is structurally incapable of working
        # otherwise: a class that ran degraded and one that ran clean would
        # both land as 'completed').
        sched, occ, session_id = self._fire()
        self.orch.sessions[session_id] = "partial"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.assertEqual(self.orch.disconnects, [session_id])
        self.assertEqual(self.status_of(occ), "degraded")

    def test_failed_class_keeps_being_seen_and_is_torn_down_at_the_bell(self):
        # A class that never connects used to wedge permanently: 'failed'
        # was not in the live set, so the tick loop stopped looking at it
        # entirely — no retry (spec §8 / walkthrough decision 9 promise
        # retries every 2 minutes until the period ends) and no teardown.
        sched, occ, session_id = self._fire()
        self.orch.sessions[session_id] = "failed"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()
        self.assertEqual(self.status_of(occ), "failed")

        # Still seen well before the bell, not dropped from the tick loop.
        self.clock = TEST_DAY.replace(hour=9, minute=30)
        sched.tick()
        self.assertEqual(self.status_of(occ), "failed")

        # Torn down at end_dt like any other occurrence, and the outcome
        # survives the teardown rather than being overwritten to 'completed'.
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.assertEqual(self.orch.disconnects, [session_id])
        self.assertEqual(self.status_of(occ), "failed")


class P2PClassFailedTests(SchedulingTestCase):
    """A class whose rooms are all in a point-to-point call with each other
    at the bell (#437, #392): the bell guard holds every room out of the
    VMR, the session reads failed, and "Class Failed to Connect" is a
    warning that says why. Anything that really failed keeps it critical.

    A real Orchestrator over #392's BellGuardTests fixtures, dialled at the
    bell synchronously; the scheduler's reconcile is then run by hand, so no
    monitor or quality thread is started."""

    NTC = test_stacked.BellGuardTests.NTC
    STC = test_stacked.BellGuardTests.STC
    VMR_60020 = test_stacked.BellGuardTests.VMR_60020
    ZOOM = test_stacked.BellGuardTests.ZOOM
    ROOMS = ["NTC Studio Room", "STC Studio Room"]
    ZOOM_SITE = [{"site": "Zoom - Joint Studio", "destination": ZOOM}]

    def setUp(self):
        super().setUp()
        self.fleet = {}
        self.refused = set()
        self.codec = CallListCodec()
        self.pexip = NodePexip({"60020": "Joint Studio Class"})
        dial_out = self.pexip.dial_out

        def dial_out_unless_refused(conference, destination, **kw):
            if destination in self.refused:
                raise PexipError(f"dial-out to {destination} refused")
            return dial_out(conference, destination, **kw)
        self.pexip.dial_out = dial_out_unless_refused
        sleep_fn, monotonic_fn = fast_clock()
        self.orch = Orchestrator(
            make_config(dial_direction="pexip",
                        devices=[self.NTC, self.STC]),
            self.codec, self.db, lambda m: None, alerter=self.alerter,
            pexip_client=self.pexip, sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn, fleet_fn=lambda: dict(self.fleet))

    def _in_p2p(self, room, other, other_uri):
        self.fleet[room] = {"status": "IN_CALL",
                            "call_info": {"far_end": other}}
        self.codec.calls[room] = [("3", f"sip:{other_uri}", "Connected")]

    def _p2p_rooms(self):
        self._in_p2p("NTC Studio Room", "STC Studio Room", "90021@example.org")
        self._in_p2p("STC Studio Room", "NTC Studio Room", "90020@example.org")

    def _bell(self, external_sites=None):
        """Series 29 at the bell, dialled as the scheduler dials it, then
        folded back into its occurrence by the scheduler's reconcile."""
        series = self.add_series(name="Joint Studio Class",
                                 vmr=self.VMR_60020, participants=self.ROOMS,
                                 external_sites=external_sites)
        occ_id = self.occurrence(series)
        session_id = self.orch.connect_now(
            self.ROOMS, self.VMR_60020, occurrence_id=occ_id,
            background=False, external_sites=external_sites)
        self.db.schedule.update_occurrence_status(occ_id, "active",
                                                  session_id=session_id)
        occ = next(o for o in self.db.schedule.get_pending_occurrences_for_day(TEST_DATE)
                   if o["occurrence_id"] == occ_id)
        self.scheduler()._reconcile_occurrence(occ)
        self.assertEqual(self.status_of(occ_id), "failed")
        return session_id

    def _class_failed(self):
        [alert] = [a for a in self.alerter.raised
                   if a["title"] == "Class Failed to Connect"]
        return alert

    def test_rooms_in_a_p2p_call_with_each_other_page_a_warning(self):
        self._p2p_rooms()
        self._bell()
        self.assertEqual(self.pexip.dialouts, [])
        alert = self._class_failed()
        self.assertEqual(alert["severity"], SEV_WARNING)
        self.assertEqual(
            alert["message"],
            f"Joint Studio Class ({TEST_DATE}): its rooms are in a "
            f"point-to-point call with each other and were not dialled into "
            f"{self.VMR_60020}. They will be dialled in once that call ends, "
            f"or use Re-dial on the board.")

    def test_a_held_room_and_one_that_failed_to_dial_is_critical(self):
        # NTC is in a call with STC; STC, idle as far as the poller
        # knows, is dialled and Pexip refuses it.
        self._in_p2p("NTC Studio Room", "STC Studio Room", "90021@example.org")
        self.refused.add("90021@example.org")
        sid = self._bell()
        session = self.orch.session(sid)
        self.assertIn("held", leg_named(session, "NTC Studio Room").error)
        self.assertEqual(leg_named(session, "STC Studio Room").state, "failed")
        alert = self._class_failed()
        self.assertEqual(alert["severity"], SEV_CRITICAL)
        self.assertIn("no room connected to", alert["message"])

    def test_held_rooms_and_an_external_site_that_failed_is_critical(self):
        # The Zoom site did not join, and that is a real failure.
        self._p2p_rooms()
        self.refused.add(self.ZOOM)
        self._bell(external_sites=self.ZOOM_SITE)
        self.assertEqual(self.pexip.dialouts, [])
        alert = self._class_failed()
        self.assertEqual(alert["severity"], SEV_CRITICAL)
        self.assertIn("no room connected to", alert["message"])

    def test_a_class_where_every_room_failed_is_still_critical(self):
        self.refused.update({"90020@example.org", "90021@example.org"})
        self._bell()
        alert = self._class_failed()
        self.assertEqual(alert["severity"], SEV_CRITICAL)
        self.assertEqual(alert["message"],
                         f"Joint Studio Class ({TEST_DATE}): no room "
                         f"connected to {self.VMR_60020}.")


class TeardownTests(SchedulingTestCase):
    def test_disconnects_at_end_time(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        session_id = max(self.orch.sessions)

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.assertEqual(self.orch.disconnects, [session_id])
        self.assertEqual(self.status_of(occ), "completed")

    def test_per_occurrence_bookkeeping_is_pruned_after_teardown(self):
        # F27: _alerted/_last_quality_at/_last_monitor_at were never
        # pruned — an occurrence that finished kept an entry in them
        # forever, in the one thread that must not die.
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        session_id = max(self.orch.sessions)
        self.orch.sessions[session_id] = "partial"
        self.clock = TEST_DAY.replace(hour=9, minute=2)
        sched.tick()   # degraded: alerted once, quality-sampled once

        self.assertIn(occ, sched._last_quality_at)
        self.assertTrue(any(key[0] == occ for key in sched._alerted))

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()   # torn down

        self.assertNotIn(occ, sched._last_quality_at)
        self.assertNotIn(occ, sched._last_monitor_at)
        self.assertFalse(any(key[0] == occ for key in sched._alerted))

    def test_series_edit_teardown_uses_the_persisted_rooms_not_the_edited_series(self):
        # F9: editing a series while its class is on air must not redirect
        # the restart-teardown to the edited series' current rooms/VMR — the
        # class actually running dialled the *old* rooms. web.py's manual
        # End Class already sources from the call log; the scheduler's
        # automatic teardown must too.
        sid = self.add_series(start="09:00", end="10:00",
                              participants=("Room A", "Room B"))
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=1)
        # What the call log says actually ran, before the edit.
        seed_session(self.db, 1, "12345@example.org", "2026-01-15T09:00:00",
                     "active", occurrence_id=occ)
        self.db.calls.record_leg(1, "Room A", "connected")
        self.db.calls.record_leg(1, "Room B", "connected")

        # The series is edited mid-class: new VMR, Room B swapped for Room C.
        self.db.schedule.update_series(sid, "Algebra 2", "77777@example.org", "09:00",
                                       "10:00", "3", TEST_DATE, TEST_DATE,
                                       json.dumps(["Room A", "Room C"]), today=TEST_DATE)

        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertEqual(self.orch.forced,
                         [(["Room A", "Room B"], "12345@example.org")])

    def test_unknown_session_falls_back_to_forced_teardown(self):
        # The restart case: the occurrence row survives, the in-memory session
        # does not, and the codecs are still in a call.
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=1)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.assertEqual(self.orch.disconnects, [])
        self.assertEqual(self.orch.forced,
                         [(["Room A", "Room B"], "12345@example.org")])
        self.assertEqual(self.status_of(occ), "completed")

    def test_failed_teardown_alerts_but_leaves_the_live_set(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=1)
        self.orch.force_failures = [("Room A", "unreachable")]
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.assertIn("Auto-Disconnect Failed", self.alerter.titles())
        # Must not be retried forever, but must have been escalated.
        self.assertEqual(self.status_of(occ), "completed")
        # Reporting spec §5.7 wants teardown failures listed individually,
        # never just counted — this is the durable, per-room record of it.
        events = self.db.fleet.device_events("Room A")
        self.assertEqual(events[0][1], "teardown_failed")
        self.assertEqual(events[0][4], "unreachable")

    def test_failed_class_is_torn_down_once_not_every_tick(self):
        # The zombie-teardown case: 'failed' survives
        # teardown as the durable outcome and is also a live status, so the
        # status alone cannot retire the row — without ended_at the tick tore
        # the class down again every 10 seconds for the rest of the day,
        # DisconnectAll-ing rooms that had since joined the next, healthy
        # class and disconnecting the VMR that class was reusing.
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "failed", session_id=1)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.assertEqual(len(self.orch.forced), 1)
        self.assertEqual(self.status_of(occ), "failed")   # durable outcome kept
        for minute in (1, 5, 30):
            self.clock = TEST_DAY.replace(hour=10, minute=minute)
            sched.tick()
        self.assertEqual(len(self.orch.forced), 1)        # torn down exactly once

    def test_degraded_class_is_torn_down_once_not_every_tick(self):
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "degraded", session_id=1)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()
        self.clock = TEST_DAY.replace(hour=10, minute=1)
        sched.tick()
        self.assertEqual(len(self.orch.forced), 1)
        self.assertEqual(self.status_of(occ), "degraded")

    def test_already_ended_occurrence_is_not_swept_as_stale(self):
        # A failed class torn down yesterday must not be torn down again by
        # today's stale sweep — ended_at says teardown already ran.
        yesterday = (TEST_DAY - timedelta(days=1)).strftime("%Y-%m-%d")
        sid = self.add_series(start="09:00", end="10:00",
                              start_date=yesterday, end_date=yesterday)
        occ = self.occurrence(sid, date=yesterday)
        self.db.schedule.update_occurrence_status(occ, "failed", session_id=1,
                                                  ended_at="2026-01-14T10:00:00")
        sched = self.scheduler()
        sched.tick()
        self.assertEqual(self.orch.forced, [])
        self.assertEqual(self.status_of(occ), "failed")

    def test_a_class_that_never_dialled_is_not_disconnect_alled(self):
        # #51: with no session id *and* no call_sessions row, no call was
        # ever placed — there is nothing to hang up. Teardown falls back to
        # the series' room list anyway and sends a CallId-less Disconnect
        # (i.e. disconnect-all) to every room, which will drop an unrelated
        # outside call those codecs happen to be carrying.
        sid = self.add_series(start="09:00", end="10:00")
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=None)

        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertEqual(self.orch.forced, [])
        self.assertEqual(self.status_of(occ), "completed")

    def test_stale_active_from_a_previous_day_is_torn_down(self):
        sid = self.add_series(start="09:00", end="10:00",
                              start_date="2026-01-14", end_date="2026-01-14")
        occ = self.occurrence(sid, date="2026-01-14")
        self.db.schedule.update_occurrence_status(occ, "active", session_id=1)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=7, minute=0)
        sched.tick()
        self.assertEqual(len(self.orch.forced), 1)
        self.assertEqual(self.status_of(occ), "completed")

    def test_a_backlog_of_failed_teardowns_is_also_only_summarized_once(self):
        # Same cap applies to the teardown-failure alert, not just "missed"
        # — a long outage backing up several occurrences whose rooms all
        # fail to confirm disconnected must not flood the queue either.
        self.orch.force_failures = [("Room A", "unreachable")]
        occs = []
        for i in range(8):
            sid = self.add_series(name=f"Series {i}", start="09:00", end="10:00",
                                  start_date="2026-01-14", end_date="2026-01-14")
            occ = self.occurrence(sid, date="2026-01-14")
            self.db.schedule.update_occurrence_status(occ, "active", session_id=1)
            occs.append(occ)
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=7, minute=0)
        sched.tick()

        for occ in occs:
            self.assertEqual(self.status_of(occ), "completed")
        self.assertEqual(len(self.orch.forced), 8)             # all torn down
        self.assertEqual(self.alerter.titles().count("Auto-Disconnect Failed"), 5)
        self.assertEqual(
            self.alerter.titles().count("Stale Class Backlog Resolved"), 1)

    def test_stale_pending_from_a_previous_day_is_missed(self):
        sid = self.add_series(start="09:00", end="10:00",
                              start_date="2026-01-14", end_date="2026-01-14")
        occ = self.occurrence(sid, date="2026-01-14")
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=7, minute=0)
        sched.tick()
        self.assertEqual(self.status_of(occ), "missed")
        self.assertIn("Class Missed", self.alerter.titles())

    def test_a_large_backlog_is_resolved_but_only_summarized_once(self):
        # F21: get_stale_occurrences has no lower date bound, so a service
        # down for a while came back to a backlog that fired one alert per
        # occurrence, overflowing the alert queue. Every occurrence still
        # gets its real transition — only the alert volume is bounded.
        occs = []
        for i in range(8):
            sid = self.add_series(name=f"Series {i}", start="09:00", end="10:00",
                                  start_date="2026-01-14", end_date="2026-01-14")
            occs.append(self.occurrence(sid, date="2026-01-14"))
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=7, minute=0)
        sched.tick()

        for occ in occs:
            self.assertEqual(self.status_of(occ), "missed")
        self.assertEqual(self.alerter.titles().count("Class Missed"), 5)
        self.assertEqual(
            self.alerter.titles().count("Stale Class Backlog Resolved"), 1)


class BackToBackTests(SchedulingTestCase):
    """A room booked back-to-back: Period 1 ends at 10:00 and Period 2
    starts at 10:00 in the same rooms. With dial-at-bell both transitions
    land on the same tick, and the tick must tear the old class down before
    the new one dials — teardown ends the old session's calls (and, on a
    stale CallId, falls back to DisconnectAll) and disconnects the VMR
    conference, either of which would kill the new call if it were already
    up.
    """

    def two_periods(self, vmr1="11111@x", vmr2="22222@x"):
        p1 = self.add_series(name="Period 1", vmr=vmr1,
                             start="09:00", end="10:00")
        p2 = self.add_series(name="Period 2", vmr=vmr2,
                             start="10:00", end="11:00")
        return self.occurrence(p1), self.occurrence(p2)

    def fire_period1(self, sched):
        self.clock = TEST_DAY.replace(hour=9, minute=0)
        sched.tick()
        return max(self.orch.sessions)

    def assert_teardown_preceded_dial(self, session_a):
        ops = self.orch.ops
        hangups = [i for i, op in enumerate(ops)
                   if op in (("teardown", session_a),
                             ("force_disconnect", "11111@x"))]
        dials = [i for i, op in enumerate(ops)
                 if op == ("connect", "22222@x")]
        self.assertTrue(hangups, f"Period 1 was never torn down: {ops}")
        self.assertTrue(dials, f"Period 2 never dialled: {ops}")
        self.assertLess(max(hangups), min(dials),
                        f"Period 2 dialled before Period 1 was torn down: {ops}")

    def test_same_tick_handover_tears_down_before_dialing(self):
        occ1, occ2 = self.two_periods()
        sched = self.scheduler()
        session_a = self.fire_period1(sched)

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertEqual(self.orch.disconnects, [session_a])
        self.assertEqual(self.status_of(occ1), "completed")
        self.assertEqual(self.status_of(occ2), "active")
        self.assert_teardown_preceded_dial(session_a)

    def test_handover_works_when_both_classes_share_a_vmr(self):
        # Same VMR back to back: teardown disconnects the Pexip conference,
        # so the new class must only dial after that has happened — dialled
        # first, its rooms would be kicked by the old class's teardown.
        occ1, occ2 = self.two_periods(vmr1="33333@x", vmr2="33333@x")
        sched = self.scheduler()
        session_a = self.fire_period1(sched)
        before = len(self.orch.ops)

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertEqual(self.status_of(occ1), "completed")
        self.assertEqual(self.status_of(occ2), "active")
        # This tick, in order: hang Period 1 up, then dial Period 2.
        self.assertEqual(self.orch.ops[before:],
                         [("teardown", session_a), ("connect", "33333@x")])

    def test_handover_on_a_late_tick_still_orders_end_before_start(self):
        # The tick that crosses both boundaries may land seconds after the
        # bell (tick granularity, a slow previous tick) — same guarantees.
        occ1, occ2 = self.two_periods()
        sched = self.scheduler()
        session_a = self.fire_period1(sched)

        self.clock = TEST_DAY.replace(hour=10, minute=0, second=7)
        sched.tick()

        self.assertEqual(self.status_of(occ1), "completed")
        self.assertEqual(self.status_of(occ2), "active")
        self.assert_teardown_preceded_dial(session_a)

    def test_ordering_does_not_depend_on_how_stored_times_sort(self):
        # The occurrence query orders by s.start_time as a string, and an
        # unpadded "9:00" sorts *after* "10:00" — so end-before-start must
        # be the tick's own doing (the two-phase pass), never a side effect
        # of query order.
        p1 = self.add_series(name="Period 1", vmr="11111@x",
                             start="9:00", end="10:00")
        p2 = self.add_series(name="Period 2", vmr="22222@x",
                             start="10:00", end="11:00")
        occ1, occ2 = self.occurrence(p1), self.occurrence(p2)
        sched = self.scheduler()
        session_a = self.fire_period1(sched)

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertEqual(self.status_of(occ1), "completed")
        self.assertEqual(self.status_of(occ2), "active")
        self.assert_teardown_preceded_dial(session_a)

    def test_next_class_still_starts_when_the_teardown_fails(self):
        # A room that refuses to hang up must not hold the next class
        # hostage: the failure alerts, and Period 2 dials anyway — its own
        # dial verification is what reports whether the room made it.
        occ1, occ2 = self.two_periods()
        self.orch.teardown_failures = [("Room A", "unreachable")]
        sched = self.scheduler()
        session_a = self.fire_period1(sched)

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertIn("Auto-Disconnect Failed", self.alerter.titles())
        self.assertEqual(self.status_of(occ1), "completed")
        self.assertEqual(self.status_of(occ2), "active")
        self.assert_teardown_preceded_dial(session_a)

    def test_handover_after_a_restart_forces_teardown_before_dialing(self):
        # The previous process placed Period 1's call and died; this one
        # holds no session for it. The 10:00 tick must still hang Period 1
        # up (forced, from persisted state) before dialling Period 2.
        occ1, occ2 = self.two_periods()
        self.db.schedule.update_occurrence_status(occ1, "active", session_id=1)
        seed_session(self.db, 1, "11111@x", "2026-01-15T09:00:00",
                     "active", occurrence_id=occ1)
        self.db.calls.record_leg(1, "Room A", "connected")
        self.db.calls.record_leg(1, "Room B", "connected")
        sched = self.scheduler()

        self.clock = TEST_DAY.replace(hour=10, minute=0)
        sched.tick()

        self.assertEqual(self.orch.forced, [(["Room A", "Room B"], "11111@x")])
        self.assertEqual(self.status_of(occ1), "completed")
        self.assertEqual(self.status_of(occ2), "active")
        ops = self.orch.ops
        self.assertLess(ops.index(("force_disconnect", "11111@x")),
                        ops.index(("connect", "22222@x")))


class MaterializeCadenceTests(SchedulingTestCase):
    def test_reexpands_once_per_day_after_the_materialize_hour(self):
        sched = self.scheduler()
        self.clock = TEST_DAY.replace(hour=9)
        sched.tick()
        self.assertEqual(sched._materialized_date, "2026-01-15")

        # Same day, later: no re-run.
        self.clock = TEST_DAY.replace(hour=23)
        sched.tick()
        self.assertEqual(sched._materialized_date, "2026-01-15")

        # Next day before 02:00: still not yet.
        self.clock = (TEST_DAY + timedelta(days=1)).replace(hour=1)
        sched.tick()
        self.assertEqual(sched._materialized_date, "2026-01-15")

        # Next day after 02:00: re-expanded. Without this a service left up
        # past the horizon quietly runs out of occurrences.
        self.clock = (TEST_DAY + timedelta(days=1)).replace(hour=2, minute=5)
        sched.tick()
        self.assertEqual(sched._materialized_date, "2026-01-16")


class OccurrenceLifecycleTests(SchedulingTestCase):
    def test_exception_day_cancels_already_materialized_occurrences(self):
        sid = self.add_series()
        occ = self.occurrence(sid)
        cancelled = self.db.schedule.add_exception_day(TEST_DATE, "Snow day")
        self.assertEqual(cancelled, 1)
        self.assertEqual(self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE), [])
        del occ

    def test_exception_day_does_not_cancel_a_class_already_running(self):
        sid = self.add_series()
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=7)
        self.assertEqual(self.db.schedule.add_exception_day(TEST_DATE, "Early dismissal"), 0)
        self.assertEqual(self.status_of(occ), "active")

    def test_series_edit_keeps_the_running_occurrence(self):
        sid = self.add_series()
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=7)
        self.db.schedule.update_series(sid, "Renamed", "99999@x", "09:00", "10:00", "3",
                                       TEST_DATE, TEST_DATE, json.dumps(["Room A"]),
                                       today=TEST_DATE)
        rows = self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE)
        self.assertEqual([r["occurrence_id"] for r in rows], [occ])
        self.assertEqual(rows[0]["session_id"], 7)

    def test_series_edit_regenerates_future_pending_only(self):
        past = "2026-01-10"
        sid = self.add_series(start_date=past, end_date=TEST_DATE)
        self.db.schedule.add_occurrence(sid, past)
        past_occ = next(r["occurrence_id"] for r in
                        self.db.schedule.get_occurrences(past, past))
        self.db.schedule.update_occurrence_status(past_occ, "completed")
        future = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
        self.db.schedule.add_occurrence(sid, future)

        self.db.schedule.update_series(sid, "Algebra 2", "12345@x", "09:00", "10:00", "3",
                                       past, TEST_DATE, json.dumps(["Room A"]),
                                       today=TEST_DATE)
        remaining = {r["date"] for r in
                     self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")}
        self.assertIn(past, remaining)            # fired history is immutable
        self.assertNotIn(future, remaining)       # future pending regenerated

    def test_status_update_keeps_session_id_unless_given(self):
        sid = self.add_series()
        occ = self.occurrence(sid)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=42)
        self.db.schedule.update_occurrence_status(occ, "completed")
        row = self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE)[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["session_id"], 42)


class ClassEndHandoverTests(SchedulingTestCase):
    """#444: the orchestrator is told when a class ends, at the bell and
    again with every monitor pass, so an Extend moves the last minutes in
    which nothing is re-dialled."""

    def setUp(self):
        super().setUp()
        self.orch = FakeOrchestrator()
        self.mono = [1000.0]

    def test_the_end_reaches_the_dial_and_follows_an_extend(self):
        occ = self.occurrence(self.add_series(start="09:00", end="10:00"))
        sched = SchedulerThread(self.db, self.orch, self.log.append,
                                alerter=self.alerter,
                                now_fn=local_clock(lambda: self.clock),
                                monotonic_fn=lambda: self.mono[0])

        self.clock = TEST_DAY.replace(hour=9)              # the bell
        sched.tick()
        self.assertEqual(self.orch.ends_in_secs, [3600])

        self.clock = TEST_DAY.replace(hour=9, minute=50)
        sched.tick()
        self.assertEqual(self.orch.monitor_ends, [600])

        # Extended to 10:15 from the board; at 09:56 that leaves 19 minutes,
        # not the 4 the series' own end would.
        row = next(r for r in self.db.schedule.get_occurrences(TEST_DATE, TEST_DATE)
                   if r["occurrence_id"] == occ)
        start, end = sched._window(row)
        self.assertTrue(self.db.schedule.extend_occurrence(
            occ, timeutil_module.store_utc(start),
            timeutil_module.store_utc(end + timedelta(minutes=15)), 900, end,
            sched._now_utc))
        self.mono[0] += MIDCALL_CHECK_SEC
        self.clock = TEST_DAY.replace(hour=9, minute=56)
        sched.tick()
        self.assertEqual(self.orch.monitor_ends, [600, 19 * 60])


class AdhocSessionSweepTests(unittest.TestCase):
    """Issue #33: a Connect Now session has no occurrence, so it never
    reached _check_occurrences/_maybe_monitor_legs at all — a room dropping
    mid-call was never noticed and the session stayed 'active' forever.
    _maybe_monitor_adhoc_sessions is the scheduler-side sweep that closes
    that gap; these drive it through tick() the way the real thread would.
    """

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.orch = FakeOrchestrator()
        self.alerter = FakeAlerter()
        self.log = []
        self.clock = TEST_DAY
        self.mono = [1000.0]

    def tearDown(self):
        self.db.close()

    def scheduler(self):
        return SchedulerThread(self.db, self.orch, self.log.append,
                               alerter=self.alerter,
                               now_fn=local_clock(lambda: self.clock),
                               monotonic_fn=lambda: self.mono[0])

    def test_an_adhoc_session_is_monitored_on_tick(self):
        self.orch.adhoc_ids = [501]
        self.scheduler().tick()
        self.assertEqual(self.orch.monitor_calls, [501])

    def test_nothing_is_monitored_when_there_are_no_adhoc_sessions(self):
        sched = self.scheduler()
        sched.tick()
        self.assertEqual(self.orch.monitor_calls, [])

    def test_the_sweep_is_rate_limited_per_session(self):
        self.orch.adhoc_ids = [501]
        sched = self.scheduler()
        sched.tick()
        self.mono[0] += 1                      # well under MIDCALL_CHECK_SEC
        sched.tick()
        self.assertEqual(self.orch.monitor_calls, [501])

    def test_the_sweep_repeats_once_the_cadence_elapses(self):
        self.orch.adhoc_ids = [501]
        sched = self.scheduler()
        sched.tick()
        self.mono[0] += MIDCALL_CHECK_SEC
        sched.tick()
        self.assertEqual(self.orch.monitor_calls, [501, 501])

    def test_bookkeeping_is_pruned_once_a_session_stops_being_adhoc(self):
        self.orch.adhoc_ids = [501]
        sched = self.scheduler()
        sched.tick()
        self.assertIn(501, sched._last_adhoc_monitor_at)

        self.orch.adhoc_ids = []          # session ended, or was torn down
        sched.tick()
        self.assertNotIn(501, sched._last_adhoc_monitor_at)

    def test_a_monitor_error_is_not_raised(self):
        def boom(session_id, background=True):
            raise RuntimeError("codec unreachable")
        self.orch.monitor_session = boom
        self.orch.adhoc_ids = [501]
        self.scheduler().tick()      # must not raise


class SchedulerThreadLifecycleTests(unittest.TestCase):
    def test_timeout_blocks_duplicate_then_allows_clean_restart(self):
        """A real blocked tick must retain ownership across join timeout."""
        db = DB(Path(":memory:"))
        log = []
        entered = threading.Event()
        release = threading.Event()
        restarted = threading.Event()
        sched = SchedulerThread(db, FakeOrchestrator(), log.append,
                                poll_interval=60)

        def blocked_tick():
            entered.set()
            release.wait(timeout=5)

        sched.tick = blocked_tick
        try:
            self.assertTrue(sched.start())
            self.assertTrue(entered.wait(timeout=1))
            original = sched._thread

            self.assertFalse(sched.stop(timeout=0.01))
            self.assertIs(sched._thread, original)
            self.assertTrue(original.is_alive())
            self.assertTrue(sched._stop_event.is_set())

            # Re-enabling immediately cannot clear the old loop's event or
            # create a second scheduler while that loop remains blocked.
            self.assertFalse(sched.start())
            self.assertIs(sched._thread, original)

            sched.tick = lambda: restarted.set()
            release.set()
            original.join(timeout=1)
            self.assertFalse(original.is_alive())

            self.assertFalse(sched.start())  # queued enable already restarted it
            self.assertIsNot(sched._thread, original)
            self.assertTrue(restarted.wait(timeout=1))
            self.assertTrue(sched.stop(timeout=1))
            self.assertIsNone(sched._thread)
        finally:
            release.set()
            sched.stop(timeout=1)
            db.close()


if __name__ == "__main__":
    unittest.main()
