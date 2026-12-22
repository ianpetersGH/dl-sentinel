"""A room that left a class on purpose stays out of its health across a
service restart (#448).

Leg.dropped_by_operator is what keeps such a room out of _session_state_for:
a room hung up from the class board, one that left a class with
auto-reconnect off (#114), and one that left in the last minutes of class
(#444). It used to live only in memory, so a restart mid-class brought the
room back as an ordinary drop — the class read PARTIAL or FAILED, the
occurrence went degraded or failed, and "Class Degraded" or "Class Failed
to Connect" fired. These drive a real Orchestrator over a real database,
restart it by building a second Orchestrator on the same database, and fold
the result back into the occurrence through the scheduler's own reconcile
and teardown.
"""

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fixtures import leg_named, make_config
from helpers import FakeAlerter, FakeCodec, FakePexip, fast_clock
from sentinel.config import DeviceConfig
from sentinel.orchestrator import END_OF_CLASS_NO_REDIAL_SEC
from sentinel.db import DB
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_DISCONNECTED,
    Orchestrator,
    SESSION_ACTIVE,
    SESSION_DISCONNECTED,
    SESSION_PARTIAL,
)
from sentinel.scheduler import SchedulerThread
from sentinel.timeutil import get_zone, store_utc

NY = get_zone("America/New_York")
VMR = "dl-test@example.org"
ROOMS = ["Room A", "Room B"]
SITE = [{"site": "University of Brightview",
         "destination": "12345678901@zoomcrc.com", "kind": "external"}]


class RestartKeepsDeliberateLeavesTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org"),
        ])
        self.codec = FakeCodec()
        for room in ROOMS:
            self.codec.set(room)
        self.pexip = None
        self.alerter = FakeAlerter()

    def tearDown(self):
        self.db.close()

    # -- fixtures -------------------------------------------------------

    def _orchestrator(self):
        sleep_fn, monotonic_fn = fast_clock()
        return Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            alerter=self.alerter, pexip_client=self.pexip,
                            sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    def _scheduler(self, orch):
        return SchedulerThread(self.db, orch, lambda m: None,
                               alerter=self.alerter, config=self.config)

    def _tmp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def _class(self, ends_in_sec=3600, auto_reconnect=True,
               external_sites=None):
        """A running class on today's date, its rooms dialled in. Returns
        (orchestrator, occurrence id, session id)."""
        today = datetime.now(NY).strftime("%Y-%m-%d")
        series = self.db.schedule.insert_series(
            "Sociology", VMR, "08:00", "08:45", "0123456", today, today,
            json.dumps(ROOMS), auto_reconnect=auto_reconnect)
        now = datetime.now(timezone.utc)
        self.db.schedule.add_occurrence(
            series, today,
            starts_at_utc=store_utc(now - timedelta(minutes=40)),
            ends_at_utc=store_utc(now + timedelta(seconds=ends_in_sec)),
            status="active")
        occ = self.db.schedule.get_occurrences(today, today)[0]["occurrence_id"]
        orch = self._orchestrator()
        sid = orch.connect_now(ROOMS, VMR, occurrence_id=occ,
                               auto_reconnect=auto_reconnect,
                               external_sites=external_sites,
                               ends_in_sec=ends_in_sec, background=False)
        self.db.schedule.update_occurrence_status(occ, "active", session_id=sid)
        self.assertEqual(orch.session_state(sid), SESSION_ACTIVE)
        return orch, occ, sid

    def _restart(self, ends_in_sec=None):
        """A fresh process on the same database, taking the class back the
        way SentinelService does at startup, then one monitor pass."""
        revived = self._orchestrator()
        revived.restore_sessions()
        for session in revived.sessions():
            revived.monitor_session(session.id, background=False,
                                    ends_in_sec=ends_in_sec)
        return revived

    def _occ(self, occ_id):
        return next(o for o in self.db.schedule.get_occurrences("2000-01-01",
                                                                "2100-01-01")
                    if o["occurrence_id"] == occ_id)

    def _reconcile_and_end(self, revived, occ_id):
        """The scheduler's reconcile, then its end-of-class teardown.
        Returns the occurrence's status after each."""
        sched = self._scheduler(revived)
        sched._reconcile_occurrence(self._occ(occ_id))
        live = self._occ(occ_id)["status"]
        sched._end_occurrence(self._occ(occ_id))
        return live, self._occ(occ_id)["status"]

    def _leg_row(self, sid, device_name):
        return next(leg for leg in self.db.calls.session_legs(sid)
                    if leg["device_name"] == device_name)

    def _dials_to(self, device_name):
        return sum(1 for name, _n in self.codec.dialed if name == device_name)

    def _assert_room_b_stays_out(self, sid, occ, revived, dials_before):
        leg = leg_named(revived.session(sid), "Room B")
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertTrue(leg.dropped_by_operator)
        self.assertEqual(revived.session_state(sid), SESSION_ACTIVE)
        self.assertEqual(self._dials_to("Room B"), dials_before)
        kinds = [e[1] for e in self.db.fleet.device_events("Room B")]
        self.assertNotIn("restore_dropped", kinds)
        self.assertEqual(self._reconcile_and_end(revived, occ),
                         ("active", "completed"))
        self.assertEqual(self.alerter.raised, [])

    # -- the three ways a room leaves on purpose -------------------------

    def test_a_room_dropped_from_the_board_stays_out_after_a_restart(self):
        orch, occ, sid = self._class()
        orch.disconnect_leg(sid, "Room B")
        self.codec.set("Room B", connects=False)
        self.assertEqual(self._leg_row(sid, "Room B")["dropped_by_operator"],
                         1)
        dials = self._dials_to("Room B")

        revived = self._restart()
        self._assert_room_b_stays_out(sid, occ, revived, dials)

    def test_a_room_that_left_with_auto_reconnect_off_stays_out(self):
        orch, occ, sid = self._class(auto_reconnect=False)
        self.codec.set("Room B", connects=False)
        orch.monitor_session(sid, background=False)
        dials = self._dials_to("Room B")

        revived = self._restart()
        self._assert_room_b_stays_out(sid, occ, revived, dials)

    def test_a_room_that_left_near_the_end_of_class_stays_out(self):
        # The issue's example: the host ends the Zoom at 11:48, the service
        # restarts at 11:49, and the class must still finish completed.
        ends = END_OF_CLASS_NO_REDIAL_SEC - 60
        orch, occ, sid = self._class(ends_in_sec=ends)
        self.codec.set("Room B", connects=False)
        orch.monitor_session(sid, background=False, ends_in_sec=ends)
        dials = self._dials_to("Room B")

        revived = self._restart()
        self._assert_room_b_stays_out(sid, occ, revived, dials)

    def test_an_external_site_that_left_near_the_end_stays_out(self):
        self.pexip = FakePexip()
        self.pexip.external_present = True
        ends = END_OF_CLASS_NO_REDIAL_SEC - 60
        orch, occ, sid = self._class(ends_in_sec=ends, external_sites=SITE)
        self.pexip.external_present = False
        orch.monitor_session(sid, background=False, ends_in_sec=ends)
        self.assertEqual(
            self._leg_row(sid, "University of Brightview")["dropped_by_operator"],
            1)
        self.pexip.dialouts.clear()

        revived = self._restart()
        site = leg_named(revived.session(sid), "University of Brightview")
        self.assertEqual(site.state, LEG_DISCONNECTED)
        self.assertTrue(site.dropped_by_operator)
        self.assertEqual(revived.session_state(sid), SESSION_ACTIVE)
        self.assertEqual(self.pexip.dialouts, [])
        self.assertEqual(self._reconcile_and_end(revived, occ)[0], "active")
        self.assertNotIn("Class Degraded",
                         [a["title"] for a in self.alerter.raised])

    def test_every_room_gone_on_purpose_is_over_not_failed(self):
        orch, occ, sid = self._class(auto_reconnect=False)
        for room in ROOMS:
            self.codec.set(room, connects=False)
        orch.monitor_session(sid, background=False)
        # The process died after the legs were written and before the
        # session's own "disconnected" was: the row still reads open.
        self.db.calls.update_session_state(sid, SESSION_ACTIVE)
        with self.db.transaction():
            self.db.conn.execute("UPDATE call_sessions SET ended_at = NULL WHERE id = ?", (sid,))
        dials = len(self.codec.dialed)

        revived = self._orchestrator()
        self.assertEqual(revived.restore_sessions(), [])
        self.assertIsNone(revived.session_state(sid))
        self.assertEqual(self.db.calls.session_for_occurrence(occ)["state"],
                         SESSION_DISCONNECTED)
        self.assertEqual(len(self.codec.dialed), dials)

        live, final = self._reconcile_and_end(revived, occ)
        self.assertEqual((live, final), ("active", "completed"))
        self.assertNotIn("Class Failed to Connect",
                         [a["title"] for a in self.alerter.raised])

    # -- the resets -------------------------------------------------------

    def test_a_redial_clears_the_flag_in_the_database_at_once(self):
        # redial_leg used to clear it by assignment only, so a restart
        # before the re-dial's own first write brought back a stale True
        # and the room stayed out of the class's health.
        orch, _occ, sid = self._class()
        orch.disconnect_leg(sid, "Room B")
        # The re-dial is under way when the process dies: nothing but the
        # reset itself has been written.
        orch._recover_leg = lambda *a, **kw: False
        orch.redial_leg(sid, "Room B", background=False)
        row = self._leg_row(sid, "Room B")
        self.assertEqual(row["dropped_by_operator"], 0)
        self.assertEqual(row["redials"], 0)

        revived = self._orchestrator()
        revived.restore_sessions()
        self.assertFalse(leg_named(revived.session(sid), "Room B").dropped_by_operator)
        # The room counts again: one in, one out.
        self.assertEqual(revived.session_state(sid), SESSION_PARTIAL)

    def test_a_redialled_room_counts_again_after_a_restart(self):
        orch, _occ, sid = self._class()
        orch.disconnect_leg(sid, "Room B")
        orch.redial_leg(sid, "Room B", background=False)
        self.assertEqual(self._leg_row(sid, "Room B")["state"], LEG_CONNECTED)

        # It drops again while the service is down: an ordinary drop now,
        # so the first monitor pass re-dials it and the class reads short.
        self.codec.set("Room B", connects=False)
        revived = self._orchestrator()
        revived.restore_sessions()
        revived.monitor_session(sid, background=False)
        leg = leg_named(revived.session(sid), "Room B")
        self.assertFalse(leg.dropped_by_operator)
        self.assertEqual(revived.session_state(sid), SESSION_PARTIAL)

    def test_a_pull_in_clears_the_flag_in_the_database_at_once(self):
        self.pexip = FakePexip()
        orch, _occ, sid = self._class()
        orch.disconnect_leg(sid, "Room B")
        self.assertEqual(self._leg_row(sid, "Room B")["dropped_by_operator"],
                         1)
        orch.dialout_leg(sid, "Room B")
        self.assertEqual(self._leg_row(sid, "Room B")["dropped_by_operator"],
                         0)

    # -- the write and read paths -----------------------------------------

    def test_the_flag_is_part_of_every_leg_write(self):
        orch, _occ, sid = self._class()
        self.assertEqual(self._leg_row(sid, "Room A")["dropped_by_operator"], 0)
        self.db.calls.update_leg(sid, "Room A", dropped_by_operator=True)
        self.assertEqual(self._leg_row(sid, "Room A")["dropped_by_operator"],
                         1)
        self.db.calls.update_leg(sid, "Room A", dropped_by_operator=False)
        self.assertEqual(self._leg_row(sid, "Room A")["dropped_by_operator"],
                         0)

    def test_open_sessions_carry_the_flag(self):
        orch, _occ, sid = self._class()
        orch.disconnect_leg(sid, "Room B")
        [session] = self.db.calls.load_open_sessions()
        legs = {leg["device_name"]: leg for leg in session["legs"]}
        self.assertEqual(legs["Room A"]["dropped_by_operator"], 0)
        self.assertEqual(legs["Room B"]["dropped_by_operator"], 1)


class DroppedByOperatorMigrationTests(unittest.TestCase):
    def test_a_database_without_the_column_gains_it_and_old_rows_read_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(path))
            conn.executescript("""
                CREATE TABLE call_sessions (
                    id INTEGER PRIMARY KEY,
                    destination TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    ended_at TEXT,
                    state TEXT NOT NULL,
                    occurrence_id INTEGER,
                    auto_reconnect INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE call_legs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    device_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    codec_call_id TEXT,
                    pexip_participant_id TEXT,
                    pexip_verified INTEGER NOT NULL DEFAULT 0,
                    connected_at TEXT,
                    disconnected_at TEXT,
                    last_error TEXT,
                    note TEXT,
                    UNIQUE(session_id, device_name)
                );
                INSERT INTO call_sessions (id, destination, created_at, state)
                VALUES (4242, '12345@example.org', '2026-01-15T09:00:00',
                        'active');
                INSERT INTO call_legs (session_id, device_name, state, note)
                VALUES (4242, 'Room A', 'connected', NULL),
                       (4242, 'Room B', 'disconnected',
                        'disconnected from the class board');
            """)
            conn.commit()
            conn.close()

            db = DB(path)
            try:
                cols = {r[1]: r for r in
                        db.conn.execute("PRAGMA table_info(call_legs)")}
                self.assertIn("dropped_by_operator", cols)
                self.assertIsNone(db.calls.session_detail(4242)['origin_runtime'])
                self.assertEqual(cols["dropped_by_operator"][3], 1)  # NOT NULL
                self.assertEqual([leg["dropped_by_operator"]
                                  for leg in db.calls.session_legs(4242)], [0, 0])

                # Today's behaviour for a row written before the column: the
                # leg restores as not dropped on purpose.
                config = make_config(devices=[
                    DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1"),
                    DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2")])
                orch = Orchestrator(config, FakeCodec(), db, lambda m: None,
                                    sleep_fn=lambda s: None)
                self.assertEqual(orch.restore_sessions(), [4242])
                self.assertFalse(any(leg.dropped_by_operator
                                     for leg in orch.session(4242).legs))
                # Its dropped flag remains false, but pre-origin history
                # cannot authorize a call at today's configured endpoint.
                self.assertEqual(orch.session_state(4242), 'disconnect_failed')
                self.assertTrue(orch.session(4242).closing)
            finally:
                db.close()

            # Opening it again is a no-op, not a duplicate-column error.
            DB(path).close()


if __name__ == "__main__":
    unittest.main()
