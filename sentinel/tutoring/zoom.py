"""The tutoring monitor's five Zoom reads, and its data minimisation.

This module is the data-minimisation boundary: participant records leave it
only as (opaque ordinal key, join, leave), and meeting reads only as start,
end and count. Names, emails, ids, addresses and `leave_reason` are dropped
here, before any caller sees them. The client itself (S2S OAuth, errors,
pagination) is sentinel/zoom.py.
"""

from urllib.parse import quote

from ..zoom import (ZoomClient, ZoomIncomplete, ZoomNotFound, ZoomNotLive, encode_meeting_uuid,
                    parse_zoom_time)


class ParticipantKeys:
    """Zoom identity -> opaque ordinal (`p0`, `p1`, ...) for one in-memory
    computation; the raw identifiers never leave this object."""

    def __init__(self):
        self._map = {}

    def key(self, record):
        # Most stable first, so a rejoin counts once: participant_user_id
        # (signed-in users), then name/email (guests; user_id is per join).
        identity = None
        value = record.get("participant_user_id")
        if value not in (None, ""):
            identity = ("participant_user_id", str(value))
        if identity is None:
            name = str(record.get("name") or record.get("user_name") or "")
            email = str(record.get("email") or record.get("user_email") or "")
            if name or email:
                identity = ("name", name, email)
        if identity is None:
            for field in ("id", "user_id", "participant_uuid"):
                value = record.get(field)
                if value not in (None, ""):
                    identity = (field, str(value))
                    break
        if identity is None:
            # Nothing to tell this record apart: count it as its own person.
            identity = ("record", len(self._map))
        if identity not in self._map:
            self._map[identity] = f"p{len(self._map)}"
        return self._map[identity]


def _segments(records, keys, *, live=False):
    """Raw participant records -> [(key, joined_at, left_at)]: the
    minimisation step. Known waiting-room records are excluded; malformed
    evidence raises before any reduced result reaches the monitor."""
    out = []
    for record in records or ():
        if not isinstance(record, dict):
            raise ZoomIncomplete("Zoom participant list contains an invalid record")
        status = record.get("status")
        if status == "in_waiting_room":
            continue
        if status not in (("in_meeting",) if live else (None, "", "in_meeting")):
            raise ZoomIncomplete("Zoom participant has an unsupported or missing status")
        joined = parse_zoom_time(record.get("join_time"))
        if joined is None:
            raise ZoomIncomplete("Zoom participant has no readable join time")
        left = parse_zoom_time(record.get("leave_time"))
        if record.get("leave_time") and (left is None or left < joined):
            raise ZoomIncomplete("Zoom participant has an unreadable or reversed leave time")
        out.append((keys.key(record), joined, left))
    return out


def _meeting_summary(body):
    """A meeting read -> start, end and participant count; nothing else."""
    count = body.get("participants_count", body.get("participants"))
    start = parse_zoom_time(body.get("start_time"))
    end = parse_zoom_time(body.get("end_time"))
    if start is None or (body.get("end_time") and (end is None or end < start)):
        raise ZoomIncomplete("Zoom meeting has unreadable or reversed times")
    return {
        "start": start,
        "end": end,
        "participants": count if type(count) is int and count >= 0 else None,
    }


class TutoringZoomClient(ZoomClient):
    """The five reads the tutoring monitor makes."""

    # -- the five reads ---------------------------------------------------

    def live_meeting(self, meeting_id):
        """Dashboard: {"start", "end", "participants"} if the meeting is
        live now, else None (a 404 cannot tell "not started" from "not ours").
        """
        try:
            body = self._get(f"/metrics/meetings/{quote(str(meeting_id))}",
                             {"type": "live"})
        except ZoomNotFound:
            return None
        return _meeting_summary(body)

    def live_participants(self, meeting_id, keys):
        """Dashboard: the live meeting's participants as anonymous
        segments, [(key, joined, left)] — `left` None while still in."""
        try:
            records = self._paged(
                f"/metrics/meetings/{quote(str(meeting_id))}/participants",
                "participants", {"type": "live"})
        except ZoomNotFound as exc:
            raise ZoomNotLive("Zoom meeting disappeared during the roster read") from exc
        return _segments(records, keys, live=True)

    def past_instances(self, meeting_id):
        """Ended instances of a meeting: [{"uuid", "start"}]. Raises
        ZoomNotFound when the meeting is not on our account."""
        body = self._get(
            f"/past_meetings/{quote(str(meeting_id))}/instances")
        if not isinstance(body.get("meetings"), list):
            raise ZoomIncomplete("Zoom returned no complete past-instance list")
        out = []
        for item in body.get("meetings") or []:
            if (not isinstance(item, dict) or not isinstance(item.get("uuid"), str)
                    or not item["uuid"] or parse_zoom_time(item.get("start_time")) is None):
                raise ZoomIncomplete("Zoom past-instance list contains an unreadable record")
            out.append({"uuid": item["uuid"],
                        "start": parse_zoom_time(item["start_time"])})
        return out

    def report_meeting(self, uuid):
        """Report: one ended instance -> {"start", "end", "participants"},
        or None while the report has not caught up (404)."""
        try:
            body = self._get(f"/report/meetings/{encode_meeting_uuid(uuid)}")
        except ZoomNotFound:
            return None
        return _meeting_summary(body)

    def report_participants(self, uuid, keys):
        """Report: one ended instance's participants as anonymous segments."""
        try:
            records = self._paged(
                f"/report/meetings/{encode_meeting_uuid(uuid)}/participants",
                "participants")
        except ZoomNotFound as exc:
            raise ZoomIncomplete("Zoom participant report is not yet available") from exc
        return _segments(records, keys)
