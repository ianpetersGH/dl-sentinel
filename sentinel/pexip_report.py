"""Strictly read-only Pexip routing inventory and participant observation.

Every network call is a fixed GET through :class:`PexipClient`. Rule matching
is a prediction; a regex Python cannot compile is ``None`` (unknown), never a
guessed non-match.
"""

import re
import time
from datetime import datetime

from .pexip_capture import poll_window, track_participants


def parse_alias(destination):
    """Strip the URI scheme and parameters before routing-rule matching."""
    destination = (destination or "").strip()
    if ":" in destination.split("@")[0]:
        destination = destination.split(":", 1)[1]
    return destination.split(";")[0]


def rule_matches(rule, destination, outgoing=True):
    """Whether a rule predicts a match, or None for an unknown regex."""
    if not rule.get("enable", True):
        return False
    if outgoing and not rule.get("match_outgoing_calls"):
        return False
    try:
        expression = re.compile(rule.get("match_string") or "")
    except re.error:
        return None
    alias = parse_alias(destination)
    match = (expression.fullmatch(alias)
             if rule.get("match_string_full") else expression.search(alias))
    return bool(match)


def first_matching_rule(rules, destination, outgoing=True):
    """Return the lowest-priority-number rule that predicts a match."""
    for rule in sorted(rules, key=lambda item: item.get("priority") or 0):
        if rule_matches(rule, destination, outgoing=outgoing):
            return rule
    return None


def gather(client, config, history_limit):
    """Collect the complete routing/report snapshot with fixed read calls."""
    return {
        "captured_at": datetime.now().isoformat(),
        "node": config.pexip.address,
        "configured_system_location": config.pexip.system_location,
        "system_locations": client.get_system_locations(),
        "routing_rules": client.get_routing_rules(),
        "sip_proxies": client.get_sip_proxies(),
        "registrations": client.get_registrations(),
        "devices": client.get_devices(),
        "outgoing_history": client.participant_history(
            limit=history_limit, call_direction="out"),
    }


def match_destination(client, destination):
    """Read routing inputs and return a structured prediction for one alias."""
    rules = client.get_routing_rules()
    locations = client.get_system_locations()
    proxies = client.get_sip_proxies()
    return {
        "destination": destination,
        "parsed_alias": parse_alias(destination),
        "routing_rules": rules,
        "locations_by_id": {
            str(location.get("id")): location.get("name")
            for location in locations
        },
        "proxies_by_id": {
            str(proxy.get("id")): proxy.get("name")
            for proxy in proxies
        },
        "matches": [rule_matches(rule, destination) for rule in rules],
        "winner": first_matching_rule(rules, destination),
    }


def watch_participants(client, interval, seconds, participant_fn=None,
                       error_fn=None, monotonic_fn=time.monotonic,
                       sleep_fn=time.sleep):
    """Capture each newly observed live participant during a bounded window;
    a repeated participant id is returned once."""
    captured = []

    def first_seen(participant):
        captured.append(participant)
        if participant_fn:
            participant_fn(participant)

    seen = {}
    poll_window(seconds, interval,
                lambda: track_participants(client, seen, on_first=first_seen,
                                           on_error=error_fn),
                monotonic_fn, sleep_fn)
    return captured
