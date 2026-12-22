"""Zoom meeting scheduling (#372): create a room-safe meeting, read one back.

The first two steps of setting up a Zoom with a DL room in it: create the
meeting under the requester's account and return its CRC string, which
create_external_destination and create_series take from there. Every create
sends the room-safe settings and reports, as warnings, any Zoom did not
apply. `start_url` is never returned. Credentials: the config's `zoom` block
(docs/runbook.md §20). Why it is shaped this way: docs/decisions.md, "Zoom
meetings".
"""

from datetime import date as date_cls
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import quote

from .destinations import DestinationError, build_zoom_crc, parse_zoom_crc
from .timeutil import get_zone, hhmm_to_minutes, local_today
from .zoom import ZoomClient, ZoomError, ZoomNotFound, parse_zoom_time

# Zoom meeting types.
TYPE_SCHEDULED = 2
TYPE_RECURRING_NO_FIXED_TIME = 3
TYPE_RECURRING_FIXED_TIME = 8      # read back only; never created here

# What a codec joining through the CRC needs, and why. The value is what is
# requested; the reason is what the warning says when Zoom applied
# something else.
ROOM_SAFE_SETTINGS = {
    "join_before_host": (
        True, "the room cannot get in until the teacher starts the meeting"),
    "jbh_time": (
        0, "the room waits in the lobby until shortly before the start"),
    "waiting_room": (
        False, "the room is parked in the waiting room until someone admits "
               "it"),
    "meeting_authentication": (
        False, "a room system cannot sign in to Zoom, so it may be refused"),
    "encryption_type": (
        "enhanced_encryption",
        "end-to-end encryption blocks H.323/SIP room systems entirely"),
}

# Zoom user types. A room can join only a meeting whose host is licensed.
USER_TYPE_LICENSED = 2
USER_TYPE_NAMES = {1: "Basic", 2: "Licensed", 4: "Unassigned", 99: "None"}

# Zoom's own topic limit.
MAX_TOPIC_LEN = 200


class MeetingRequestError(ValueError):
    """Bad operator input, or a host who cannot host a room meeting. The
    message is shown to the operator as-is."""


class ZoomNotConfigured(ZoomError):
    pass


def _host_email(value):
    email = value.strip() if isinstance(value, str) else ""
    if not email or "@" not in email or any(c.isspace() for c in email):
        raise MeetingRequestError(
            "host_email must be the requester's Zoom sign-in email.")
    return email


def _topic(value):
    topic = value.strip() if isinstance(value, str) else ""
    if not topic:
        raise MeetingRequestError("topic is required.")
    if len(topic) > MAX_TOPIC_LEN:
        raise MeetingRequestError(
            f"topic is too long (Zoom allows {MAX_TOPIC_LEN} characters).")
    return topic


def _when(body, today):
    """The one-off's (date, start "HH:MM", duration minutes)."""
    raw_date = body.get("date")
    try:
        day = date_cls.fromisoformat(str(raw_date or "").strip())
    except ValueError:
        raise MeetingRequestError(
            "date must be YYYY-MM-DD (or pass recurring: true for a "
            "term-long class).") from None
    if day.isoformat() < today:
        raise MeetingRequestError(f"date {day.isoformat()} is in the past.")
    start = hhmm_to_minutes(body.get("start_time"))
    end = hhmm_to_minutes(body.get("end_time"))
    if start is None or end is None:
        raise MeetingRequestError("start_time and end_time must be HH:MM.")
    if end <= start:
        raise MeetingRequestError("end_time must be after start_time.")
    return day.isoformat(), f"{start // 60:02d}:{start % 60:02d}", end - start


def meeting_request(body, timezone, today):
    """A create request -> (host email, the JSON Zoom is sent).

    `today` is the local date string the past-date check uses.
    """
    if not isinstance(body, dict):
        raise MeetingRequestError("Request body must be a JSON object.")
    host = _host_email(body.get("host_email"))
    payload = {"topic": _topic(body.get("topic")),
               "settings": {key: wanted for key, (wanted, _why)
                            in ROOM_SAFE_SETTINGS.items()}}
    recurring = body.get("recurring")
    if recurring not in (None, True, False):
        raise MeetingRequestError("recurring must be true or false.")
    if recurring:
        given = [key for key in ("date", "start_time", "end_time")
                 if body.get(key) not in (None, "")]
        if given:
            raise MeetingRequestError(
                "A recurring meeting has no fixed time: leave out "
                f"{', '.join(given)}. The class's days and times live in "
                "its Sentinel series.")
        payload["type"] = TYPE_RECURRING_NO_FIXED_TIME
    else:
        day, start, duration = _when(body, today)
        payload.update({"type": TYPE_SCHEDULED,
                        "start_time": f"{day}T{start}:00",
                        "timezone": timezone,
                        "duration": duration})
    return host, payload


def settings_warnings(settings):
    """One warning per room-safe setting Zoom did not apply as asked.

    A key Zoom left out of its answer is not a difference: jbh_time, for
    one, is only reported by some accounts.
    """
    out = []
    settings = settings if isinstance(settings, dict) else {}
    for key, (wanted, why) in ROOM_SAFE_SETTINGS.items():
        if key in settings and settings[key] != wanted:
            out.append(f"{key} is {settings[key]!r}, not {wanted!r}: {why}. "
                       "An account or group lock may be overriding it.")
    return out


def meeting_view(body, tz):
    """A Zoom meeting as this API returns it: the CRC string, the join link
    and the settings that matter to a room, plus any warnings."""
    meeting_id = str(body.get("id") or "")
    h323 = str(body.get("h323_password") or "")
    passcode = str(body.get("password") or "")
    settings = body.get("settings") if isinstance(body.get("settings"),
                                                  dict) else {}
    warnings = settings_warnings(settings)
    if passcode and not h323:
        warnings.append(
            "The meeting has a passcode but Zoom returned no numeric room "
            "passcode (h323_password), so the CRC string carries none and "
            "the room will be asked for one it cannot enter.")
    crc = None
    try:
        built = build_zoom_crc(meeting_id, h323)
        crc = build_zoom_crc(**parse_zoom_crc(built))
    except DestinationError as e:
        warnings.append(f"No CRC string: {e}")

    start_utc = parse_zoom_time(body.get("start_time"))
    kind = body.get("type")
    return {
        "meeting_id": meeting_id,
        "topic": body.get("topic"),
        "type": kind,
        "recurring": kind in (TYPE_RECURRING_NO_FIXED_TIME,
                              TYPE_RECURRING_FIXED_TIME),
        "start_local": (start_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M")
                        if start_utc and kind == TYPE_SCHEDULED else None),
        "start_time_utc": body.get("start_time")
        if kind == TYPE_SCHEDULED else None,
        "duration": body.get("duration"),
        "timezone": body.get("timezone"),
        "host_email": body.get("host_email"),
        "join_url": body.get("join_url"),
        "passcode": passcode,
        "h323_password": h323,
        "crc": crc,
        "settings_applied": {key: settings.get(key)
                             for key in ROOM_SAFE_SETTINGS},
        "warnings": warnings,
    }


class ZoomMeetings:
    """Creates and reads meetings for the web layer.

    Holds one ZoomClient, rebuilt when the credentials change, so its hour
    long token is reused across requests. `config` is the service's live
    SentinelConfig, which a reload mutates in place.
    """

    def __init__(self, config, client_factory=None):
        self.config = config
        self.client_factory = client_factory or ZoomClient.from_config
        self._client = None
        self._client_key = None

    def configured(self):
        return self.config.zoom.configured()

    def snapshot(self):
        """Bind one operation to one credential set across config reloads."""
        zoom = replace(self.config.zoom)
        bound = ZoomMeetings(SimpleNamespace(zoom=zoom, timezone=self.config.timezone),
                             client_factory=self.client_factory)
        # Do not borrow the live wrapper's cached client: another reader may
        # replace that cache during reload. ZoomClient's account coordinator
        # still shares OAuth state across these bound wrappers.
        return bound

    def client(self):
        creds = self.config.zoom
        if not creds.configured():
            raise ZoomNotConfigured(
                "Zoom API not configured: fill in the zoom block in "
                "sentinel_config.json and reload.")
        key = (creds.account_id, creds.client_id, creds.client_secret)
        if key != self._client_key:
            self._client = self.client_factory(creds)
            self._client_key = key
        return self._client

    def _check_host(self, client, email):
        try:
            user = client.request("GET", f"/users/{quote(email, safe='@')}")
        except ZoomNotFound:
            raise MeetingRequestError(
                f"No Zoom user {email} on our account. Check the spelling, "
                "or schedule it under a colleague who has one.") from None
        kind = user.get("type")
        if kind != USER_TYPE_LICENSED:
            raise MeetingRequestError(
                f"{email} is a {USER_TYPE_NAMES.get(kind, kind)} Zoom user. "
                "A room can only join a meeting whose host is Licensed: "
                "assign a license, or schedule it under a licensed user.")
        status = user.get("status")
        if status and status != "active":
            raise MeetingRequestError(
                f"{email}'s Zoom account is {status}, not active.")

    def create(self, body):
        host, payload = meeting_request(
            body, self.config.timezone, local_today(self.config.timezone))
        client = self.client()
        self._check_host(client, host)
        created = client.request(
            "POST", f"/users/{quote(host, safe='@')}/meetings", body=payload)
        view = meeting_view(created, get_zone(self.config.timezone))
        view["host_email"] = view["host_email"] or host
        return view

    def get(self, meeting_id):
        try:
            # The CRC builder's own field rules, so a meeting ID read here
            # is one a destination would accept.
            meeting_id = parse_zoom_crc(
                build_zoom_crc(meeting_id))["meeting_id"]
        except DestinationError as e:
            raise MeetingRequestError(str(e)) from None
        body = self.client().request("GET", f"/meetings/{meeting_id}")
        return meeting_view(body, get_zone(self.config.timezone))
