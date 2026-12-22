"""StatusEngine.classify / apply / resolve_far_end with an in-memory DB."""

import unittest
from pathlib import Path

from sentinel.constants import (
    FETCH_FAILED_REASON,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_PAUSED,
    STATUS_WARN,
)
from sentinel.db import DB
from sentinel.status import (PollResult, StatusEngine,
                             highest_actionable_diagnostic_level)

from fixtures import make_config, room, switch_device


class EngineTestCase(unittest.TestCase):
    """A StatusEngine over an in-memory DB; ``self.dev`` is the first
    room."""

    def setUp(self):
        self.config = make_config([
            room("Northview DL Room", "198.51.100.104", "Northview",
                 sip_uri="18101@example.org"),
            room("WDV Room 1", "198.51.100.105", "Woodview",
                 sip_uri="18102@example.org"),
            switch_device("Rack Switch", "198.51.100.121", "Network Core"),
        ])
        self.db = DB(Path(":memory:"))
        self.engine = StatusEngine(self.config, self.db)
        self.dev = self.config.devices[0]

    def tearDown(self):
        self.db.close()


class ClassifyTests(EngineTestCase):
    def _parsed(self, **overrides):
        parsed = {
            "model": "SX80", "sw_version": "ce9.15", "uptime_sec": 100,
            "calls": [], "sip_registered": True, "h323_registered": None,
            "diagnostics_warning": False,
        }
        parsed.update(overrides)
        return parsed

    def _warn_reason(self, **overrides):
        parsed = self._parsed(diagnostics_warning=True, **overrides)
        _, reason, _ = self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=True,
                                 latency_ms=50, parsed=parsed))
        return reason

    def test_diagnostics_reason_names_the_specific_message(self):
        reason = self._warn_reason(diagnostics_messages=[
            {"level": "Warning", "type": "NTP", "description": "NTP not synchronized"},
        ])
        self.assertEqual(reason, "codec diagnostics: Warning - NTP: NTP not synchronized")

    def test_diagnostics_reason_prefers_error_over_warning(self):
        reason = self._warn_reason(diagnostics_messages=[
            {"level": "Warning", "type": "NTP", "description": "NTP not synchronized"},
            {"level": "Error", "type": "CameraDetected", "description": "no camera connected"},
        ])
        self.assertTrue(reason.startswith("codec diagnostics: Error - CameraDetected: no camera connected"))

    LISTENPORT = {"level": "Warning", "type": "SIPListenPortAndOutboundMode",
                  "description": "SIP ListenPort should be On when not in "
                                 "Outbound mode in most configurations"}

    def test_the_listenport_diagnostic_alone_does_not_warn(self):
        """#238: this advises turning SIP ListenPort On, which silently stops
        Pexip dialling these rooms — acting on it took seven off the air
        (#167). It can never be satisfied, so it fired permanently on ten
        rooms and taught people to ignore the warning column."""
        status, reason, _call = self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=True, latency_ms=50,
                                 parsed=self._parsed(
                                     diagnostics_warning=True,
                                     diagnostics_messages=[self.LISTENPORT])))
        self.assertEqual(status, STATUS_OK)
        self.assertIsNone(reason)

    def test_a_real_diagnostic_alongside_it_still_warns_and_names_itself(self):
        status, reason, _call = self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=True, latency_ms=50,
                                 parsed=self._parsed(
                                     diagnostics_warning=True,
                                     diagnostics_messages=[
                                         self.LISTENPORT,
                                         {"level": "Error", "type": "CameraDetected",
                                          "description": "no camera connected"}])))
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("CameraDetected: no camera connected", reason)
        self.assertNotIn("SIPListenPortAndOutboundMode", reason)

    def test_highest_actionable_diagnostic_level_ignores_suppression(self):
        parsed = self._parsed(
            diagnostics_warning=True,
            diagnostics_messages=[
                {**self.LISTENPORT, "level": "Error"},
                {"level": "Warning", "type": "NTP",
                 "description": "NTP not synchronized"},
            ])
        self.assertEqual(highest_actionable_diagnostic_level(
            parsed, self.config.fleet_policy.suppressed_diagnostics), "Warning")
        # No fleet_policy: nothing is suppressed (#473).
        self.assertEqual(highest_actionable_diagnostic_level(parsed), "Error")

    def test_highest_actionable_diagnostic_level_prefers_error(self):
        parsed = self._parsed(
            diagnostics_warning=True,
            diagnostics_messages=[
                {"level": "Warning", "type": "NTP", "description": "late"},
                {"level": "Error", "type": "ProvisioningStatus",
                 "description": "Provisioning is in an error state."},
            ])
        self.assertEqual(highest_actionable_diagnostic_level(parsed), "Error")

    def test_the_suppressed_message_does_not_consume_the_display_budget(self):
        # MAX_DIAGNOSTICS_MESSAGES is 2, and a suppressed message used to eat
        # one of the slots — which is how Midland's HTTPFeedbackFailed stayed
        # hidden behind two other diagnostics (#239).
        reason = self._warn_reason(diagnostics_messages=[
            self.LISTENPORT,
            {"level": "Warning", "type": "A", "description": "first real"},
            {"level": "Warning", "type": "B", "description": "second real"},
        ])
        self.assertIn("A: first real", reason)
        self.assertIn("B: second real", reason)

    def test_an_unidentifiable_diagnostic_is_never_silenced(self):
        # A codec that reports a Level but no Type could be complaining about
        # anything; suppression matches on type and must not guess.
        reason = self._warn_reason(diagnostics_messages=[
            {"level": "Warning", "type": None, "description": None}])
        self.assertEqual(reason, "codec diagnostics warning")

    def test_suppression_matches_on_type_not_description_text(self):
        # Description wording varies by firmware; the type is the stable key.
        reason = self._warn_reason(diagnostics_messages=[
            {"level": "Warning", "type": "SomethingElse",
             "description": "SIP ListenPort should be On"}])
        self.assertIn("SomethingElse", reason)

    def test_diagnostics_reason_caps_message_count_and_length(self):
        reason = self._warn_reason(diagnostics_messages=[
            {"level": "Warning", "type": "T%d" % i, "description": "d" * 80}
            for i in range(5)
        ])
        self.assertLessEqual(len(reason), 160)
        self.assertEqual(reason.count(";"), 1)

    def test_diagnostics_reason_falls_back_when_no_detail(self):
        self.assertEqual(self._warn_reason(diagnostics_messages=[]),
                         "codec diagnostics warning")
        self.assertEqual(
            self._warn_reason(diagnostics_messages=[
                {"level": "Error", "type": None, "description": None}]),
            "codec diagnostics warning")
        # A parsed dict from an older caller that has no key at all.
        self.assertEqual(self._warn_reason(), "codec diagnostics warning")

    def test_unreachable_is_down(self):
        status, reason, call = self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=False))
        self.assertEqual(status, STATUS_DOWN)

    def test_a_room_that_is_not_monitored_reports_no_uptime_at_all(self):
        # #50: a monitor:false device is never contacted, so apply() records
        # no poll row for it. uptime_pct then returns None ("n/a") rather
        # than 0 %, which used to be indistinguishable from a room that was
        # genuinely dead all day.
        self.dev.monitor = False
        for _ in range(20):
            self.engine.apply(self.dev,
                              PollResult(device=self.dev, reachable=True))
        self.assertIsNone(self.db.fleet.uptime_pct(self.dev.name, 24))

    def test_auth_failed_is_warn(self):
        status, reason, _ = self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=True, auth_failed=True))
        self.assertEqual((status, reason), (STATUS_WARN, "auth failed"))

    def test_generic_device_stops_at_ok(self):
        generic = self.config.devices[2]
        status, _, _ = self.engine.classify(
            generic, PollResult(device=generic, reachable=True, latency_ms=0))
        self.assertEqual(status, STATUS_OK)

    def test_healthy_idle_is_ok(self):
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed())
        status, reason, call = self.engine.classify(self.dev, result)
        self.assertEqual((status, reason, call), (STATUS_OK, None, None))

    def test_in_call_resolves_far_end_to_device_name(self):
        calls = [{"remote": "18102@example.org", "duration": "60",
                  "direction": "Outgoing", "status": "Connected", "protocol": "Sip"}]
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed(calls=calls))
        status, _, call = self.engine.classify(self.dev, result)
        self.assertEqual(status, STATUS_IN_CALL)
        self.assertEqual(call["far_end"], "WDV Room 1")

    def test_disconnected_calls_are_ignored(self):
        calls = [{"remote": "x@y", "duration": "0", "direction": "Outgoing",
                  "status": "Disconnected", "protocol": "Sip"}]
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed(calls=calls))
        status, _, _ = self.engine.classify(self.dev, result)
        self.assertEqual(status, STATUS_OK)

    def test_unregistered_warns_only_when_no_other_registration(self):
        # SIP False + H323 None -> unregistered
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed(sip_registered=False))
        status, reason, _ = self.engine.classify(self.dev, result)
        self.assertEqual((status, reason), (STATUS_WARN, "unregistered"))
        # SIP False + H323 True -> still registered via H.323, no warn
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed(sip_registered=False, h323_registered=True))
        status, reason, _ = self.engine.classify(self.dev, result)
        self.assertEqual((status, reason), (STATUS_OK, None))

    def test_slow_response_warns(self):
        result = PollResult(device=self.dev, reachable=True, latency_ms=3500,
                            parsed=self._parsed())
        status, reason, _ = self.engine.classify(self.dev, result)
        self.assertEqual((status, reason), (STATUS_WARN, "slow response"))

    def test_flapping_warns_after_threshold_transitions(self):
        from datetime import datetime
        for _ in range(3):
            self.db.fleet.record_event(self.dev.name, datetime.now().isoformat(),
                                       "transition", "OK", "DOWN")
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed())
        status, reason, _ = self.engine.classify(self.dev, result)
        self.assertEqual((status, reason), (STATUS_WARN, "flapping"))

    def _transition(self, minutes_ago, from_status, to_status, detail=None):
        from datetime import datetime, timedelta
        ts = (datetime.now() - timedelta(minutes=minutes_ago)).isoformat()
        self.db.fleet.record_event(self.dev.name, ts, "transition",
                                   from_status, to_status, detail)

    def _classify_reason(self):
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed())
        return self.engine.classify(self.dev, result)[1]

    def test_flap_flags_own_transitions_are_not_evidence_of_flapping(self):
        # #125: the flag used to feed itself. Raising it writes OK->WARN and
        # lowering it writes WARN->OK, and with those two counted a device
        # that tripped the threshold once oscillated about once a minute
        # forever. A device whose only transitions are the flag's own must
        # not stay flagged.
        self._transition(50, STATUS_OK, STATUS_WARN, "flapping")
        self._transition(7, STATUS_WARN, STATUS_OK)
        self._transition(6, STATUS_OK, STATUS_WARN, "flapping")
        self.engine.states[self.dev.name].flapping = True
        self.assertIsNone(self._classify_reason())

    def test_flap_flag_clears_once_the_original_burst_ages_out(self):
        # The real burst, then the flag it raised. Once the burst is out of
        # the window nothing is left to hold the flag up.
        self._transition(90, STATUS_OK, STATUS_DOWN)
        self._transition(89, STATUS_DOWN, STATUS_OK)
        self._transition(88, STATUS_OK, STATUS_DOWN)
        self._transition(87, STATUS_DOWN, STATUS_OK)
        self._transition(86, STATUS_OK, STATUS_WARN, "flapping")
        self.engine.states[self.dev.name].flapping = True
        self.assertIsNone(self._classify_reason())

    def test_startup_transition_out_of_paused_is_not_flapping(self):
        # #118: every device leaves PAUSED on startup, so a restart plus one
        # ordinary call used to be most of the way to the threshold.
        self._transition(20, STATUS_PAUSED, STATUS_OK)
        self._transition(19, STATUS_OK, STATUS_PAUSED)
        self._transition(18, STATUS_PAUSED, STATUS_OK)
        self._transition(17, STATUS_PAUSED, STATUS_DOWN)
        self.assertIsNone(self._classify_reason())

    def test_codec_boot_sequence_is_not_flapping(self):
        # #278: a cold boot writes three edges in as many minutes — the
        # codec answers, reports the transient NTPStatus diagnostic every
        # freshly-booted CE endpoint reports, then clears it. That is one
        # event and must not reach FLAP_THRESHOLD. Observed on South
        # Oakcrest DL Room 1 on 2026-08-31, which flagged itself flapping
        # while healthy, registered and answering at 172ms.
        ntp = ("codec diagnostics: Warning - NTPStatus: Connection to NTP "
               "server not yet established.")
        self._transition(5, STATUS_DOWN, STATUS_OK)
        self._transition(4, STATUS_OK, STATUS_WARN, ntp)
        self._transition(1, STATUS_WARN, STATUS_OK)
        self.assertIsNone(self._classify_reason())

    def test_repeated_deaths_still_flap_after_recovery_is_discounted(self):
        # The other half of #278: discounting DOWN->OK must not blind the
        # detector. A room that keeps dying is caught on its deaths alone.
        self._transition(30, STATUS_OK, STATUS_DOWN)
        self._transition(29, STATUS_DOWN, STATUS_OK)
        self._transition(20, STATUS_OK, STATUS_DOWN)
        self._transition(19, STATUS_DOWN, STATUS_OK)
        self._transition(10, STATUS_OK, STATUS_DOWN)
        self.assertEqual(self._classify_reason(), "flapping")

    def test_mid_class_death_still_counts_after_recovery_is_discounted(self):
        # IN_CALL->DOWN is a room dying mid-class and stayed evidence when
        # call activity was discounted; DOWN->IN_CALL is the recovery side
        # and must not be.
        self._transition(30, STATUS_IN_CALL, STATUS_DOWN)
        self._transition(29, STATUS_DOWN, STATUS_IN_CALL)
        self._transition(20, STATUS_IN_CALL, STATUS_DOWN)
        self._transition(19, STATUS_DOWN, STATUS_IN_CALL)
        self._transition(10, STATUS_IN_CALL, STATUS_DOWN)
        self.assertEqual(self._classify_reason(), "flapping")

    def test_ordinary_call_activity_is_not_flapping(self):
        # A room hosting two classes in an hour is a working room.
        for i, (frm, to) in enumerate([(STATUS_OK, STATUS_IN_CALL),
                                       (STATUS_IN_CALL, STATUS_OK),
                                       (STATUS_OK, STATUS_IN_CALL),
                                       (STATUS_IN_CALL, STATUS_OK)]):
            self._transition(40 - i, frm, to)
        self.assertIsNone(self._classify_reason())

    def test_dropping_out_of_a_call_still_counts(self):
        # IN_CALL is folded into OK, but a room dying mid-class is real.
        self._transition(30, STATUS_OK, STATUS_IN_CALL)
        self._transition(29, STATUS_IN_CALL, STATUS_DOWN)
        self._transition(28, STATUS_DOWN, STATUS_OK)
        self._transition(27, STATUS_OK, STATUS_DOWN)
        self.assertEqual(self._classify_reason(), "flapping")

    def test_flap_flag_is_held_until_the_device_goes_quiet(self):
        # Hysteresis: the count has dropped under the threshold, but the
        # last real transition was seconds ago, so the flag stays up rather
        # than clearing into a recovery that re-arms the counter.
        self._transition(40, STATUS_OK, STATUS_DOWN)
        self._transition(1, STATUS_DOWN, STATUS_OK)
        self.engine.states[self.dev.name].flapping = True
        self.assertEqual(self._classify_reason(), "flapping")

    def test_in_call_with_warn_reason_shows_warn_with_call_info(self):
        calls = [{"remote": "18102@example.org", "duration": "60",
                  "direction": "Outgoing", "status": "Connected", "protocol": "Sip"}]
        result = PollResult(device=self.dev, reachable=True, latency_ms=80,
                            parsed=self._parsed(calls=calls, sip_registered=False))
        status, reason, call = self.engine.classify(self.dev, result)
        self.assertEqual(status, STATUS_WARN)
        self.assertEqual(reason, "unregistered")
        self.assertEqual(call["far_end"], "WDV Room 1")


class ApplyTests(EngineTestCase):
    def test_transition_recorded_and_state_updated(self):
        result = PollResult(device=self.dev, reachable=False)
        status, _, _, transitioned, prev = self.engine.apply(self.dev, result)
        self.assertEqual(status, STATUS_DOWN)
        self.assertTrue(transitioned)          # PAUSED -> DOWN
        self.assertEqual(prev, STATUS_PAUSED)
        events = self.db.fleet.device_events(self.dev.name)
        self.assertEqual(events[0][1], "transition")
        # Second identical poll: no new transition
        _, _, _, transitioned, _ = self.engine.apply(self.dev, result)
        self.assertFalse(transitioned)
        self.assertEqual(self.engine.states[self.dev.name].consecutive_down, 2)

    def test_a_healthy_device_does_not_oscillate_on_its_own_flap_flag(self):
        # #125 end to end: trip the flag with a real burst, then poll a
        # healthy device repeatedly. It used to settle into an OK<->WARN
        # oscillation about once a minute that never self-cleared, because
        # each cycle wrote two transition rows that were themselves counted
        # as evidence of flapping.
        from datetime import datetime, timedelta
        now = datetime.now()
        for i, (frm, to) in enumerate([(STATUS_OK, STATUS_DOWN),
                                       (STATUS_DOWN, STATUS_OK),
                                       (STATUS_OK, STATUS_DOWN),
                                       (STATUS_DOWN, STATUS_OK)]):
            self.db.fleet.record_event(
                self.dev.name, (now - timedelta(minutes=50 - i)).isoformat(),
                "transition", frm, to)

        parsed = {"calls": [], "sip_registered": True, "h323_registered": None,
                  "diagnostics_warning": False}
        healthy = PollResult(device=self.dev, reachable=True, latency_ms=50,
                             parsed=parsed)

        # While the burst is in the window the device is legitimately WARN.
        self.assertEqual(self.engine.apply(self.dev, healthy)[0], STATUS_WARN)

        # Now the burst ages out, leaving only the flag's own OK->WARN row.
        with self.db.locked():
            self.db.conn.execute(
                "DELETE FROM events WHERE detail IS NULL AND kind = 'transition'")
            self.db.conn.commit()

        statuses = [self.engine.apply(self.dev, healthy)[0] for _ in range(30)]
        self.assertEqual(statuses[0], STATUS_OK)      # recovers...
        self.assertEqual(set(statuses), {STATUS_OK})  # ...and stays recovered
        flap_rows = [e for e in self.db.fleet.device_events(self.dev.name)
                     if e[1] == "transition" and e[4] == "flapping"]
        self.assertEqual(len(flap_rows), 1)

    def test_call_start_and_end_events(self):
        parsed = {"calls": [{"remote": "18102@example.org", "duration": "5",
                             "direction": "Outgoing", "status": "Connected",
                             "protocol": "Sip"}],
                  "sip_registered": True, "h323_registered": None,
                  "diagnostics_warning": False}
        in_call = PollResult(device=self.dev, reachable=True, latency_ms=50, parsed=parsed)
        self.engine.apply(self.dev, in_call)
        idle = PollResult(device=self.dev, reachable=True, latency_ms=50,
                          parsed={**parsed, "calls": []})
        self.engine.apply(self.dev, idle)
        kinds = [e[1] for e in self.db.fleet.device_events(self.dev.name)]
        self.assertIn("call_start", kinds)
        self.assertIn("call_end", kinds)


class FarEndTests(EngineTestCase):
    def test_matches_sip_uri_with_prefix(self):
        self.assertEqual(self.engine.resolve_far_end("sip:18101@example.org"),
                         "Northview DL Room")

    def test_matches_ip(self):
        self.assertEqual(self.engine.resolve_far_end("198.51.100.105"), "WDV Room 1")

    def test_ip_is_matched_exactly_not_as_a_substring(self):
        # F14: sequential addressing is the norm for a codec fleet, and
        # "198.51.100.122" used to match a call from "198.51.100.105" as a
        # substring — mislabelling the far end on the dashboard and in the
        # call_start event detail.
        self.assertEqual(self.engine.resolve_far_end("198.51.100.122"),
                         "198.51.100.122")

    def test_unknown_passthrough(self):
        self.assertEqual(self.engine.resolve_far_end("guest@example.com"),
                         "guest@example.com")


class FetchFailureTests(EngineTestCase):
    """A codec that answers TCP but never returns a Status document (#331).

    `Eastwood DL Cart` sat at OK / 100 % uptime for four days with a
    standing transport error and every asset field null: classify() only
    ever looked at a *parse*, so with none it fell through every codec
    check to the closing `return STATUS_OK`, and a room that had never
    once been collected was indistinguishable on the board from a healthy
    one.
    """

    def _classify(self, **kwargs):
        return self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=True, **kwargs))

    def test_no_parse_is_not_ok(self):
        status, reason, call = self._classify(
            error="https: SSLError: handshake failure")
        self.assertEqual(status, STATUS_WARN)
        self.assertIsNone(call)
        self.assertTrue(reason.startswith(FETCH_FAILED_REASON))

    def test_reason_carries_the_transport_error(self):
        _, reason, _ = self._classify(
            error="https: SSLError: SSLV3_ALERT_HANDSHAKE_FAILURE; "
                  "http: HTTPError: Bad Request")
        # The error is the whole diagnostic value of the row — a bare
        # "status fetch failed" would say no more than the WARN dot does.
        self.assertIn("SSLV3_ALERT_HANDSHAKE_FAILURE", reason)

    def test_no_parse_without_an_error_still_warns(self):
        # Defensive: the poller always sets one, but a WARN with a vague
        # reason still beats a confident wrong OK.
        status, reason, _ = self._classify()
        self.assertEqual(status, STATUS_WARN)
        self.assertEqual(reason, FETCH_FAILED_REASON)

    def test_auth_failure_keeps_its_own_reason(self):
        # 401/403 is a more specific diagnosis than "no status", and the
        # poller reports it separately — it must not be swallowed by the
        # new branch.
        status, reason, _ = self._classify(auth_failed=True,
                                           error="HTTP Error 401")
        self.assertEqual(status, STATUS_WARN)
        self.assertEqual(reason, "auth failed")

    def test_generic_device_is_unaffected(self):
        # A generic device is never asked for a Status document, so having
        # no parse is its normal, healthy state (`Network Rack Demo`).
        rack = self.config.devices[2]
        status, reason, _ = self.engine.classify(
            rack, PollResult(device=rack, reachable=True, latency_ms=0))
        self.assertEqual(status, STATUS_OK)
        self.assertIsNone(reason)

    def test_unreachable_still_reads_down(self):
        status, _, _ = self.engine.classify(
            self.dev, PollResult(device=self.dev, reachable=False,
                                 error="ConnectionRefusedError"))
        self.assertEqual(status, STATUS_DOWN)

    def test_transition_out_of_the_blind_spot_is_recorded(self):
        # apply() must write the OK->WARN edge, which is what drives the
        # alert; the blind spot produced no transition at all.
        good = PollResult(device=self.dev, reachable=True, latency_ms=50,
                          parsed={"model": "SX20", "calls": [],
                                  "sip_registered": True,
                                  "diagnostics_warning": False})
        self.engine.apply(self.dev, good)
        status, reason, _, transitioned, prev = self.engine.apply(
            self.dev, PollResult(device=self.dev, reachable=True,
                                 error="https: SSLError: handshake failure"))
        self.assertEqual((prev, status), (STATUS_OK, STATUS_WARN))
        self.assertTrue(transitioned)
        self.assertTrue(reason.startswith(FETCH_FAILED_REASON))


if __name__ == "__main__":
    unittest.main()
