"""Local wall-clock <-> UTC conversion. A time in the spring-forward gap is
NONEXISTENT; one in the fall-back hour is AMBIGUOUS and takes the first pass."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


DEFAULT_TIMEZONE = "America/New_York"

NONEXISTENT = "nonexistent"
AMBIGUOUS = "ambiguous"


def get_zone(name=DEFAULT_TIMEZONE):
    """Resolve a zone name, falling back to the default; never raises."""
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def local_to_utc(naive_local, tz):
    """Naive local datetime -> (aware UTC datetime, None | NONEXISTENT | AMBIGUOUS)."""
    aware = naive_local.replace(tzinfo=tz)
    anomaly = None

    other = aware.replace(fold=1 - aware.fold)
    if aware.utcoffset() != other.utcoffset():
        anomaly = AMBIGUOUS

    # Only a time inside the spring-forward gap fails to round-trip.
    round_tripped = aware.astimezone(timezone.utc).astimezone(tz)
    if round_tripped.replace(tzinfo=None) != naive_local:
        anomaly = NONEXISTENT

    return aware.astimezone(timezone.utc), anomaly


def parse_local(date_str, time_str, tz):
    """'YYYY-MM-DD' + 'HH:MM' in tz -> (utc_datetime, anomaly)."""
    naive = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    return local_to_utc(naive, tz)


def to_utc_aware(value):
    """Coerce a datetime to aware UTC; a naive value is read as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_stored_utc(value):
    """Read an ISO timestamp written by store_utc back into aware UTC."""
    if not value:
        return None
    try:
        return to_utc_aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def store_utc(dt):
    """Serialize an aware datetime for the database, always in UTC."""
    return to_utc_aware(dt).isoformat()


def parse_observed_utc(value):
    """An observed offset-bearing instant. Naive legacy observations stay unknown.

    Unlike starts_at_utc schedule columns, historical call timestamps were
    host-local and did not record a zone or fold. Do not reinterpret them as UTC.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    try:
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except OverflowError:
        return None


def observation_date(value, tz):
    """(calendar date, time basis) for filtering observed call history.

    Aware instants use the configured zone. Legacy naive records retain their
    recorded date, explicitly without claiming that it was in that zone.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None, "invalid"
    if parsed.tzinfo is None:
        return parsed.date().isoformat(), "legacy_local_unknown"
    try:
        return parsed.astimezone(tz).date().isoformat(), "offset_recorded"
    except OverflowError:
        return None, "invalid"



def observation_order_key(value, tz):
    """Date order with exact instants first within a mixed legacy day.

    Legacy records have no trustworthy within-day ordering against instants;
    keep them together after the offset-bearing evidence for that date.
    """
    day, _basis = observation_date(value, tz)
    instant = parse_observed_utc(value)
    return day or "", instant is not None, instant.isoformat() if instant else ""


def occurrence_window(occ, tz):
    """One occurrence's stored (start, end) in UTC.
    Raises ValueError if either is missing or the window does not run forwards."""
    start = parse_stored_utc(occ.get("starts_at_utc"))
    end = parse_stored_utc(occ.get("ends_at_utc"))
    if start is None or end is None:
        raise ValueError("occurrence has no stored window")
    if end <= start:
        raise ValueError("end time is not after start time")
    return start, end


def now_utc():
    return datetime.now(timezone.utc)


def local_today_in(tz):
    """Today's date string in `tz`, not the host's zone."""
    return now_utc().astimezone(tz).strftime("%Y-%m-%d")


def local_today(timezone_name):
    """local_today_in, for callers that only have the zone name string."""
    return local_today_in(get_zone(timezone_name))


def age_seconds(ts, now):
    """Elapsed seconds from an offset-bearing timestamp, or unknown.

    Historical naive timestamps have no recoverable zone or DST fold. Never
    assign them today's host offset. `now` is a live clock observation; a
    naive value keeps the existing host-local clock-injection convention.
    A future timestamp is also unknown after a clock correction.
    """
    if not ts:
        return None
    try:
        when = datetime.fromisoformat(ts)
        if when.tzinfo is None:
            return None
        seconds = (now.astimezone(timezone.utc)
                   - when.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def hhmm_to_minutes(value):
    """'HH:MM' (or 'H:MM', whitespace allowed) -> minutes past midnight, or None."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hours, minutes = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return hours * 60 + minutes


def local_minutes(utc_iso, tz):
    """Minutes past local midnight for a stored UTC instant, or None."""
    stored = parse_stored_utc(utc_iso)
    if stored is None:
        return None
    local = stored.astimezone(tz)
    return local.hour * 60 + local.minute


def format_age(delta: timedelta) -> str:
    """Format a timedelta as a short age string: '47m', '2h14m', '3d2h'."""
    total_sec = max(0, int(delta.total_seconds()))
    total_min = total_sec // 60
    if total_min < 1:
        return "<1m"
    if total_min < 60:
        return f"{total_min}m"
    hours, minutes = divmod(total_min, 60)
    if hours < 24:
        return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours}h" if hours else f"{days}d"
