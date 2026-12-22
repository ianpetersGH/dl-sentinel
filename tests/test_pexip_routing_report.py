"""#30 Phase 0 — the routing report's rule matcher.

The matcher predicts which Call Routing Rule Pexip will pick for a
destination. That prediction is load-bearing: it is what tells us a room
dialed as `18100@example.org` goes to the registered device, while the
same room dialed as `18100@198.51.100.103` falls through to the H.323
off-net rule and leaves the building. Both fixtures below are this node's
real rules (captured 2026-07-29), which is the only reason the prediction
is worth anything.
"""

import unittest
from types import SimpleNamespace
from unittest import mock

from sentinel.pexip_report import (
    first_matching_rule,
    gather,
    match_destination,
    parse_alias,
    rule_matches,
    watch_participants,
)


def _rule(name, priority, match_string, **kw):
    rule = {
        "name": name,
        "priority": priority,
        "match_string": match_string,
        "match_string_full": False,
        "enable": True,
        "match_outgoing_calls": True,
        "called_device_type": "external",
        "outgoing_protocol": "sip",
    }
    rule.update(kw)
    return rule


# The live rule set on pexip.example.org as of 2026-07-29.
LIVE_RULES = [
    _rule("inbound IP", 10, r"^(([0-9]|[1-9][0-9]|1[0-9]{2})\.){3}[0-9]+$",
          match_outgoing_calls=False),
    _rule("To local", 50, r".+@example.org", called_device_type="registration"),
    _rule("H323 Ip offnet", 150, r"\d+\.\d+\.\d+\.\d+", outgoing_protocol="h323"),
    _rule("outside", 200, r"(?!.*@example\.org$).*"),
]


class ParseAliasTests(unittest.TestCase):
    def test_strips_scheme_and_uri_parameters(self):
        self.assertEqual(parse_alias("sip:18100@198.51.100.103;transport=tls"),
                         "18100@198.51.100.103")

    def test_leaves_a_bare_alias_alone(self):
        self.assertEqual(parse_alias("18100@example.org"), "18100@example.org")

    def test_a_colon_after_the_at_is_a_port_not_a_scheme(self):
        self.assertEqual(parse_alias("18100@198.51.100.103:5061"),
                         "18100@198.51.100.103:5061")


class RuleMatchTests(unittest.TestCase):
    def test_room_sip_uri_routes_to_the_registered_device(self):
        rule = first_matching_rule(LIVE_RULES, "18100@example.org")
        self.assertEqual(rule["name"], "To local")
        self.assertEqual(rule["called_device_type"], "registration")

    def test_direct_ip_form_falls_through_to_h323_offnet(self):
        # The reason #30 does not adopt direct-IP dialling: the destination
        # matches the off-net IP rule, so the call leaves via the edge as
        # H.323 instead of reaching the codec on the LAN.
        rule = first_matching_rule(LIVE_RULES, "18100@198.51.100.103")
        self.assertEqual(rule["name"], "H323 Ip offnet")

    def test_zoom_crc_is_already_covered_by_the_catch_all(self):
        rule = first_matching_rule(LIVE_RULES, "1234567890.000000@zoomcrc.com")
        self.assertEqual(rule["name"], "outside")

    def test_incoming_only_rules_never_win_an_outgoing_call(self):
        self.assertFalse(rule_matches(LIVE_RULES[0], "198.51.100.103"))
        self.assertTrue(rule_matches(LIVE_RULES[0], "198.51.100.103", outgoing=False))

    def test_a_disabled_rule_is_skipped(self):
        rules = [dict(LIVE_RULES[1], enable=False)] + LIVE_RULES[2:]
        rule = first_matching_rule(rules, "18100@example.org")
        self.assertNotEqual(rule["name"], "To local")

    def test_lowest_priority_number_wins(self):
        rules = [_rule("late", 90, r".*"), _rule("early", 20, r".*")]
        self.assertEqual(first_matching_rule(rules, "anything")["name"], "early")

    def test_full_match_rules_are_anchored(self):
        rule = _rule("exact", 10, r"\d+", match_string_full=True)
        self.assertTrue(rule_matches(rule, "12345"))
        self.assertFalse(rule_matches(rule, "12345@example.org"))

    def test_a_regex_python_cannot_compile_reports_unknown_not_false(self):
        # Pexip's regex engine is not Python's. Guessing "no match" here
        # would quietly hide a rule that does in fact catch the call.
        rule = _rule("bad", 10, r"(unclosed")
        self.assertIsNone(rule_matches(rule, "anything"))

    def test_no_matching_outgoing_rule_returns_none(self):
        rules = [_rule("local only", 50, r".+@example\.org",
                       match_string_full=True)]
        self.assertIsNone(first_matching_rule(rules, "someone@example.com"))


class FakeReportClient:
    def __init__(self):
        self.calls = []

    def _result(self, name, value):
        self.calls.append(name)
        return value

    def get_system_locations(self):
        return self._result("locations", [{"id": 2, "name": "Default"}])

    def get_routing_rules(self):
        return self._result("rules", LIVE_RULES)

    def get_sip_proxies(self):
        return self._result("proxies", [{"id": 3, "name": "Proxy"}])

    def get_registrations(self):
        return self._result("registrations", [{"alias": "18100@example"}])

    def get_devices(self):
        return self._result("devices", [{"alias": "18100@example"}])

    def participant_history(self, **kwargs):
        self.calls.append(("history", kwargs))
        return [{"id": "history-1"}]


class StructuredReportTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeReportClient()
        self.config = SimpleNamespace(pexip=SimpleNamespace(
            address="https://pexip.example",
            system_location="Default"))

    def test_gather_performs_the_fixed_read_only_inventory(self):
        snapshot = gather(self.client, self.config, 75)

        self.assertEqual(snapshot["node"], "https://pexip.example")
        self.assertEqual(snapshot["configured_system_location"], "Default")
        self.assertEqual(snapshot["outgoing_history"], [{"id": "history-1"}])
        self.assertIn("T", snapshot["captured_at"])
        self.assertEqual(self.client.calls, [
            "locations", "rules", "proxies", "registrations", "devices",
            ("history", {"limit": 75, "call_direction": "out"}),
        ])

    def test_match_destination_returns_inputs_matches_and_winner(self):
        result = match_destination(
            self.client, "sip:18100@example.org;transport=tls")

        self.assertEqual(result["parsed_alias"], "18100@example.org")
        self.assertEqual(result["locations_by_id"], {"2": "Default"})
        self.assertEqual(result["proxies_by_id"], {"3": "Proxy"})
        self.assertEqual(result["winner"]["name"], "To local")
        self.assertEqual(len(result["matches"]), len(LIVE_RULES))
        self.assertEqual(self.client.calls, ["rules", "locations", "proxies"])


class FakeWatchClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def _request(self, method, path, params=None):
        self.requests.append((method, path, params))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    @staticmethod
    def _objects(payload):
        return payload.get("objects", [])


class WatchTests(unittest.TestCase):
    def test_watch_returns_each_participant_once_and_streams_observations(self):
        first = {"id": "one", "conference": "Class A"}
        second = {"id": "two", "conference": "Class B"}
        client = FakeWatchClient([
            {"objects": [first]},
            {"objects": [first, second]},
        ])
        observed = []
        sleeps = []
        clock = mock.Mock(side_effect=[0, 0, 1, 2])

        captured = watch_participants(
            client, interval=0.25, seconds=2,
            participant_fn=observed.append,
            monotonic_fn=clock,
            sleep_fn=sleeps.append)

        self.assertEqual(captured, [first, second])
        self.assertEqual(observed, [first, second])
        self.assertEqual(sleeps, [0.25, 0.25])
        self.assertEqual(client.requests, [
            ("GET", "/api/admin/status/v1/participant/", {"limit": 500}),
            ("GET", "/api/admin/status/v1/participant/", {"limit": 500}),
        ])

    def test_poll_errors_are_reported_and_the_window_continues(self):
        client = FakeWatchClient([RuntimeError("node unavailable")])
        errors = []

        captured = watch_participants(
            client, interval=5, seconds=1,
            error_fn=errors.append,
            monotonic_fn=mock.Mock(side_effect=[0, 0, 1]),
            sleep_fn=lambda _seconds: None)

        self.assertEqual(captured, [])
        self.assertEqual(str(errors[0]), "node unavailable")

    def test_callbacks_are_optional(self):
        client = FakeWatchClient([{"objects": [{"id": "one"}]}])
        captured = watch_participants(
            client, interval=5, seconds=1,
            monotonic_fn=mock.Mock(side_effect=[0, 0, 1]),
            sleep_fn=lambda _seconds: None)
        self.assertEqual(captured, [{"id": "one"}])


if __name__ == "__main__":
    unittest.main()
