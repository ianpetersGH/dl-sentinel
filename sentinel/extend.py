"""Extending a running class: validate a new end time and write it onto the occurrence.

Everything downstream reads the end through `occurrence_window`, so nothing
here touches a codec. Extensions accumulate against one cap measured from the
originally scheduled end.
"""

from datetime import datetime, timedelta

from .conflicts import find_occurrence_conflict
from .constants import EXTENSION_CAP_SEC, LIVE_OCCURRENCE_STATUSES
from .closures import open_participants
from .destinations import destination_keys
from .timeutil import now_utc, occurrence_window, parse_local, store_utc


class ExtensionRefused(Exception):
    """A refusal shown to the operator; `conflict` selects 409 over 400."""

    def __init__(self, message, conflict=False):
        super().__init__(message)
        self.conflict = conflict


def plan_extension(db, occ, new_end_time, tz, cap_sec=EXTENSION_CAP_SEC):
    """Validate a new end time; return `(starts_at_utc, ends_at_utc, extended_by_sec, new_end_local)`.
    Raises ExtensionRefused. Writes nothing."""
    if occ["status"] not in LIVE_OCCURRENCE_STATUSES or occ.get("ended_at"):
        raise ExtensionRefused(
            f"That class is {occ['status']}, not running — there is nothing "
            f"to extend.", conflict=True)

    try:
        starts, ends = occurrence_window(occ, tz)
    except ValueError as e:
        raise ExtensionRefused(f"That class has an unusable time window ({e}).") from e
    if ends <= now_utc():
        raise ExtensionRefused(
            "That class is past its end and is being hung up — nothing was "
            "changed.", conflict=True)

    # The day the class ends on, which differs from its date across midnight.
    end_local = ends.astimezone(tz)
    try:
        new_end, _ = parse_local(end_local.strftime("%Y-%m-%d"), new_end_time, tz)
    except (TypeError, ValueError):
        raise ExtensionRefused(f"'{new_end_time}' is not a time of day (HH:MM).") from None

    if new_end <= ends:
        raise ExtensionRefused(
            f"That class already runs until "
            f"{end_local.strftime('%H:%M')} — pick a later time. (An end time "
            f"after midnight cannot be set from here.)")

    already = int(occ.get("extended_by_sec") or 0)
    original_end = ends - timedelta(seconds=already)
    total = int((new_end - original_end).total_seconds())
    if total > cap_sec:
        latest = (original_end + timedelta(seconds=cap_sec)).astimezone(tz)
        raise ExtensionRefused(
            f"A class can run at most {cap_sec // 60} minutes past its "
            f"scheduled end. The latest this one can go is "
            f"{latest.strftime('%H:%M')}"
            + (f" (already extended by {already // 60} minute(s))."
               if already else "."))

    # Only the new stretch is checked; the class overlaps its own window.
    conflict = find_occurrence_conflict(
        _neighbours(db, occ),
        occurrence_id=occ["occurrence_id"],
        vmr_alias=occ.get("vmr_alias"),
        destination_keys=_destinations(db, occ),
        participants=open_participants(occ) or [],
        from_utc=ends,
        to_utc=new_end,
        window_fn=lambda row: occurrence_window(row, tz),
    )
    if conflict:
        raise ExtensionRefused(
            f"Cannot run until {new_end.astimezone(tz).strftime('%H:%M')}: "
            f"{conflict}.", conflict=True)

    return store_utc(starts), store_utc(new_end), total, new_end.astimezone(tz)


def extend_occurrence(db, occ, new_end_time, tz, cap_sec=EXTENSION_CAP_SEC,
                      log_fn=None):
    """Push one occurrence's end to `new_end_time` ('HH:MM', local); return the new local end."""
    starts_at, ends_at, total, new_end_local = plan_extension(
        db, occ, new_end_time, tz, cap_sec=cap_sec)
    _, current_end = occurrence_window(occ, tz)

    if not db.schedule.extend_occurrence(occ["occurrence_id"], starts_at, ends_at, total,
                                         current_end, now_utc):
        # The guarded UPDATE matched nothing: torn down, ended or re-extended meanwhile.
        raise ExtensionRefused(
            "That class stopped running while the extension was being "
            "checked — nothing was changed.", conflict=True)

    if log_fn:
        log_fn(f"Class board: {occ['name']} ({occ['date']}) extended to "
               f"{new_end_local.strftime('%H:%M')} "
               f"({total // 60} minute(s) past its scheduled end)")
    return new_end_local


def _destinations(db, occ):
    """`{key: label}` for what this occurrence occupies, named for the operator."""
    labels = {}
    for key in destination_keys(occ):
        if key.startswith("ext:"):
            row = db.schedule.get_external_destination(
                occ.get("external_destination_id"))
            # None lets conflicts fall back to the id of a deleted row.
            labels[key] = f"External room {row['name']}" if row else None
        else:
            labels[key] = f"VMR alias {occ.get('vmr_alias')}"
    return labels


def _neighbours(db, occ):
    """Occurrences that could be in the way: this day and the next."""
    return db.schedule.get_occurrences(occ["date"], _next_date(occ["date"]))


def _next_date(date_str):
    day = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)
    return day.strftime("%Y-%m-%d")
