"""Exact Zoom CRC meeting identity from supported SIP presentation forms.

This is a parser, not a claim about real TC7/CE/registrar field behavior.
Unsupported or ambiguous forms stay unverified until a sanitized fixture
from an approved live trial establishes their meaning.
"""

import re

from .destinations import DestinationError, parse_zoom_crc


def looks_like_zoom_crc(value):
    """Recognize a CRC host even when its surrounding presentation is invalid.

    A malformed CRC must fail strict matching, not fall back to a generic
    user-part comparison against an unrelated SIP host.
    """
    if not isinstance(value, str) or '@' not in value:
        return False
    host = re.split(r'[:;>\s/?#]', value.rsplit('@', 1)[1], maxsplit=1)[0].lower().rstrip('.')
    return host == 'zoomcrc.com' or host.endswith('.zoomcrc.com')


def zoom_meeting_id(value):
    """Meeting ID from a full CRC URI, or None; never guess a digit prefix."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if "<" in text or ">" in text:
        match = re.fullmatch(r'(?:"[^"\r\n]*"\s*)?<([^<>]+)>', text)
        if not match:
            return None
        text = match[1]
    text = re.sub(r"^sips?:", "", text, flags=re.IGNORECASE)
    # Only a documented transport presentation parameter is supported.
    pieces = text.split(";")
    if len(pieces) > 2 or (len(pieces) == 2 and
                          pieces[1].lower() not in (
                              "transport=tls", "transport=tcp", "transport=udp")):
        return None
    text = pieces[0]
    if not re.fullmatch(r"[0-9.]+@(?:[a-zA-Z0-9-]+\.)*zoomcrc\.com(?::[0-9]{1,5})?",
                        text, re.IGNORECASE):
        return None
    host = text.rsplit("@", 1)[1]
    if ":" in host and not 1 <= int(host.rsplit(":", 1)[1]) <= 65535:
        return None
    try:
        return parse_zoom_crc(text)["meeting_id"]
    except DestinationError:
        return None


def zoom_call_matches(remote, destination):
    """A recognized CRC remote is the exact expected meeting.

    A codec may omit passcode and host key in its remote identity. Those are
    dial instructions, not part of the meeting ID. Both hosts must still be
    recognized Zoom CRC domains; bare IDs and other SIP hosts are refused.
    """
    expected = zoom_meeting_id(destination)
    return expected is not None and zoom_meeting_id(remote) == expected
