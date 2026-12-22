"""Mid-class recovery (spec §8) and the live class board (spec §5)."""

import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sentinel.config import DeviceConfig
from sentinel.board import _Board
from sentinel.orchestrator import (
    END_OF_CLASS_NO_REDIAL_SEC,
    FAILED_LEG_RETRY_SEC,
    MIDCALL_REDIAL_ATTEMPTS,
)
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL
from sentinel.orchestrator import (
    LEG_CONNECTED,
    LEG_DISCONNECTED,
    LEG_FAILED,
    LEG_RETRYING,
    Orchestrator,
    SESSION_ACTIVE,
    SESSION_DISCONNECTED,
)
from sentinel.scheduler import SchedulerThread
from sentinel.stacked import STACKED_ELSEWHERE
from sentinel.timeutil import get_zone, now_utc, store_utc
from sentinel.web import create_app

from fixtures import local_clock, make_config, make_service
from helpers import (CONNECTED_XML, IDLE_XML, CallListCodec, FakeAlerter,
                     FakeCodec, FakePexip, authenticated_client, fast_clock,
                     restart_orchestrator)

TOKEN = "sekrit"


class ScriptedCodec(FakeCodec):
    """A codec whose in-call state can be flipped between polls, so a room
    can drop out mid-class and come back on a later dial."""

    def __init__(self):
        super().__init__()
        self.in_call = {}
        self.dial_fails = set()

    def set_in_call(self, name, value):
        self.in_call[name] = value

    def dial(self, device, number, protocol="Sip"):
        self.dialed.append((device.name, number))
        if device.name in self.dial_fails:
            raise OSError("unreachable")
        self.in_call[device.name] = True
        return {"call_id": "42", "conference_id": "7"}

    def fetch_status_xml(self, device):
        if self.in_call.get(device.name):
            dest = self._last_dest_for(device.name)
            xml = CONNECTED_XML.format(dest=dest).replace('<Call item="1">', '<Call item="42">')
            return xml.encode(), "https", 10
        return IDLE_XML.encode(), "https", 10


class MidClassRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org"),
        ])
        self.codec = ScriptedCodec()
        self.alerter = FakeAlerter()
        self.mono = [1000.0]
        self.orch = Orchestrator(self.config, self.codec, self.db,
                                 lambda m: None, alerter=self.alerter,
                                 sleep_fn=lambda s: None,
                                 monotonic_fn=lambda: self.mono[0])

    def monitor(self, sid, advance=300):
        """One monitor pass, far enough apart that the retry interval has
        elapsed. The interval itself is covered by its own test."""
        result = self.orch.monitor_session(sid, background=False)
        self.mono[0] += advance
        return result

    def tearDown(self):
        self.db.close()

    def _running_class(self, rooms=("Room A",)):
        for room in rooms:
            self.codec.set("Room A" if room == "Room A" else room)
            self.codec.set_in_call(room, True)
        sid = self.orch.connect_now(list(rooms), "12345@example.org",
                                    occurrence_id=1, background=False)
        return sid

    def _leg(self, sid, room="Room A"):
        return next(leg for leg in self.db.calls.session_legs(sid)
                    if leg["device_name"] == room)

    def test_a_room_that_drops_is_dialled_back_in(self):
        sid = self._running_class()
        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)

        self.codec.set_in_call("Room A", False)     # the room drops
        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result["recovered"], ["Room A"])
        leg = self._leg(sid)
        self.assertEqual(leg["state"], LEG_CONNECTED)

    def test_the_drop_is_recorded_in_the_event_log(self):
        sid = self._running_class()
        self.codec.set_in_call("Room A", False)
        self.orch.monitor_session(sid, background=False)

        events = self.db.fleet.device_events("Room A")
        kinds = [e[1] for e in events]
        self.assertIn("mid_call_redial", kinds)
        self.assertIn("mid_call_recovered", kinds)

    def test_recovery_gives_up_after_two_attempts_and_alerts(self):
        sid = self._running_class()
        self.codec.set_in_call("Room A", False)
        self.codec.dial_fails.add("Room A")          # every re-dial fails

        for _ in range(4):
            self.monitor(sid)

        leg = self._leg(sid)
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertEqual(leg["recovery_exhausted"], 1)
        self.assertEqual([t for t, _ in self.alerter.alerts],
                         ["Room Lost From Class"])

    # -- auto-reconnect off (#114) ------------------------------------

    def _early_ending_class(self, rooms=("Room A",)):
        """A class whose series has auto-reconnect turned off."""
        for room in rooms:
            self.codec.set_in_call(room, True)
        return self.orch.connect_now(list(rooms), "12345@example.org",
                                     occurrence_id=1, background=False,
                                     auto_reconnect=False)

    def test_a_dropped_room_is_left_alone_when_auto_reconnect_is_off(self):
        sid = self._early_ending_class(("Room A", "Room B"))
        dialled_at_start = len(self.codec.dialed)

        self.codec.set_in_call("Room A", False)      # teacher ends early
        result = self.monitor(sid)

        self.assertEqual(result["recovered"], [])
        self.assertEqual(result["lost"], [])
        self.assertEqual(len(self.codec.dialed), dialled_at_start)
        leg = self._leg(sid)
        self.assertEqual(leg["state"], LEG_DISCONNECTED)
        self.assertEqual(leg["redials"], 0)
        self.assertEqual(leg["recovery_exhausted"], 0)

    def test_leaving_early_raises_no_alert_and_does_not_degrade_the_class(self):
        sid = self._early_ending_class(("Room A", "Room B"))
        self.codec.set_in_call("Room A", False)
        for _ in range(4):
            self.monitor(sid)

        self.assertEqual(self.alerter.alerts, [])
        # Room B is still in the class, and a room that left on purpose is
        # not the class failing.
        self.assertEqual(self.orch.session_state(sid), SESSION_ACTIVE)

    def test_leaving_early_is_still_recorded_in_the_event_log(self):
        sid = self._early_ending_class()
        self.codec.set_in_call("Room A", False)
        self.monitor(sid)

        kinds = [e[1] for e in self.db.fleet.device_events("Room A")]
        self.assertIn("left_early", kinds)
        self.assertNotIn("mid_call_redial", kinds)

    def test_a_room_that_never_joined_is_still_retried_with_the_toggle_off(self):
        # Different case entirely (spec §8): the room was never in the
        # class, so the start-of-class retries are untouched by the toggle.
        self.codec.dial_fails.add("Room A")
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    occurrence_id=1, background=False,
                                    auto_reconnect=False)
        self.assertEqual(self._leg(sid)["state"], LEG_FAILED)

        self.codec.dial_fails.discard("Room A")
        result = self.monitor(sid)

        self.assertEqual(result["recovered"], ["Room A"])
        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)

    def test_operator_can_still_redial_a_room_that_left_early(self):
        sid = self._early_ending_class(("Room A", "Room B"))
        self.codec.set_in_call("Room A", False)
        self.monitor(sid)
        self.assertEqual(self._leg(sid)["state"], LEG_DISCONNECTED)

        self.orch.redial_leg(sid, "Room A", background=False)

        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)
        # And the room counts toward the class again, rather than staying
        # excluded as a deliberate drop.
        self.assertEqual(self.orch.session_state(sid), SESSION_ACTIVE)

    def test_the_flag_is_carried_on_the_session_row_across_a_restart(self):
        sid = self._early_ending_class()
        row = next(s for s in self.db.calls.load_open_sessions() if s["id"] == sid)
        self.assertEqual(row["auto_reconnect"], 0)

        # A fresh Orchestrator over the same DB — the restarted service must
        # not chase the room either, without re-resolving the series.
        revived = Orchestrator(self.config, self.codec, self.db,
                               lambda m: None, alerter=self.alerter,
                               sleep_fn=lambda s: None,
                               monotonic_fn=lambda: self.mono[0])
        revived.restore_sessions()
        self.assertFalse(revived.session(sid).auto_reconnect)

    def test_a_normal_class_still_defaults_to_reconnecting(self):
        sid = self._running_class()
        row = next(s for s in self.db.calls.load_open_sessions() if s["id"] == sid)
        self.assertEqual(row["auto_reconnect"], 1)

    def test_alert_message_includes_class_and_room_name(self):
        sid = self._running_class()
        self.codec.set_in_call("Room A", False)
        self.codec.dial_fails.add("Room A")
        for _ in range(4):
            self.monitor(sid)

        _title, msg = self.alerter.alerts[0]
        self.assertIn("Room A", msg)
        self.assertIn("12345", msg)

    def test_alert_is_sent_once_only(self):
        # A class that stays short a room for an hour must not flood the log.
        sid = self._running_class()
        self.codec.set_in_call("Room A", False)
        self.codec.dial_fails.add("Room A")
        for _ in range(10):
            self.monitor(sid)

        self.assertEqual(len(self.alerter.alerts), 1)

    def test_an_unreachable_codec_is_not_treated_as_a_drop(self):
        # Re-dialling a room that is actually still in the class would
        # disrupt a working lesson, so silence is not evidence.
        sid = self._running_class()

        def boom(device):
            raise OSError("timed out")
        self.codec.fetch_status_xml = boom

        result = self.orch.monitor_session(sid, background=False)
        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)

    def test_a_healthy_class_is_left_alone(self):
        sid = self._running_class()
        before = len(self.codec.dialed)
        result = self.orch.monitor_session(sid, background=False)
        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(len(self.codec.dialed), before)

    def test_failed_legs_keep_being_retried_until_they_get_in(self):
        # Spec §8: a room that never connected keeps being retried in the
        # background rather than being written off for the whole period.
        self.codec.set("Room A")
        self.codec.dial_fails.add("Room A")
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    occurrence_id=1, background=False)
        self.assertEqual(self._leg(sid)["state"], LEG_FAILED)

        self.codec.dial_fails.clear()               # the room comes back
        self.monitor(sid)
        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)

    def test_a_leg_that_never_connected_keeps_retrying_past_the_mid_class_cap(self):
        # F10: a room that never got into the call shares no budget with a
        # mid-class drop — spec §8 / walkthrough decision 9 say it keeps
        # retrying every FAILED_LEG_RETRY_SEC until the period ends, not
        # just MIDCALL_REDIAL_ATTEMPTS times.
        self.codec.set("Room A")
        self.codec.dial_fails.add("Room A")
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    occurrence_id=1, background=False)
        leg = self._leg(sid)
        self.assertEqual(leg["state"], LEG_FAILED)
        self.assertIsNone(leg["connected_at"])

        for _ in range(MIDCALL_REDIAL_ATTEMPTS + 3):
            self.monitor(sid)

        leg = self._leg(sid)
        self.assertFalse(leg["recovery_exhausted"])
        self.assertGreater(leg["redials"], MIDCALL_REDIAL_ATTEMPTS)
        self.assertEqual(self.alerter.titles().count("Room Lost From Class"), 0)

    def test_retry_of_a_failed_leg_is_rate_limited(self):
        self.codec.set("Room A")
        self.codec.dial_fails.add("Room A")
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    occurrence_id=1, background=False)
        self.orch.monitor_session(sid, background=False)
        attempts = len(self.codec.dialed)
        self.orch.monitor_session(sid, background=False)   # immediately again
        self.assertEqual(len(self.codec.dialed), attempts)

    def test_monitor_does_not_dial_after_teardown_has_begun(self):
        # F6: nothing fenced _run_monitor/_recover_leg against a teardown
        # already under way on another thread — a monitor pass in flight
        # when the bell hit could dial a room back into the VMR after the
        # occurrence was already recorded as torn down. teardown()/
        # disconnect() set session.closing before anything else runs;
        # confirm a monitor pass respects it.
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.codec.set_in_call("Room A", False)
        self.codec.set_in_call("Room B", False)

        session = self.orch.session(sid)
        session.closing = True
        dialed_before = len(self.codec.dialed)

        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(len(self.codec.dialed), dialed_before)

    def test_one_bad_room_does_not_stop_the_others(self):
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.codec.set_in_call("Room A", False)
        self.codec.set_in_call("Room B", False)
        self.codec.dial_fails.add("Room A")

        result = self.orch.monitor_session(sid, background=False)
        self.assertIn("Room B", result["recovered"])


class EndOfClassNoRedialTests(MidClassRecoveryTests):
    """#444: in a class's last END_OF_CLASS_NO_REDIAL_SEC the monitor dials
    nothing. At Maplecrest the aide powers the room off from the panel a minute
    before the bell, and the re-dial woke it straight back up (#442)."""

    CLASS_SEC = 3600

    def _class_with_end(self, rooms=("Room A", "Room B"), **kwargs):
        for room in rooms:
            self.codec.set_in_call(room, True)
        return self.orch.connect_now(list(rooms), "12345@example.org",
                                     occurrence_id=1, background=False,
                                     ends_in_sec=self.CLASS_SEC, **kwargs)

    def _before_end(self, sid, seconds):
        """Move the clock to `seconds` before the class is due to end."""
        self.mono[0] = self.orch.session(sid).ends_at_mono - seconds

    def test_a_room_that_drops_at_t_minus_4_59_is_left_out(self):
        sid = self._class_with_end()
        dialled = len(self.codec.dialed)
        self._before_end(sid, END_OF_CLASS_NO_REDIAL_SEC - 1)
        self.codec.set_in_call("Room A", False)     # powered off at the panel

        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(len(self.codec.dialed), dialled)
        leg = self._leg(sid)
        self.assertEqual(leg["state"], LEG_DISCONNECTED)
        self.assertEqual(leg["redials"], 0)
        # Recorded as having left, not as a failure: no alert, and with
        # Room B still in, the class reads active rather than degraded.
        self.assertEqual(self.alerter.alerts, [])
        self.assertEqual(self.orch.session_state(sid), SESSION_ACTIVE)
        events = {e[1]: e[4] for e in self.db.fleet.device_events("Room A")}
        self.assertIn("near end of class", events["left_early"])
        self.assertNotIn("mid_call_drop", events)

        # Nor is it picked up by a later pass before the bell.
        self.mono[0] += FAILED_LEG_RETRY_SEC
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(len(self.codec.dialed), dialled)

    def test_a_room_that_drops_at_t_minus_5_01_is_redialled(self):
        sid = self._class_with_end()
        self._before_end(sid, END_OF_CLASS_NO_REDIAL_SEC + 1)
        self.codec.set_in_call("Room A", False)

        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result["recovered"], ["Room A"])
        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)

    def test_an_extend_moves_the_window(self):
        sid = self._class_with_end()
        self._before_end(sid, END_OF_CLASS_NO_REDIAL_SEC - 1)
        self.codec.set_in_call("Room A", False)

        # Extended by ten minutes: the scheduler hands the new end over with
        # the monitor pass, so this is no longer the last five minutes.
        result = self.orch.monitor_session(
            sid, background=False, ends_in_sec=END_OF_CLASS_NO_REDIAL_SEC + 599)
        self.assertEqual(result["recovered"], ["Room A"])

        # And the extended class's own last minutes are covered in turn.
        self.mono[0] += 600
        self.codec.set_in_call("Room A", False)
        result = self.orch.monitor_session(sid, background=False)
        self.assertEqual(result, {"recovered": [], "lost": []})

    def test_a_room_still_retrying_is_not_retried_once_the_window_opens(self):
        sid = self._class_with_end()
        self._before_end(sid, END_OF_CLASS_NO_REDIAL_SEC + FAILED_LEG_RETRY_SEC)
        self.codec.set_in_call("Room A", False)
        self.codec.dial_fails.add("Room A")
        self.orch.monitor_session(sid, background=False)    # the re-dial fails
        self.assertEqual(self._leg(sid)["state"], LEG_RETRYING)
        dialled = len(self.codec.dialed)

        self.codec.dial_fails.clear()
        self.mono[0] += FAILED_LEG_RETRY_SEC     # due again, at T-5:00
        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result, {"recovered": [], "lost": []})
        self.assertEqual(len(self.codec.dialed), dialled)
        # Left as it is for the bell's teardown.
        self.assertEqual(self._leg(sid)["state"], LEG_RETRYING)

    def test_a_room_that_never_joined_is_not_retried_in_the_window(self):
        self.codec.set("Room A")
        self.codec.dial_fails.add("Room A")
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    occurrence_id=1, background=False,
                                    ends_in_sec=self.CLASS_SEC)
        dialled = len(self.codec.dialed)
        self.codec.dial_fails.clear()
        self._before_end(sid, END_OF_CLASS_NO_REDIAL_SEC - 1)

        self.orch.monitor_session(sid, background=False)

        self.assertEqual(len(self.codec.dialed), dialled)
        self.assertEqual(self._leg(sid)["state"], LEG_FAILED)

    def test_auto_reconnect_off_still_reads_as_left_early(self):
        sid = self._class_with_end(auto_reconnect=False)
        self._before_end(sid, END_OF_CLASS_NO_REDIAL_SEC - 1)
        self.codec.set_in_call("Room A", False)

        self.orch.monitor_session(sid, background=False)

        leg = self._leg(sid)
        self.assertEqual(leg["state"], LEG_DISCONNECTED)

    def test_a_session_with_no_end_keeps_redialling(self):
        # Connect Now: no scheduled end, so no last minutes either.
        for room in ("Room A", "Room B"):
            self.codec.set_in_call(room, True)
        sid = self.orch.connect_now(["Room A", "Room B"], "12345@example.org",
                                    background=False)
        self.assertIsNone(self.orch.session(sid).ends_at_mono)
        self.mono[0] += 10 * self.CLASS_SEC
        self.codec.set_in_call("Room A", False)

        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result["recovered"], ["Room A"])

    def test_the_board_redial_is_not_gated(self):
        sid = self._class_with_end()
        self._before_end(sid, 60)
        self.codec.set_in_call("Room A", False)
        self.orch.monitor_session(sid, background=False)
        self.assertEqual(self._leg(sid)["state"], LEG_DISCONNECTED)

        self.orch.redial_leg(sid, "Room A", background=False)

        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)
        self.assertEqual(self.orch.session_state(sid), SESSION_ACTIVE)


class AdhocSessionIdsTests(MidClassRecoveryTests):
    """Issue #33: Connect Now sessions have no occurrence, so nothing in the
    scheduler ever called monitor_session for them and a dropped room's
    session sat 'active' forever. adhoc_session_ids() is what the scheduler
    now sweeps on its own tick to reach these the same way it already
    reaches scheduled occurrences."""

    def _running_adhoc_class(self, rooms=("Room A",)):
        for room in rooms:
            self.codec.set("Room A" if room == "Room A" else room)
            self.codec.set_in_call(room, True)
        sid = self.orch.connect_now(list(rooms), "12345@example.org",
                                    occurrence_id=None, background=False)
        return sid

    def test_a_connect_now_session_is_reported(self):
        sid = self._running_adhoc_class()
        self.assertIn(sid, self.orch.adhoc_session_ids())

    def test_a_scheduled_occurrences_session_is_excluded(self):
        # The scheduler already watches this one via _maybe_monitor_legs;
        # sweeping it again here would just be duplicate work.
        self.codec.set("Room A")
        self.codec.set_in_call("Room A", True)
        sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                    background=False, occurrence_id=7)
        self.assertNotIn(sid, self.orch.adhoc_session_ids())

    def test_a_session_mid_teardown_is_excluded(self):
        sid = self._running_adhoc_class()
        self.orch.session(sid).closing = True
        self.assertNotIn(sid, self.orch.adhoc_session_ids())

    def test_a_fully_disconnected_session_is_excluded(self):
        sid = self._running_adhoc_class()
        self.orch.teardown(sid)
        self.assertNotIn(sid, self.orch.adhoc_session_ids())

    def test_the_reported_id_can_be_monitored_and_a_drop_is_caught(self):
        # End-to-end version of the bug: use the id exactly the way the
        # scheduler's sweep would, and confirm the existing drop-detection
        # actually fires through it.
        sid = self._running_adhoc_class()
        self.assertIn(sid, self.orch.adhoc_session_ids())

        self.codec.set_in_call("Room A", False)
        result = self.orch.monitor_session(sid, background=False)
        self.assertEqual(result["recovered"], ["Room A"])


class RecoveryBudgetPersistenceTests(MidClassRecoveryTests):
    """The re-dial budget is per class, not per process.

    It used to live only in memory, so a service that restarted mid-class
    handed every room a fresh set of attempts — and a room that cannot be
    recovered gets re-dialled indefinitely by a service that bounces.
    """

    def _restarted_orchestrator(self):
        """A second Orchestrator over the same database — what the next
        process sees. In-memory sessions do not survive; the call log does."""
        return Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            alerter=self.alerter, sleep_fn=lambda s: None,
                            monotonic_fn=lambda: self.mono[0])

    def _exhaust_room_b(self):
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.codec.set_in_call("Room B", False)
        self.codec.dial_fails.add("Room B")
        for _ in range(4):
            self.monitor(sid)
        return sid

    def test_the_spent_budget_is_written_to_the_call_log(self):
        sid = self._exhaust_room_b()
        leg = self._leg(sid, "Room B")
        self.assertEqual(leg["redials"], MIDCALL_REDIAL_ATTEMPTS)
        self.assertEqual(leg["recovery_exhausted"], 1)

    def test_a_restart_does_not_refill_the_budget(self):
        sid = self._exhaust_room_b()
        dialled = len([d for d in self.codec.dialed if d[0] == "Room B"])

        restarted = self._restarted_orchestrator()
        self.assertIn(sid, restarted.restore_sessions())
        self.mono[0] += 300
        restarted.monitor_session(sid, background=False)

        self.assertEqual(
            len([d for d in self.codec.dialed if d[0] == "Room B"]), dialled)

    def test_a_room_with_budget_left_is_still_recovered_after_a_restart(self):
        # The counter must be carried across, not treated as "give up".
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.codec.set_in_call("Room B", False)
        self.codec.dial_fails.add("Room B")
        self.monitor(sid)                       # one attempt spent, one left

        restarted = self._restarted_orchestrator()
        restarted.restore_sessions()
        self.codec.dial_fails.clear()
        self.mono[0] += 300
        result = restarted.monitor_session(sid, background=False)

        self.assertEqual(result["recovered"], ["Room B"])
        self.assertEqual(self._leg(sid, "Room B")["redials"],
                         MIDCALL_REDIAL_ATTEMPTS)


class LegControlTests(MidClassRecoveryTests):
    def test_manual_redial_resets_the_automatic_budget(self):
        sid = self._running_class()
        self.codec.set_in_call("Room A", False)
        self.codec.dial_fails.add("Room A")
        for _ in range(4):
            self.monitor(sid)
        self.assertEqual(self._leg(sid)["state"], LEG_FAILED)

        # An operator watching the board decides it is worth another go.
        self.codec.dial_fails.clear()
        self.orch.redial_leg(sid, "Room A", background=False)
        self.assertEqual(self._leg(sid)["state"], LEG_CONNECTED)

    def test_disconnect_leg_drops_one_room_only(self):
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.orch.disconnect_leg(sid, "Room A")
        self.assertEqual(self._leg(sid, "Room A")["state"], LEG_DISCONNECTED)
        self.assertEqual(self._leg(sid, "Room B")["state"], LEG_CONNECTED)

    def test_dropping_a_room_manually_does_not_page_a_false_degraded(self):
        # F18: disconnect_leg's own docstring says a deliberately dropped
        # room does not mean the class failed, but the next monitor pass
        # used to recompute session state over every leg including the
        # dropped one, turning a healthy remaining room into "partial" and
        # paging "Class Degraded".
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.orch.disconnect_leg(sid, "Room A")
        self.monitor(sid)
        self.assertEqual(self.orch.session_state(sid), SESSION_ACTIVE)

    def test_dropping_every_room_manually_resolves_to_disconnected(self):
        # Related to F18: a session whose rooms were all manually dropped
        # one at a time used to stay 'active' forever (nothing ever
        # recomputed it), and would be restored as an in-flight call on the
        # next restart. Checked against the DB, not session_state(): F19
        # prunes a session from memory the moment it resolves to
        # disconnected, so the call log is the only place left to see it.
        sid = self._running_class(rooms=("Room A", "Room B"))
        self.orch.disconnect_leg(sid, "Room A")
        self.orch.disconnect_leg(sid, "Room B")
        self.monitor(sid)
        self.assertIsNone(self.orch.session_state(sid))
        row = self.db.conn.execute(
            "SELECT state, ended_at FROM call_sessions WHERE id = ?",
            (sid,)).fetchone()
        self.assertEqual(row[0], SESSION_DISCONNECTED)
        self.assertIsNotNone(row[1])

    def test_dialout_requires_pexip(self):
        sid = self._running_class()
        with self.assertRaises(ValueError) as ctx:
            self.orch.dialout_leg(sid, "Room A")
        self.assertIn("Pexip is not configured", str(ctx.exception))

    def test_dialout_pulls_the_room_in(self):
        class FakePexip:
            def __init__(self): self.dialled = []
            def dial_out(self, alias, destination, **kw):
                self.dialled.append((alias, destination, kw.get("role")))
                return "pex-77"
            def get_participant(self, pid):
                # The room answers: connect_time is what dialout_leg's
                # verify reads (#30 Phase 4).
                return {"id": pid, "connect_time": "2026-07-29T12:00:00"}
        pexip = FakePexip()
        self.orch.pexip = pexip

        sid = self._running_class()
        pid = self.orch.dialout_leg(sid, "Room A")
        self.assertEqual(pid, "pex-77")
        # chair, matching what the room would have got dialling in itself
        # (#144) — "Pull room in" must not quietly demote it.
        self.assertEqual(pexip.dialled,
                         [("12345", "18101@example.org", "chair")])
        self.assertEqual(self._leg(sid)["pexip_participant_id"], "pex-77")
        # And it resolves itself rather than parking RETRYING for the
        # monitor to codec-re-dial (the Phase 4 duplicate-participant bug).
        self.assertEqual(self._leg(sid)["state"], "connected")

    def test_unknown_room_or_session_raises(self):
        sid = self._running_class()
        with self.assertRaises(ValueError):
            self.orch.redial_leg(sid, "Nowhere", background=False)
        with self.assertRaises(ValueError):
            self.orch.disconnect_leg(9999, "Room A")


class BoardTestCase(unittest.TestCase):
    def setUp(self):
        config = make_config(timezone="America/New_York",
                             dial_direction="codec",
                             devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org"),
        ])
        self.service = make_service(config)
        self.client = authenticated_client(create_app(self.service), TOKEN)

    def tearDown(self):
        self.service.db.close()

    def _class_now(self, status="active", session_id=None, offset_min=0,
                   external_sites=None, vmr_alias="12345@example.org",
                   **destination):
        start = now_utc() + timedelta(minutes=offset_min) - timedelta(minutes=5)
        end = start + timedelta(hours=1)
        series_id = self.service.db.schedule.insert_series(
            "Algebra 2", vmr_alias, "09:00", "10:00", "0,1,2,3,4,5,6",
            "2026-01-01", "2030-01-01", json.dumps(["Room A", "Room B"]),
            external_sites=(json.dumps(external_sites)
                            if external_sites else None),
            **destination)
        # The occurrence's date is a local calendar date in the configured
        # zone, which is what class_board() looks the class up by. Reading it
        # off the *host* zone put the row on tomorrow's date whenever the two
        # disagreed, and the board then found nothing.
        date = start.astimezone(
            get_zone(self.service.config.timezone)).strftime("%Y-%m-%d")
        self.service.db.schedule.add_occurrence(series_id, date, store_utc(start),
                                                store_utc(end))
        occ_id = self.service.db.schedule.get_occurrences(date, date)[0]["occurrence_id"]
        self.service.db.schedule.update_occurrence_status(occ_id, status,
                                                          session_id=session_id)
        return occ_id


class ClassBoardTests(BoardTestCase):
    def test_duration_preserves_both_dst_instants_and_rejects_unknown_legacy_time(self):
        now = datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)
        for value, expected in (("2026-11-01T01:30:00-04:00", 5400),
                                ("2026-11-01T01:30:00-05:00", 1800),
                                ("2026-11-01T01:30:00", None),
                                ("2026-11-01T08:00:00+00:00", None),
                                ("invalid", None)):
            with self.subTest(value=value):
                self.assertEqual(_Board._leg_duration({"state": "connected", "connected_at": value}, now), expected)

    def test_the_probe_map_is_read_once_per_board_not_per_class(self):
        # #175: a wall display fetches the board every few seconds, and the
        # newest-probe-per-room map is the same for every class on it.
        from unittest import mock

        for offset in (0, 1, 2):
            self._class_now(offset_min=offset)
        with mock.patch.object(self.service.db.fleet, "latest_dialout_probes",
                               wraps=self.service.db.fleet.latest_dialout_probes) as probed:
            board = self.client.get("/api/board").get_json()
        self.assertEqual(len(board["classes"]), 3)
        self.assertEqual(probed.call_count, 1)
        # The readiness block still gets its probe data.
        self.assertIn("dialout_state", board["classes"][0]["readiness"])

    def test_board_is_empty_when_nothing_is_scheduled(self):
        board = self.client.get("/api/board").get_json()
        self.assertEqual(board["classes"], [])

    def test_running_class_appears_with_its_rooms(self):
        self._class_now()
        board = self.client.get("/api/board").get_json()
        self.assertEqual(len(board["classes"]), 1)
        entry = board["classes"][0]
        self.assertEqual(entry["name"], "Algebra 2")
        self.assertTrue(entry["running"])
        self.assertEqual([leg["device_name"] for leg in entry["legs"]],
                         ["Room A", "Room B"])
        self.assertEqual(entry["legs"][0]["school"], "Brookside")

    def test_before_session_admission_matching_polls_still_show_manual_joins(self):
        self._class_now(status="pending")
        with self.service._state_lock:
            self.service._latest = {
                name: {"status": "IN_CALL", "call_info": {"far_end": "12345@example.org"}}
                for name in ("Room A", "Room B")}
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertIsNone(entry["session_id"])
        self.assertTrue(entry["readiness"]["ready"])
        self.assertEqual(entry["readiness"]["connected_rooms"], ["Room A", "Room B"])

    def test_owned_connected_legs_do_not_override_an_idle_poller_observation(self):
        self.service.orchestrator.codec = ScriptedCodec()
        sid = self.service.orchestrator.connect_now(
            ["Room A", "Room B"], "12345@example.org", background=False)
        self._class_now(session_id=sid)
        with self.service._state_lock:
            self.service._latest = {
                "Room A": {"status": "OK", "call_info": None},
                "Room B": {"status": "IN_CALL", "call_info": {"far_end": "12345@example.org"}}}
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual([leg["leg_state"] for leg in entry["legs"]], ["connected", "connected"])
        self.assertEqual(entry["readiness"]["connected_rooms"], ["Room B"])
        self.assertFalse(entry["readiness"]["ready"])

    def test_board_fuses_leg_state_with_independent_poller_status(self):
        # The board's job is knowing which *class* is broken, which means
        # showing both what the class believes and what the fleet sees.
        self.service.orchestrator.codec = ScriptedCodec()
        self.service.orchestrator.codec.set("Room A")
        self.service.orchestrator.codec.set_in_call("Room A", False)
        sid = self.service.orchestrator.connect_now(
            ["Room A"], "12345@example.org", background=False)
        self._class_now(session_id=sid)

        from sentinel.status import PollResult
        self.service.process_result(
            PollResult(device=self.service.config.devices[0], reachable=False))

        entry = self.client.get("/api/board").get_json()["classes"][0]
        leg = next(candidate for candidate in entry["legs"] if candidate["device_name"] == "Room A")
        self.assertEqual(leg["leg_state"], LEG_CONNECTED)
        self.assertEqual(leg["device_status"], "DOWN")

    def test_an_external_site_is_shown_beside_the_rooms(self):
        # #127: a college is a participant of the class, so it belongs on
        # the board — but with none of a room's columns or buttons.
        self._class_now(external_sites=[
            {"site": "University of Brightview",
             "destination": "12345678901@zoomcrc.com", "kind": "external"}])
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual([leg["device_name"] for leg in entry["legs"]],
                         ["Room A", "Room B", "University of Brightview"])
        site = entry["legs"][-1]
        self.assertTrue(site["external"])
        self.assertEqual(site["destination_label"], "Zoom meeting 12345678901")
        self.assertIsNone(site["school"])
        # Pull in is a codec operation, so the board disables it with a reason.
        self.assertEqual(site["suggested_action"]["blocked_reason"],
                         "external participant")

    def test_a_room_a_district_closure_left_out_is_listed_as_closed(self):
        """#359: the closed room stays on the card, after the others, with
        nothing to press and no part in the readiness rollup."""
        occ_id = self._class_now(status="pending", offset_min=10)
        self.service.db.conn.execute(
            "UPDATE occurrences SET closed_rooms = ?, closure_note = ? WHERE id = ?",
            (json.dumps(["Room B"]), "Cedarwood closed (Snow day)", occ_id))
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual([leg["device_name"] for leg in entry["legs"]],
                         ["Room A", "Room B"])
        closed = entry["legs"][1]
        self.assertTrue(closed["closed"])
        self.assertEqual(closed["leg_state"], "closed")
        self.assertEqual(closed["note"], "Cedarwood closed (Snow day)")
        self.assertEqual(entry["closed_rooms"], ["Room B"])
        reasons = " ".join(entry["readiness"].get("reasons") or [])
        self.assertNotIn("Room B", reasons)

    def test_a_vmr_class_carries_its_destination_and_nothing_else_moved(self):
        """Spec §7: the board shows the destination for both kinds — which
        must not disturb the kind it has always shown.

        The four fields #291 adds are the only additions, and on a VMR
        class each says exactly what `vmr_alias` has always said.
        """
        pre_291 = {
            "occurrence_id", "name", "date", "status", "vmr_alias",
            "starts_at", "ends_at", "start_time", "end_time",
            "scheduled_end_time", "extended_by_sec", "extension_cap_sec",
            "running", "session_id", "session_state", "legs", "readiness",
            # #359, empty on a class no district closure touched.
            "closed_rooms", "closure_note",
            "transport", "fallback",
        }
        self._class_now()
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual(set(entry) - pre_291,
                         {"destination", "destination_kind",
                          "destination_label", "external_room"})
        self.assertEqual(entry["vmr_alias"], "12345@example.org")
        self.assertEqual(entry["destination"], "12345@example.org")
        self.assertEqual(entry["destination_kind"], "vmr")
        self.assertEqual(entry["destination_label"], "VMR 12345@example.org")
        self.assertIsNone(entry["external_room"])

    def test_a_direct_class_names_the_room_it_was_booked_on(self):
        # The card had nothing to render: a direct class stores '' for its
        # alias, so the wall display said "VMR " and stopped for the one
        # kind of class with no Pexip to ask about it.
        dest_id = self.service.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901.4321..987654@zoomcrc.com", "external")
        self._class_now(vmr_alias="", destination_kind="external",
                        external_destination_id=dest_id,
                        external_mode="direct")
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual(entry["vmr_alias"], "")
        self.assertEqual(entry["external_room"], "OAKMERE SOC 150A")
        self.assertEqual(entry["destination_kind"], "external")
        self.assertEqual(entry["destination"],
                         "12345678901.4321..987654@zoomcrc.com")
        # In full, passcode and host key included (spec §3).
        self.assertEqual(entry["destination_label"],
                         "Zoom meeting 12345678901.4321..987654")

    def test_a_bridged_class_reads_as_the_vmr_it_actually_dials(self):
        """Spec §4: a bridged class holds a real conference of ours and
        keeps every Pexip-side behaviour, so its destination is the alias —
        the same distinction the legs already draw. Its far end arrives
        separately, as an external leg (#127)."""
        dest_id = self.service.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901@zoomcrc.com", "external")
        self._class_now(vmr_alias="60000", destination_kind="external",
                        external_destination_id=dest_id,
                        external_mode="bridged")
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual(entry["destination"], "60000")
        self.assertEqual(entry["destination_kind"], "vmr")
        self.assertEqual(entry["destination_label"], "VMR 60000")
        # Still worth carrying: it is the room this class was booked on.
        self.assertEqual(entry["external_room"], "OAKMERE SOC 150A")

    def test_a_class_whose_room_was_deleted_still_renders(self):
        # The resolver is total by construction, and describe() on a lost
        # destination is what previously took the whole board down for one
        # broken class. Labelled only when there is something to label.
        dest_id = self.service.db.schedule.create_external_destination(
            "OAKMERE SOC 150A", "12345678901@zoomcrc.com", "external")
        self._class_now(vmr_alias="", destination_kind="external",
                        external_destination_id=dest_id,
                        external_mode="direct")
        self.service.db.conn.execute(
            "DELETE FROM external_destinations WHERE id = ?", (dest_id,))
        self.service.db.conn.commit()
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertEqual(entry["destination"], "")
        self.assertEqual(entry["destination_kind"], "external")
        self.assertIsNone(entry["destination_label"])
        self.assertIsNone(entry["external_room"])

    def test_the_registry_is_read_once_per_board_not_per_class(self):
        # #175 again: this endpoint is refetched every few seconds by a
        # wall display, and the registry is one map that answers every
        # class on it.
        from unittest import mock

        for offset in (0, 1, 2):
            self._class_now(offset_min=offset)
        with mock.patch.object(
                self.service.db.schedule, "list_external_destinations",
                wraps=self.service.db.schedule.list_external_destinations) as listed:
            board = self.client.get("/api/board").get_json()
        self.assertEqual(len(board["classes"]), 3)
        self.assertEqual(listed.call_count, 1)

    def test_classes_far_outside_the_window_are_not_shown(self):
        self._class_now(status="pending", offset_min=600)      # 10 hours out
        self.assertEqual(self.client.get("/api/board").get_json()["classes"], [])

    def test_unended_live_class_remains_visible_after_the_display_window(self):
        self._class_now(status="active", offset_min=-600)
        self.assertEqual(len(self.client.get("/api/board").get_json()["classes"]), 1)

    def test_board_reports_its_timezone_without_token_enablement_state(self):
        board = self.client.get("/api/board").get_json()
        self.assertNotIn("orchestration_enabled", board)
        self.assertEqual(board["timezone"], "America/New_York")

    def test_board_flags_a_vmr_absent_from_the_cached_alias_set(self):
        # The wiring the pure-function tests could not catch (#96): the
        # aliases a materialize pass learned have to reach _board_entry.
        self._class_now()
        self.service.scheduler_thread.known_vmr_aliases = {"99999@example.org"}
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertFalse(entry["readiness"]["vmr_exists"])
        self.assertIn("VMR 12345@example.org missing on Pexip",
                      entry["readiness"]["reasons"])

    def test_board_leaves_vmr_unknown_when_the_cache_is_empty(self):
        # Pexip unconfigured or unreachable: missing evidence is not
        # evidence of a missing VMR, so no class gets a false warning.
        self._class_now()
        self.assertIsNone(self.service.known_vmr_aliases)
        entry = self.client.get("/api/board").get_json()["classes"][0]
        self.assertTrue(entry["readiness"]["vmr_exists"])
        self.assertNotIn("VMR 12345@example.org missing on Pexip",
                         entry["readiness"]["reasons"])

    def test_board_page_renders(self):
        resp = self.client.get("/board")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"/api/board", resp.data)


class ParkedRetryBoardTests(BoardTestCase):
    """#418: a room that missed the bell and whose first mid-class re-dial
    failed sits RETRYING until the next monitor pass. Nothing is dialling
    then, and the board must not say "wait" and disable Re-dial and Pull in
    for the rest of the class."""

    def setUp(self):
        super().setUp()
        self.orch = self.service.orchestrator
        self.codec = ScriptedCodec()
        self.codec.set("Room A")
        self.codec.dial_fails.add("Room A")
        self.orch.codec = self.codec
        self.orch.sleep = lambda s: None
        self.mono = [1000.0]
        self.orch.monotonic = lambda: self.mono[0]
        self.occ_id = self._class_now()

    def _start(self):
        # An occurrence id, or a session whose every room failed is torn
        # down at the end of the start sequence.
        self.sid = self.orch.connect_now(["Room A"], "12345@example.org",
                                         occurrence_id=self.occ_id,
                                         background=False)
        self.service.db.schedule.update_occurrence_status(self.occ_id, "active",
                                                          session_id=self.sid)

    def _room_a(self):
        entry = self.client.get("/api/board").get_json()["classes"][0]
        return next(leg for leg in entry["legs"] if leg["device_name"] == "Room A")

    def test_a_room_parked_after_a_failed_re_dial_keeps_its_buttons(self):
        self._start()
        self.assertEqual(self._room_a()["leg_state"], LEG_FAILED)

        self.orch.monitor_session(self.sid, background=False)

        leg = self._room_a()
        self.assertEqual(leg["leg_state"], LEG_RETRYING)
        self.assertGreaterEqual(leg["attempts"], 1)
        self.assertEqual(leg["suggested_action"]["action"], "redial")

    def test_a_re_dial_in_flight_still_says_wait(self):
        self._start()
        self.orch.monitor_session(self.sid, background=False)   # parks, with an error
        self.mono[0] += FAILED_LEG_RETRY_SEC

        dialling, release = threading.Event(), threading.Event()
        plain_dial = self.codec.dial

        def held_dial(device, number, protocol="Sip"):
            dialling.set()
            release.wait(timeout=5)
            return plain_dial(device, number, protocol)
        self.codec.dial = held_dial

        worker = threading.Thread(target=self.orch.monitor_session,
                                  args=(self.sid, False))
        worker.start()
        try:
            self.assertTrue(dialling.wait(timeout=5))
            leg = self._room_a()
            self.assertEqual(leg["leg_state"], LEG_RETRYING)
            self.assertEqual(leg["suggested_action"]["action"], "wait")
            # Off the re-dial count, not the start's attempts (#425).
            self.assertEqual(leg["suggested_action"]["label"],
                             "Wait — re-dial 2 in progress")
        finally:
            release.set()
            worker.join(timeout=5)
        self.assertEqual(self._room_a()["suggested_action"]["action"], "redial")

    def test_the_start_sequence_pause_between_attempts_still_says_wait(self):
        # RETRYING, with the first attempt's error, for DIAL_RETRY_DELAY_SEC
        # before attempt 2: a board click there would dial alongside it.
        pausing, release = threading.Event(), threading.Event()

        def held_sleep(seconds):
            pausing.set()
            release.wait(timeout=5)
        self.orch.sleep = held_sleep

        worker = threading.Thread(target=self._start)
        worker.start()
        try:
            self.assertTrue(pausing.wait(timeout=5))
            sid = next(s["id"] for s in self.orch.sessions_snapshot())
            self.service.db.schedule.update_occurrence_status(self.occ_id, "active",
                                                              session_id=sid)
            leg = self._room_a()
            self.assertEqual(leg["leg_state"], LEG_RETRYING)
            self.assertTrue(leg["error"])
            self.assertEqual(leg["suggested_action"]["action"], "wait")
        finally:
            release.set()
            worker.join(timeout=5)


class StackedCallBoardTests(BoardTestCase):
    """#392: what the detector confirmed on a leg rides the board
    payload as {title, detail, severity}, so the badge never parses the
    "; "-joined Leg.stacked_call. Display only: nothing here acts on it."""

    def setUp(self):
        super().setUp()
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.orch.codec = self.codec
        self.orch.sleep, self.orch.monotonic = fast_clock()

    def _start(self, rooms=("Room A", "Room B"), vmr="12345@example.org",
               external_sites=None):
        occ_id = self._class_now(vmr_alias=vmr, external_sites=external_sites)
        sid = self.orch.connect_now(list(rooms), vmr, occurrence_id=occ_id,
                                    background=False,
                                    external_sites=external_sites)
        self.service.db.schedule.update_occurrence_status(occ_id, "active",
                                                          session_id=sid)
        return sid

    def _pass(self, sid, n=1):
        for _ in range(n):
            self.orch.monitor_session(sid, background=False)

    def _legs(self):
        entry = self.client.get("/api/board").get_json()["classes"][0]
        return {leg["device_name"]: leg for leg in entry["legs"]}

    def test_a_room_in_a_p2p_call_and_the_class_carries_the_finding(self):
        """A P2P call to the other room of the
        class, held, under the class call."""
        sid = self._start()
        self.codec.calls["Room A"] = [
            ("3", "sip:18102@example.org", "OnHold"),
            ("1", "12345@example.org", "Connected")]
        self._pass(sid, 2)

        legs = self._legs()
        [finding] = legs["Room A"]["stacked_calls"]
        self.assertEqual(finding["title"], STACKED_ELSEWHERE)
        self.assertEqual(finding["severity"], "critical")
        self.assertIn("sip:18102@example.org (call 3, OnHold)",
                      finding["detail"])
        self.assertEqual(legs["Room B"]["stacked_calls"], [])
        # Display only: the room is still connected and nothing hung up.
        self.assertEqual(legs["Room A"]["leg_state"], LEG_CONNECTED)
        self.assertEqual(self.codec.disconnected, [])

    def test_the_finding_leaves_the_board_when_it_clears(self):
        sid = self._start()
        self.codec.calls["Room A"] = [
            ("3", "sip:18102@example.org", "OnHold"),
            ("1", "12345@example.org", "Connected")]
        self._pass(sid, 2)
        self.assertTrue(self._legs()["Room A"]["stacked_calls"])

        self.codec.calls["Room A"] = [("1", "12345@example.org", "Connected")]
        self._pass(sid)
        self.assertEqual(self._legs()["Room A"]["stacked_calls"], [])

    def test_a_normal_class_carries_no_finding(self):
        sid = self._start()
        self._pass(sid, 3)
        legs = self._legs()
        self.assertEqual([leg["stacked_calls"] for leg in legs.values()], [[], []])

    def test_one_pass_is_not_yet_a_finding(self):
        sid = self._start()
        self.codec.calls["Room A"] = [
            ("3", "sip:18102@example.org", "OnHold"),
            ("1", "12345@example.org", "Connected")]
        self._pass(sid)
        self.assertEqual(self._legs()["Room A"]["stacked_calls"], [])

    def test_a_class_being_torn_down_or_ended_shows_no_finding(self):
        # Only a clean reading clears a finding, and no monitor pass reads a
        # class once teardown starts, so nothing may carry one past it.
        sid = self._start()
        self.codec.calls["Room A"] = [
            ("3", "sip:18102@example.org", "OnHold"),
            ("1", "12345@example.org", "Connected")]
        self._pass(sid, 2)
        self.assertTrue(self._legs()["Room A"]["stacked_calls"])

        self.orch.session(sid).closing = True
        self.assertEqual(self._legs()["Room A"]["stacked_calls"], [])
        self.orch.session(sid).closing = False

        # Ended: the board falls back to the call log, which never kept it.
        self.orch.disconnect(sid, background=False)
        self.assertEqual(self._legs()["Room A"]["stacked_calls"], [])


class BoardActionTests(BoardTestCase):
    def _live_class(self):
        codec = ScriptedCodec()
        codec.set("Room A")
        codec.set("Room B")
        codec.set_in_call("Room A", False)
        codec.set_in_call("Room B", False)
        self.service.orchestrator.codec = codec
        sid = self.service.orchestrator.connect_now(
            ["Room A", "Room B"], "12345@example.org", background=False)
        occ_id = self._class_now(session_id=sid)
        return codec, sid, occ_id

    def _post(self, url, token=TOKEN, json=None):
        headers = {"X-CSRF-Token": token} if token else {}
        resp = self.client.post(url, headers=headers, json=json)
        # These endpoints answer 202 and do the work on a background thread.
        for thread in threading.enumerate():
            if thread.name.startswith(("SentinelDisc", "SentinelRedial",
                                       "SentinelConnect", "SentinelMonitor")):
                thread.join(timeout=5)
        return resp

    def test_end_class_disconnects_everything(self):
        codec, sid, occ_id = self._live_class()
        resp = self._post(f"/api/board/occurrences/{occ_id}/end")
        # 200, not 202: the hangup runs before the response, so "the class
        # ended" is something the answer can actually assert (#47).
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True, "failures": []})
        self.assertEqual(
            {name for name, _ in codec.disconnected}, {"Room A", "Room B"})
        detail = self.service.db.calls.occurrence_detail(occ_id)
        self.assertEqual(detail["status"], "completed")

    def test_end_class_needs_a_token(self):
        _, _, occ_id = self._live_class()
        self.assertEqual(self._post(f"/api/board/occurrences/{occ_id}/end",
                                    token=None).status_code, 403)

    def test_ending_a_class_that_is_not_running_is_409(self):
        occ_id = self._class_now(status="completed")
        self.assertEqual(
            self._post(f"/api/board/occurrences/{occ_id}/end").status_code, 409)

    def test_ending_an_unknown_class_is_404(self):
        self.assertEqual(
            self._post("/api/board/occurrences/999/end").status_code, 404)

    def test_drop_one_room(self):
        codec, sid, _ = self._live_class()
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/disconnect")
        self.assertEqual(resp.status_code, 202)
        states = {leg["device_name"]: leg["state"]
                  for leg in self.service.db.calls.session_legs(sid)}
        self.assertEqual(states["Room A"], LEG_DISCONNECTED)
        self.assertEqual(states["Room B"], LEG_CONNECTED)

    def test_redial_one_room(self):
        codec, sid, _ = self._live_class()
        codec.set_in_call("Room A", False)
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/redial")
        self.assertEqual(resp.status_code, 202)

    def _live_pexip_class(self):
        # A class placed by Pexip dial-out (#338): the leg has a participant
        # id and no codec CallId.
        codec = ScriptedCodec()
        codec.set("Room A")
        codec.set("Room B")
        pexip = FakePexip(sees_participants=True)
        self.service.orchestrator.codec = codec
        self.service.orchestrator.pexip = pexip
        for dev in self.service.config.devices:
            dev.auto_answer = True      # eligible for Pexip dial-out
        sid = self.service.orchestrator.connect_now(
            ["Room A", "Room B"], "12345@example.org", background=False,
            dial_direction="pexip")
        occ_id = self._class_now(session_id=sid)
        return codec, pexip, sid, occ_id

    def test_redial_via_codec_switches_a_pexip_leg_for_the_rest_of_class(self):
        codec, pexip, sid, _ = self._live_pexip_class()
        self.assertEqual(codec.dialed, [])
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/redial",
                          json={"direction": "codec"})
        self.assertEqual(resp.status_code, 202)
        # The Pexip participant was hung up, the codec dialled in, and the
        # leg now records the direction it will keep using.
        self.assertIn("pex-dialout-1", pexip.participant_disconnects)
        self.assertEqual(codec.dialed, [("Room A", "12345@example.org")])
        legs = {leg["device_name"]: leg for leg in self.service.db.calls.session_legs(sid)}
        self.assertEqual(legs["Room A"]["dial_direction"], "codec")
        self.assertEqual(legs["Room A"]["state"], LEG_CONNECTED)
        self.assertEqual(legs["Room B"]["dial_direction"], "pexip")
        board = self.client.get("/api/board").get_json()
        room_a = next(leg for c in board["classes"] for leg in c["legs"]
                      if leg["device_name"] == "Room A")
        self.assertEqual(room_a["dial_direction"], "codec")

    def test_redial_without_a_body_keeps_the_direction(self):
        codec, pexip, sid, _ = self._live_pexip_class()
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/redial")
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(codec.dialed, [])
        self.assertEqual(len(pexip.dialouts), 3)     # two at the bell, one now
        legs = {leg["device_name"]: leg for leg in self.service.db.calls.session_legs(sid)}
        self.assertEqual(legs["Room A"]["dial_direction"], "pexip")

    def test_redial_with_an_unknown_direction_is_400(self):
        _, sid, _ = self._live_class()
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/redial",
                          json={"direction": "sideways"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("direction must be one of",
                      resp.get_json()["description"])

    def test_redial_via_pexip_on_a_direct_external_class_is_refused(self):
        codec = ScriptedCodec()
        codec.set("Room A")
        codec.set("Room B")
        self.service.orchestrator.codec = codec
        self.service.orchestrator.pexip = FakePexip(sees_participants=True)
        sid = self.service.orchestrator.connect_now(
            ["Room A", "Room B"], "123456789@zoomcrc.com",
            destination_kind=KIND_EXTERNAL, background=False)
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/redial",
                          json={"direction": "pexip"})
        # ValueError -> 404, the same mapping every per-leg button uses.
        self.assertEqual(resp.status_code, 404)
        self.assertIn("external bridge", resp.get_json()["description"])
        legs = {leg["device_name"]: leg for leg in self.service.db.calls.session_legs(sid)}
        self.assertEqual(legs["Room A"]["dial_direction"], "codec")

    def test_disconnect_one_room_returns_202(self):
        _, sid, _ = self._live_class()
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/disconnect")
        self.assertEqual(resp.status_code, 202)

    def test_leg_actions_need_a_token(self):
        _, sid, _ = self._live_class()
        for action in ("redial", "disconnect", "dialout"):
            self.assertEqual(
                self._post(f"/api/sessions/{sid}/legs/Room%20A/{action}",
                           token=None).status_code, 403)

    def test_unknown_room_is_404(self):
        _, sid, _ = self._live_class()
        resp = self._post(f"/api/sessions/{sid}/legs/Nowhere/disconnect")
        self.assertEqual(resp.status_code, 404)

    def test_dialout_without_pexip_is_400(self):
        _, sid, _ = self._live_class()
        resp = self._post(f"/api/sessions/{sid}/legs/Room%20A/dialout")
        self.assertEqual(resp.status_code, 404)   # ValueError -> addressing
        self.assertIn("Pexip", resp.get_json()["description"])


class RefusingCodec(ScriptedCodec):
    """A codec that dials fine and then will not hang up — the failure that
    leaves a live camera and microphone in a classroom."""

    def disconnect_call(self, device, call_id=None):
        self.disconnected.append((device.name, call_id))
        raise OSError("timed out")


class EndClassOutcomeTests(BoardActionTests):
    """The manual End Class button never received three of the July audit's
    fixes, and nothing in the suite noticed (#47).

    `test_end_class_disconnects_everything` above starts from `active` and
    asserts `completed`, so it passes while pinning none of this. These are
    the cases that fail today; #47 makes them pass.
    """

    def setUp(self):
        super().setUp()
        self.alerts = []
        self.service.alerter.notify = lambda title, msg: self.alerts.append(
            (title, msg))

    def _events(self, name):
        return [kind for _, kind, _, _, _ in self.service.db.fleet.device_events(name)]

    def test_a_codec_that_refuses_to_hang_up_is_reported(self):
        # api_end_class calls disconnect(), which defaults to background=True
        # and answers 202 before any codec is touched — so the hangup failure
        # produces no teardown_failed event and no reported failure, while
        # the class is recorded completed and nothing will ever retry.
        codec, sid, occ_id = self._live_class()
        self.service.orchestrator.codec = RefusingCodec()
        self.service.orchestrator.codec.behavior = codec.behavior
        self.service.orchestrator.codec.in_call = codec.in_call.copy()
        self.service.orchestrator.codec.dialed = codec.dialed.copy()

        resp = self._post(f"/api/board/occurrences/{occ_id}/end")

        self.assertIn("teardown_failed", self._events("Room A"))
        self.assertEqual(resp.status_code, 207)
        body = resp.get_json()
        self.assertFalse(body["ok"])
        self.assertEqual({f["device_name"] for f in body["failures"]},
                         {"Room A", "Room B"})
        self.assertIn("timed out", body["failures"][0]["error"])
        # Escalated, not just returned: the same alert the scheduler raises.
        self.assertIn("Auto-Disconnect Failed", [t for t, _ in self.alerts])

    def test_ending_a_degraded_class_keeps_it_degraded(self):
        # api_end_class writes "completed" unconditionally, destroying the
        # clean-rate vs success-rate distinction the reporting spec exists
        # for. The scheduler's own teardown has preserved this since F2.
        codec, sid, occ_id = self._live_class()
        self.service.db.schedule.update_occurrence_status(occ_id, "degraded",
                                                          session_id=sid)

        self._post(f"/api/board/occurrences/{occ_id}/end")

        self.assertEqual(
            self.service.db.calls.occurrence_detail(occ_id)["status"], "degraded")

    def test_after_a_restart_the_dialled_destination_is_the_one_ended(self):
        # With no live session, api_end_class force-disconnects against
        # occ["vmr_alias"] from the *current* series row. Edit the series
        # while the class is on air and it ends a conference the class never
        # used, leaving the real one up.
        codec, sid, occ_id = self._live_class()
        pexip = FakePexip()
        self.service.orchestrator.pexip = pexip
        # A scheduled class's call log carries the occurrence it ran for;
        # _live_class dials it directly, so link them the way the scheduler
        # would.
        self.service.db.conn.execute(
            "UPDATE call_sessions SET occurrence_id = ? WHERE id = ?",
            (occ_id, sid))
        # The session dies with the process; the codecs do not hang up with it.
        self.service.orchestrator = restart_orchestrator(self.service.orchestrator)
        self.service.db.conn.execute(
            "UPDATE series SET vmr_alias = ?", ("99999@example.org",))
        self.service.db.conn.commit()

        self._post(f"/api/board/occurrences/{occ_id}/end")

        # Persisted teardown targets owned calls, never a whole conference
        # which a later class may already be using.
        self.assertEqual(pexip.conference_disconnects, [])
        detail = self.service.db.calls.occurrence_detail(occ_id)
        self.assertEqual(detail["session"]["destination"], "12345@example.org")
        self.assertEqual(detail["session"]["state"], "disconnected")

    def test_a_failed_class_can_still_be_ended(self):
        # #60: a class marked failed may still hold connected legs — the
        # dial that "failed" can have got one room in. The board's button is
        # the only way to hang that room up, and it used to answer 409.
        _, sid, occ_id = self._live_class()
        self.service.db.schedule.update_occurrence_status(occ_id, "failed",
                                                          session_id=sid)
        resp = self._post(f"/api/board/occurrences/{occ_id}/end")
        self.assertEqual(resp.status_code, 200)
        # Both rooms recovered before the next scheduler tick. End class
        # keeps this as a successful class with trouble, not a clean one.
        self.assertEqual(
            self.service.db.calls.occurrence_detail(occ_id)["status"], "degraded")

    def _ended_at_the_bell(self, status):
        """A live class the scheduler's own tick then ends at the bell (#403).

        Returns the codec, the fake Pexip and the occurrence id, with Room A
        already dialled into the next period's class and both fakes' records
        cleared, so anything they hold afterwards came from the board.
        """
        codec, sid, occ_id = self._live_class()
        pexip = FakePexip()
        self.service.orchestrator.pexip = pexip
        # _start_occurrence links the call log to the occurrence; _live_class
        # dials directly, so link them the way the scheduler would.
        self.service.db.conn.execute(
            "UPDATE call_sessions SET occurrence_id = ? WHERE id = ?",
            (occ_id, sid))
        self.service.db.conn.commit()
        self.service.db.schedule.update_occurrence_status(occ_id, status, session_id=sid)

        # The tick's first phase, five seconds past _class_now's end. Not
        # tick() itself: that also materializes and writes reports off the
        # series' real dates, none of which this is about.
        at = now_utc() + timedelta(minutes=55, seconds=5)
        tz = get_zone(self.service.config.timezone)
        sched = SchedulerThread(self.service.db, self.service.orchestrator,
                                lambda m: None, now_fn=local_clock(lambda: at),
                                timezone_name=self.service.config.timezone)
        sched._check_occurrences(at, at.astimezone(tz))
        detail = self.service.db.calls.occurrence_detail(occ_id)
        self.assertIsNotNone(detail["ended_at"])
        self.assertFalse(self.service.orchestrator.has_session(sid))

        self.next_sid = self.service.orchestrator.connect_now(
            ["Room A"], "67890@example.org", background=False)
        codec.disconnected.clear()
        pexip.conference_disconnects.clear()
        return codec, pexip, occ_id

    def _assert_a_late_end_is_refused(self, status):
        # #403: a degraded or failed class keeps that status through
        # teardown, so the status gate alone let a stale card's End through.
        # Its session is gone by then, and the force_disconnect it fell into
        # sent DisconnectAll to rooms that had moved on to the next class.
        codec, pexip, occ_id = self._ended_at_the_bell(status)
        resp = self._post(f"/api/board/occurrences/{occ_id}/end")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("already ended", resp.get_json()["description"])
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.conference_disconnects, [])
        self.assertTrue(self.service.orchestrator.has_session(self.next_sid))

    def test_a_degraded_class_the_scheduler_ended_cannot_be_ended_again(self):
        self._assert_a_late_end_is_refused("degraded")

    def test_a_failed_class_the_scheduler_ended_cannot_be_ended_again(self):
        self._assert_a_late_end_is_refused("failed")

    def test_an_active_class_the_scheduler_ended_was_already_refused(self):
        # The guard for the case that never needed #403: 'active' becomes
        # 'completed' at teardown and the status gate turns it away.
        codec, pexip, occ_id = self._ended_at_the_bell("active")
        resp = self._post(f"/api/board/occurrences/{occ_id}/end")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("completed, not running", resp.get_json()["description"])
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(pexip.conference_disconnects, [])

    def test_class_board_legs_include_history(self):
        self._live_class()
        resp = self.client.get("/api/board")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("classes", data)
        self.assertTrue(len(data["classes"]) > 0)
        leg = data["classes"][0]["legs"][0]
        self.assertIn("history", leg)
        hist = leg["history"]
        self.assertIn("attempts", hist)
        self.assertIn("failed", hist)
        self.assertIn("trend", hist)


if __name__ == "__main__":
    unittest.main()
