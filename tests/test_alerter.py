"""Alerter.maybe_alert_transition (F5): no test file covered this function
before — it only ever paged on OK->DOWN, missing every other path status.py
can reach DOWN from (WARN, IN_CALL, PAUSED)."""

import unittest

from sentinel.alerter import Alerter
from sentinel.config import DeviceConfig
from sentinel.constants import (
    FETCH_FAILED_REASON,
    FLAP_REASON,
    SEV_WARNING,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_PAUSED,
    STATUS_WARN,
)
from sentinel.alerter import ALERT_RERAISE_MIN
from sentinel.stacked import (STACKED_ELSEWHERE, STACKED_NOT_IN_CLASS,
                              STACKED_SEVERITY)

from fixtures import make_config


def make_device(**overrides):
    overrides.setdefault("name", "Room A")
    overrides.setdefault("school", "Brookside")
    overrides.setdefault("ip", "10.0.0.1")
    return DeviceConfig(**overrides)


class AlerterTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config(devices=[make_device()])
        # Deterministic regardless of wall-clock time at test run —
        # the school-hours gate itself is covered by test_config.py.
        self.config.in_school_hours = lambda *a, **kw: True
        self.alerter = Alerter(self.config, lambda m: None)

    def _notified(self):
        return [t for t, _ in self._alerts]

    def notify(self, *args, **kwargs):
        self._alerts.append(args)

    def _wire_capture(self):
        self._alerts = []
        self.alerter.notify = self.notify


class DownTransitionTests(AlerterTests):
    def setUp(self):
        super().setUp()
        self._wire_capture()

    def test_ok_to_down_alerts(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        self.assertEqual(self._notified(), ["Device DOWN"])

    def test_warn_to_down_alerts(self):
        # A codec that is unregistered, flapping, or slow sits in WARN —
        # per the walkthrough this is the normal state for this fleet, so
        # the rooms most likely to fail were exactly the ones whose death
        # went unreported.
        self.alerter.maybe_alert_transition(make_device(), STATUS_WARN, STATUS_DOWN, None)
        self.assertEqual(self._notified(), ["Device DOWN"])

    def test_in_call_to_down_alerts(self):
        # A room dropping off the network mid-class.
        self.alerter.maybe_alert_transition(make_device(), STATUS_IN_CALL, STATUS_DOWN, None)
        self.assertEqual(self._notified(), ["Device DOWN"])

    def test_paused_to_down_alerts(self):
        # DeviceState.status defaults to PAUSED before the first poll, so
        # any codec already dead when the service starts never alerted.
        self.alerter.maybe_alert_transition(make_device(), STATUS_PAUSED, STATUS_DOWN, None)
        self.assertEqual(self._notified(), ["Device DOWN"])

    def test_down_to_down_does_not_double_alert(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_DOWN, STATUS_DOWN, None)
        self.assertEqual(self._notified(), [])

    def test_unregistered_still_alerts(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_WARN,
                                            "unregistered")
        self.assertEqual(self._notified(), ["Unregistered"])

    def test_failed_status_fetch_alerts(self):
        # #331: without a branch of its own the new WARN reason falls
        # through every case here and pages nobody — the same blind spot
        # one status along from the one being fixed.
        self.alerter.maybe_alert_transition(
            make_device(), STATUS_OK, STATUS_WARN,
            f"{FETCH_FAILED_REASON}: https: SSLError: handshake failure")
        self.assertEqual(self._notified(), ["Codec Not Reporting"])

    def test_failed_status_fetch_message_carries_the_transport_error(self):
        self.alerter.maybe_alert_transition(
            make_device(), STATUS_OK, STATUS_WARN,
            f"{FETCH_FAILED_REASON}: https: SSLError: "
            "SSLV3_ALERT_HANDSHAKE_FAILURE")
        (_title, message), = self._alerts
        # Whoever reads the panel needs the reason it cannot collect, not
        # just that it cannot.
        self.assertIn("SSLV3_ALERT_HANDSHAKE_FAILURE", message)

    def test_non_unregistered_warn_does_not_alert(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_WARN,
                                            "slow response")
        self.assertEqual(self._notified(), [])

    def test_error_level_codec_diagnostic_alerts_as_warning(self):
        self.alerter.maybe_alert_transition(
            make_device(), STATUS_OK, STATUS_WARN,
            "codec diagnostics: Error - ProvisioningStatus: failed",
            diagnostic_level="Error")
        self.assertEqual(self._notified(), ["Codec Diagnostic Error"])

    def test_warning_level_codec_diagnostic_does_not_alert(self):
        self.alerter.maybe_alert_transition(
            make_device(), STATUS_OK, STATUS_WARN,
            "codec diagnostics: Warning - NTP: late",
            diagnostic_level="Warning")
        self.assertEqual(self._notified(), [])


class OutsideSchoolHoursTests(AlerterTests):
    def setUp(self):
        super().setUp()
        self.config.in_school_hours = lambda *a, **kw: False
        self._wire_capture()

    def test_nothing_alerts_outside_school_hours(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        self.assertEqual(self._notified(), [])


class DurableAlertTests(unittest.TestCase):
    """notify() writes the alerts table that feeds the dashboard panel,
    and recovery transitions auto-resolve device-scoped rows (in-app
    alerting spec §3)."""

    def setUp(self):
        from pathlib import Path
        from sentinel.db import DB
        self.db = DB(Path(":memory:"))
        self.log_lines = []
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.alerter = Alerter(self.config, self.log_lines.append, db=self.db)

    def tearDown(self):
        self.db.close()

    def test_notify_writes_ring_line_and_alert_row(self):
        self.alerter.notify("Call Failed", "Room A failed to dial Class 1",
                            severity="critical", device_name="Room A",
                            occurrence_id=3)
        rows = self.db.alerts.active_alerts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["severity"], "critical")
        self.assertEqual(rows[0]["device_name"], "Room A")
        self.assertEqual(rows[0]["occurrence_id"], 3)

    def test_notify_defaults_to_unscoped_warning(self):
        # Every alert_fn emitter (teardown, materialize, imports) calls with
        # two positional args; those must keep working unchanged.
        self.alerter.notify("VMR Provisioning Failed", "boom")
        row = self.db.alerts.active_alerts()[0]
        self.assertEqual(row["severity"], "warning")
        self.assertIsNone(row["device_name"])
        self.assertIsNone(row["occurrence_id"])

    def test_down_transition_writes_critical_device_scoped_row(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        row = self.db.alerts.active_alerts()[0]
        self.assertEqual((row["title"], row["severity"], row["device_name"]),
                         ("Device DOWN", "critical", "Room A"))

    def test_unregistered_writes_warning_device_scoped_row(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_WARN,
                                            "unregistered")
        row = self.db.alerts.active_alerts()[0]
        self.assertEqual((row["title"], row["severity"], row["device_name"]),
                         ("Unregistered", "warning", "Room A"))

    def test_codec_diagnostic_error_writes_warning_device_scoped_row(self):
        self.alerter.maybe_alert_transition(
            make_device(), STATUS_OK, STATUS_WARN,
            "codec diagnostics: Error - ProvisioningStatus: failed",
            diagnostic_level="Error")
        row = self.db.alerts.active_alerts()[0]
        self.assertEqual((row["title"], row["severity"], row["device_name"]),
                         ("Codec Diagnostic Error", "warning", "Room A"))

    def test_recovery_auto_resolves_device_alerts(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        self.alerter.maybe_alert_transition(make_device(), STATUS_DOWN, STATUS_OK, None)
        self.assertEqual(self.db.alerts.active_alerts(), [])
        resolved = self.db.alerts.recent_resolved_alerts()
        self.assertEqual(resolved[0]["resolved_how"], "recovered")

    def test_recovery_to_in_call_also_resolves(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        self.alerter.maybe_alert_transition(make_device(), STATUS_DOWN, STATUS_IN_CALL, None)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_transition_to_warn_does_not_resolve(self):
        # DOWN -> WARN is not a recovery: the codec answered once but is
        # not healthy, and clearing the panel would hide a live problem.
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        self.alerter.maybe_alert_transition(make_device(), STATUS_DOWN, STATUS_WARN,
                                            "slow response")
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_resolve_is_not_school_hours_gated(self):
        # A codec coming back at 07:00 must clear the panel before anyone
        # arrives, even though going down at 07:00 would not page.
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK, STATUS_DOWN, None)
        self.config.in_school_hours = lambda *a, **kw: False
        self.alerter.maybe_alert_transition(make_device(), STATUS_DOWN, STATUS_OK, None)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    # -- #392 stacked-call alerts are not the room's health (#439) --------

    def _stacked(self, occurrence_id=29):
        """One open alert per #392 title on Room A, as the monitor pass,
        the bell guard and the poller raise them."""
        for title, severity in STACKED_SEVERITY.items():
            self.alerter.notify(
                title, f"Room A: {title}", severity=severity,
                device_name="Room A",
                occurrence_id=(None if title == STACKED_NOT_IN_CLASS
                               else occurrence_id))

    def _open_titles(self):
        return sorted(a["title"] for a in self.db.alerts.active_alerts())

    def test_a_stacked_alert_survives_a_down_to_in_call_transition(self):
        # The room dropped off the poller mid-class and came back still in
        # the class and its P2P call: coming back says nothing about that.
        self.alerter.maybe_alert_transition(make_device(), STATUS_IN_CALL,
                                            STATUS_DOWN, None)
        self._stacked()
        self.alerter.maybe_alert_transition(make_device(), STATUS_DOWN,
                                            STATUS_IN_CALL, None)
        self.assertEqual(self._open_titles(), sorted(STACKED_SEVERITY))
        [resolved] = self.db.alerts.recent_resolved_alerts()
        self.assertEqual((resolved["title"], resolved["resolved_how"]),
                         ("Device DOWN", "recovered"))

    def test_a_stacked_alert_survives_a_warn_to_ok_transition(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_WARN, "unregistered")
        self._stacked()
        self.alerter.maybe_alert_transition(make_device(), STATUS_WARN,
                                            STATUS_OK, None)
        self.assertEqual(self._open_titles(), sorted(STACKED_SEVERITY))

    def test_resolve_titled_closes_only_that_room_title_and_class(self):
        self._stacked()
        self.alerter.notify(STACKED_ELSEWHERE, "Room A: next class",
                            device_name="Room A", occurrence_id=30)
        self.alerter.notify(STACKED_ELSEWHERE, "Room B: elsewhere",
                            device_name="Room B", occurrence_id=29)
        self.alerter.notify("Device DOWN", "Room A down",
                            device_name="Room A")

        n = self.alerter.resolve_titled("Room A", (STACKED_ELSEWHERE,),
                                        occurrence_id=29,
                                        why="no longer flagged")

        self.assertEqual(n, 1)
        [row] = self.db.alerts.recent_resolved_alerts()
        self.assertEqual((row["title"], row["device_name"],
                          row["occurrence_id"], row["resolved_how"]),
                         (STACKED_ELSEWHERE, "Room A", 29, "recovered"))
        # None is outside any class: the poller's notice, not a class's.
        self.assertEqual(self.alerter.resolve_titled(
            "Room A", (STACKED_NOT_IN_CLASS,)), 1)
        self.assertEqual(self.alerter.resolve_titled(
            "Room A", (STACKED_NOT_IN_CLASS,)), 0)
        self.assertEqual(len(self.db.alerts.active_alerts()),
                         len(STACKED_SEVERITY) + 3 - 2)


class ReRaiseTests(unittest.TestCase):
    """Alerter.maybe_reraise (#281 Stage 2): an ack is a snooze, not a
    delete. A device still failing past the cooldown gets one alert
    re-raised, during school hours only.

    Time is controlled by inserting alert rows with backdated ts /
    resolved_at through the real store helpers — the clock is never
    mocked (same approach as test_status_engine._transition)."""

    def setUp(self):
        from pathlib import Path

        from sentinel.db import DB
        self.db = DB(Path(":memory:"))
        self.log_lines = []
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.alerter = Alerter(self.config, self.log_lines.append, db=self.db)

    def tearDown(self):
        self.db.close()

    def _resolved_alert(self, minutes_ago, how="ack", device="Room A",
                        title="Device DOWN", severity="critical"):
        """An alert raised and resolved `minutes_ago` ago."""
        from datetime import datetime, timedelta
        then = datetime.now() - timedelta(minutes=minutes_ago)
        alert_id = self.db.alerts.insert_alert(then.isoformat(), severity, title,
                                               f"{device} went down",
                                               device_name=device)
        self.db.alerts.resolve_alerts([alert_id], how=how, ts=then.isoformat())
        return alert_id

    def test_acked_past_cooldown_reraises_exactly_one_open_alert(self):
        self._resolved_alert(90)
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        rows = self.db.alerts.active_alerts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Device still failing")
        self.assertEqual(rows[0]["severity"], "critical")
        self.assertEqual(rows[0]["device_name"], "Room A")

    def test_acked_within_cooldown_does_not_reraise(self):
        self._resolved_alert(30)
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_cooldown_counts_from_the_ack_not_the_original_alert(self):
        # Raised 3h ago, acked 5 min ago: the ack is the snooze, so the
        # clock restarted with it.
        from datetime import datetime, timedelta
        raised = datetime.now() - timedelta(minutes=180)
        acked = datetime.now() - timedelta(minutes=5)
        alert_id = self.db.alerts.insert_alert(raised.isoformat(), "critical",
                                               "Device DOWN", "Room A went down",
                                               device_name="Room A")
        self.db.alerts.resolve_alerts([alert_id], how="ack", ts=acked.isoformat())
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_open_alert_is_never_stacked_on(self):
        # One open alert per device is the invariant: a re-raise on top of
        # an alert nobody has acted on yet would just duplicate it.
        from datetime import datetime
        self.db.alerts.insert_alert(datetime.now().isoformat(), "critical",
                                    "Device DOWN", "Room A went down",
                                    device_name="Room A")
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_recovered_alert_does_not_reraise(self):
        # 'recovered' means the device came back; if it breaks again that
        # is a transition and the normal path owns it.
        self._resolved_alert(90, how="recovered")
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_reraise_is_school_hours_gated(self):
        # A room down all week should not page at 04:00.
        self._resolved_alert(90)
        self.config.in_school_hours = lambda *a, **kw: False
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_ok_device_with_old_acked_alert_does_not_reraise(self):
        self._resolved_alert(90)
        self.alerter.maybe_reraise(make_device(), STATUS_OK)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_never_alerted_device_does_not_reraise(self):
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_reraise_of_a_warn_device_is_a_warning(self):
        self._resolved_alert(90, title="Unregistered", severity="warning")
        self.alerter.maybe_reraise(make_device(), STATUS_WARN)
        rows = self.db.alerts.active_alerts()
        self.assertEqual((rows[0]["title"], rows[0]["severity"]),
                         ("Device still failing", "warning"))

    def test_recovery_then_new_break_alerts_once_through_the_transition(self):
        # The double-alert guard: a device that recovered and broke again
        # alerts via maybe_alert_transition, and the re-raise path must not
        # also fire for the same poll.
        self._resolved_alert(90, how="recovered")
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_DOWN, None)
        self.alerter.maybe_reraise(make_device(), STATUS_DOWN)
        rows = self.db.alerts.active_alerts()
        self.assertEqual([r["title"] for r in rows], ["Device DOWN"])


class FlapAlertTests(AlerterTests):
    """#283: a room the flap detector has flagged pages once, on the
    OK->WARN transition that carries the flag — WARN->WARN (the hysteresis
    holding the flag) must not re-page, and the alert is device-scoped so
    a stable room clears it like any other."""

    def setUp(self):
        super().setUp()
        self._wire_capture()

    def test_flapping_warn_transition_alerts(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_WARN, FLAP_REASON)
        self.assertEqual(self._notified(), ["Flapping"])

    def test_warn_to_warn_does_not_double_alert(self):
        # The flag is held by hysteresis for FLAP_CLEAR_QUIET_MIN, so the
        # room sits in WARN producing no further transitions to alert on —
        # and a WARN->WARN "transition" must not page either.
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_WARN, FLAP_REASON)
        self.alerter.maybe_alert_transition(make_device(), STATUS_WARN,
                                            STATUS_WARN, FLAP_REASON)
        self.assertEqual(self._notified(), ["Flapping"])

    def test_no_flap_alert_outside_school_hours(self):
        self.config.in_school_hours = lambda *a, **kw: False
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_WARN, FLAP_REASON)
        self.assertEqual(self._notified(), [])


class FlapReRaiseTests(unittest.TestCase):
    """The cross-issue guarantee #283 asked for and #281 supplied: a
    flapping room that is acked does not go quiet forever.

    #283 called this out directly — the flag is raised once and held by
    hysteresis, so there is exactly one transition to alert on, "and if it
    is acked the room goes quiet again — the same shape as #281". This was
    deferred while the re-raise lived on an unmerged branch; #281 has
    landed, so the guarantee is testable and pinned here."""

    def setUp(self):
        from pathlib import Path

        from sentinel.db import DB
        self.db = DB(Path(":memory:"))
        self.log_lines = []
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.alerter = Alerter(self.config, self.log_lines.append, db=self.db)

    def tearDown(self):
        self.db.close()

    def test_acked_flap_alert_reraises_once_past_the_cooldown(self):
        from datetime import datetime, timedelta
        device = make_device()
        # The room flaps and pages, exactly once.
        self.alerter.maybe_alert_transition(device, STATUS_OK, STATUS_WARN,
                                            FLAP_REASON)
        raised = self.db.alerts.active_alerts()
        self.assertEqual([a["title"] for a in raised], ["Flapping"])
        # Someone clears the panel. Before #281 that was the end of it.
        acked_at = (datetime.now() - timedelta(minutes=ALERT_RERAISE_MIN + 1))
        self.db.alerts.resolve_alerts([raised[0]["id"]], how="ack",
                                      ts=acked_at.isoformat())
        self.assertEqual(self.db.alerts.active_alerts(), [])
        # An hour on, the room is still flagged: it comes back, as a
        # warning — a flapping room is usually usable between drops.
        self.alerter.maybe_reraise(device, STATUS_WARN)
        rows = self.db.alerts.active_alerts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Device still failing")
        self.assertEqual(rows[0]["severity"], SEV_WARNING)
        self.assertEqual(rows[0]["device_name"], device.name)

    def test_a_room_that_stabilises_is_not_reraised(self):
        from datetime import datetime, timedelta
        device = make_device()
        self.alerter.maybe_alert_transition(device, STATUS_OK, STATUS_WARN,
                                            FLAP_REASON)
        acked_at = (datetime.now() - timedelta(minutes=ALERT_RERAISE_MIN + 1))
        self.db.alerts.resolve_alerts([self.db.alerts.active_alerts()[0]["id"]], how="ack",
                                      ts=acked_at.isoformat())
        # Recovered: OK is not a failing state, so nothing re-raises.
        self.alerter.maybe_reraise(device, STATUS_OK)
        self.assertEqual(self.db.alerts.active_alerts(), [])


class FlapDurableAlertTests(unittest.TestCase):
    """The flap alert as a durable row: warning severity, device-scoped,
    auto-resolved when the room stabilises (mirror of DurableAlertTests)."""

    def setUp(self):
        from pathlib import Path

        from sentinel.db import DB
        self.db = DB(Path(":memory:"))
        self.log_lines = []
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.alerter = Alerter(self.config, self.log_lines.append, db=self.db)

    def tearDown(self):
        self.db.close()

    def test_flap_alert_row_is_warning_and_device_scoped(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_WARN, FLAP_REASON)
        row = self.db.alerts.active_alerts()[0]
        self.assertEqual((row["title"], row["severity"], row["device_name"]),
                         ("Flapping", "warning", "Room A"))

    def test_recovery_auto_resolves_the_flap_alert(self):
        self.alerter.maybe_alert_transition(make_device(), STATUS_OK,
                                            STATUS_WARN, FLAP_REASON)
        self.alerter.maybe_alert_transition(make_device(), STATUS_WARN,
                                            STATUS_OK, None)
        self.assertEqual(self.db.alerts.active_alerts(), [])
        self.assertEqual(self.db.alerts.recent_resolved_alerts()[0]["resolved_how"],
                         "recovered")


class FlapPrecedenceTests(unittest.TestCase):
    """Precedence (#283): status.py assigns flapping only when nothing
    else claimed the warn reason, so a room that is flapping *and*
    unregistered pages as unregistered — the more specific fault wins and
    flapping is undercounted by design. Locked in here so a change to that
    answer has to be a decision."""

    def setUp(self):
        from pathlib import Path

        from sentinel.db import DB
        from sentinel.status import StatusEngine
        self.db = DB(Path(":memory:"))
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.engine = StatusEngine(self.config, self.db)
        self.log_lines = []
        self.alerter = Alerter(self.config, self.log_lines.append, db=self.db)

    def tearDown(self):
        self.db.close()

    def _unregistered_parsed(self):
        return {"model": "SX80", "sw_version": "ce9.15", "uptime_sec": 100,
                "calls": [], "sip_registered": False, "h323_registered": None,
                "diagnostics_warning": False}

    def test_flapping_and_unregistered_raises_one_unregistered_alert(self):
        from datetime import datetime

        from sentinel.status import PollResult
        # Three qualifying deaths inside the window: the device is flagged.
        for _ in range(3):
            self.db.fleet.record_event("Room A", datetime.now().isoformat(),
                                       "transition", "OK", "DOWN")
        result = PollResult(device=self.config.devices[0], reachable=True,
                            latency_ms=80, parsed=self._unregistered_parsed())
        new_status, warn_reason, _, _, prev = self.engine.apply(
            self.config.devices[0], result)
        self.assertEqual((prev, new_status), ("PAUSED", "WARN"))
        self.assertEqual(warn_reason, "unregistered")
        self.alerter.maybe_alert_transition(self.config.devices[0], prev,
                                            new_status, warn_reason)
        rows = self.db.alerts.active_alerts()
        self.assertEqual([r["title"] for r in rows], ["Unregistered"])


class FlapBootSequenceTests(unittest.TestCase):
    """The cross-issue regression test (#283 test 6): a codec boot sequence
    — DOWN -> OK, the transient NTPStatus warn/clear every freshly-booted
    CE endpoint writes, WARN -> OK — must compose #280's fix with the new
    flap alert: no flap alert, and no re-flag, ever reaches the pager
    during a maintenance window."""

    def setUp(self):
        from pathlib import Path

        from sentinel.db import DB
        from sentinel.status import StatusEngine
        self.db = DB(Path(":memory:"))
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.engine = StatusEngine(self.config, self.db)
        self.log_lines = []
        self.alerter = Alerter(self.config, self.log_lines.append, db=self.db)
        self.dev = self.config.devices[0]

    def tearDown(self):
        self.db.close()

    def _parsed(self, **overrides):
        parsed = {"model": "SX80", "sw_version": "ce9.15", "uptime_sec": 100,
                  "calls": [], "sip_registered": True, "h323_registered": None,
                  "diagnostics_warning": False}
        parsed.update(overrides)
        return parsed

    def _ntp_parsed(self):
        return self._parsed(
            diagnostics_warning=True,
            diagnostics_messages=[{
                "level": "Warning", "type": "NTPStatus",
                "description": "Connection to NTP server not yet established.",
            }])

    def _poll(self, parsed, reachable=True):
        """One poll cycle: classify + record through the real engine, then
        alert through the real alerter — the full process_result chain
        minus the service."""
        from sentinel.status import PollResult
        result = PollResult(device=self.dev, reachable=reachable,
                            latency_ms=80, parsed=parsed)
        new_status, warn_reason, _, transitioned, prev = \
            self.engine.apply(self.dev, result)
        if transitioned:
            from sentinel.status import highest_actionable_diagnostic_level
            self.alerter.maybe_alert_transition(
                self.dev, prev, new_status, warn_reason,
                diagnostic_level=highest_actionable_diagnostic_level(parsed or {}))
        return new_status

    def test_boot_sequence_raises_no_flap_alert(self):
        # The codec was already dark when the window opens; what follows
        # is one event (its recovery) plus the transient diagnostic pair.
        self.engine.states[self.dev.name].status = "DOWN"
        self.assertEqual(self._poll(self._parsed()), "OK")          # DOWN -> OK
        self.assertEqual(self._poll(self._ntp_parsed()), "WARN")    # boot diagnostic
        self.assertEqual(self._poll(self._parsed()), "OK")          # it clears
        self.assertEqual(self._poll(self._parsed()), "OK")          # steady
        self.assertEqual(self.db.alerts.active_alerts(), [])


if __name__ == "__main__":
    unittest.main()


class MissedAlertTests(unittest.TestCase):
    """A room that fails outside school hours and stays failing gets its
    alert once school hours start (Hilltop camera, 2026-11-10 21:46: WARN
    all night and into the next class with no alert)."""

    def setUp(self):
        from datetime import datetime, timedelta
        from pathlib import Path
        from sentinel.db import DB
        self.db = DB(Path(":memory:"))
        self.config = make_config(devices=[make_device()])
        self.config.in_school_hours = lambda *a, **kw: True
        self.alerter = Alerter(self.config, lambda m: None, db=self.db)
        self.since = datetime.now() - timedelta(hours=10)
        self.camera = ("codec diagnostics: Error - CameraPairing: lost "
                       "connection with camera")

    def tearDown(self):
        self.db.close()

    def _missed(self, status=STATUS_WARN, reason=None, level="Error"):
        self.alerter.maybe_alert_missed(
            make_device(), status, reason or self.camera, self.since,
            diagnostic_level=level)

    def _titles(self):
        return [a["title"] for a in self.db.alerts.active_alerts()]

    def test_overnight_diagnostic_error_alerts_in_school_hours(self):
        self._missed()
        rows = self.db.alerts.active_alerts()
        self.assertEqual([r["title"] for r in rows], ["Codec Diagnostic Error"])
        self.assertIn("CameraPairing", rows[0]["message"])
        self.assertIn("failing since " + self.since.strftime("%Y-%m-%d %H:%M"),
                      rows[0]["message"])

    def test_overnight_down_alerts_critical(self):
        self._missed(status=STATUS_DOWN, reason="timeout", level=None)
        row = self.db.alerts.active_alerts()[0]
        self.assertEqual((row["title"], row["severity"]),
                         ("Device DOWN", "critical"))

    def test_alerts_once_not_every_cycle(self):
        self._missed()
        self._missed()
        self.assertEqual(len(self._titles()), 1)

    def test_quiet_outside_school_hours(self):
        self.config.in_school_hours = lambda *a, **kw: False
        self._missed()
        self.assertEqual(self._titles(), [])

    def test_acked_alert_for_this_failure_is_left_to_reraise(self):
        self._missed()
        ids = [a["id"] for a in self.db.alerts.active_alerts()]
        self.db.alerts.resolve_alerts(ids)
        self._missed()
        self.assertEqual(self._titles(), [])

    def test_alert_from_an_earlier_failure_does_not_count(self):
        from datetime import timedelta
        self.alerter.notify("Device DOWN", "old", severity="critical",
                            device_name="Room A")
        ids = [a["id"] for a in self.db.alerts.active_alerts()]
        self.db.alerts.resolve_alerts(ids, how="recovered")
        self.since = self.since + timedelta(hours=20)  # failed after that alert
        self._missed()
        self.assertEqual(self._titles(), ["Codec Diagnostic Error"])

    def test_open_alert_keeps_it_quiet(self):
        self.alerter.notify("Device DOWN", "open", severity="critical",
                            device_name="Room A")
        self._missed()
        self.assertEqual(self._titles(), ["Device DOWN"])

    def test_non_alerting_warn_stays_quiet(self):
        self._missed(reason="slow response", level=None)
        self.assertEqual(self._titles(), [])

    def test_healthy_or_no_failure_time_is_quiet(self):
        self._missed(status=STATUS_OK)
        self.since = None
        self._missed()
        self.assertEqual(self._titles(), [])
