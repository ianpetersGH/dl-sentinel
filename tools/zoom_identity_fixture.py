#!/usr/bin/env python3
"""Sanitize an operator-supplied Zoom/codec identity capture, without I/O to rooms.

Input: {"rooms": [{"name", "sip_uri", "remote_number"}],
        "participants": [Dashboard participant objects]}.
SIP/H.323 records and minimal unknown-device markers survive; known non-SIP
records are removed. Unknown URI forms are replaced, never copied
verbatim; inspect the retained shape locally before making a matching claim.
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sentinel.farend import _clean_name, _clean_uri, _is_sip_device, _NON_SIP_DEVICES  # noqa: E402


def sanitize_capture(capture):
    if not isinstance(capture, dict):
        raise ValueError("capture must be a JSON object")
    aliases, names, hosts = {}, {}, {}

    def name(value):
        value = _clean_name(value)
        if not value:
            return ""
        return names.setdefault(value, f"Room {len(names) + 1}")

    def alias(value):
        return aliases.setdefault(value, f"room-{len(aliases) + 1}")

    def uri(value):
        value = _clean_uri(value)
        if not value:
            return ""
        match = re.fullmatch(r"([^@\s]+)@([a-z0-9.-]+)(?::[0-9]+)?", value)
        if not match:
            return "[unsupported-uri]"
        user, host = match.groups()
        if host == "zoomcrc.com" or host.endswith(".zoomcrc.com"):
            # Retain dot fields and ID lengths without copying a credential.
            if not re.fullmatch(r"[0-9.]+", user):
                return "[unsupported-crc]"
            parts = user.split(".")
            key = "meeting:" + parts[0]
            number = aliases.setdefault(key, str(80000000000 + len(aliases)))
            parts[0] = number[-len(parts[0]):].rjust(len(parts[0]), "8")
            parts[1:] = ["7" * len(p) for p in parts[1:]]
            return ".".join(parts) + "@" + host
        safe_host = hosts.setdefault(host, f"host-{len(hosts) + 1}.example.invalid")
        return alias(user) + "@" + safe_host

    rooms = capture.get("rooms", [])
    participants = capture.get("participants", [])
    if not isinstance(rooms, list) or not isinstance(participants, list):
        raise ValueError("rooms and participants must be lists")
    out = {"schema": 1, "sanitized": True,
           "origin": "operator capture; authenticity not verified by this tool",
           "rooms": [], "participants": []}
    for room in rooms:
        if not isinstance(room, dict):
            raise ValueError("room entries must be objects")
        out["rooms"].append({"name": name(room.get("name")),
                             "sip_uri": uri(room.get("sip_uri")),
                             "remote_number": uri(room.get("remote_number"))})
    for participant in participants:
        if not isinstance(participant, dict):
            raise ValueError("participant entries must be objects")
        if not _is_sip_device(participant):
            if str(participant.get("device") or "").lower() in _NON_SIP_DEVICES:
                continue
            out["participants"].append({"device": "Unknown"})
            continue
        status = participant.get("status")
        out["participants"].append({
            "device": "H.323/SIP",
            "status": status if status in ("in_meeting", "in_waiting_room") else "unknown",
            "sip_uri": uri(participant.get("sip_uri")),
            "from_sip_uri": uri(participant.get("from_sip_uri")),
            "user_name": name(participant.get("user_name") or participant.get("name")),
            "leave_time": "2000-01-01T00:01:00Z" if participant.get("leave_time") else "",
        })
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.capture.stat().st_size > 1024 * 1024:
            raise ValueError("capture exceeds 1 MiB")
        result = sanitize_capture(json.loads(args.capture.read_text("utf-8")))
    except (OSError, ValueError) as exc:
        parser.error("capture could not be sanitized: " + str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
