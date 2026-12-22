"""Schedule conflicts: bookings that overlap in time and share a room or destination key."""

import json
from collections.abc import Mapping

from .closures import open_participants
from .destinations import destination_keys as _destination_keys


def _describe_key(key):
    """A label for a key whose owner supplied none."""
    return (f"External room {key[4:]}" if key.startswith("ext:")
            else f"VMR alias {key[4:]}")


def _subject_destinations(vmr_alias, destination_keys):
    """`{key: label}` for the booking being checked; None derives them from `vmr_alias`."""
    if destination_keys is None:
        return {key: f"VMR alias {vmr_alias}"
                for key in _destination_keys({"vmr_alias": vmr_alias})}
    if isinstance(destination_keys, Mapping):
        return {key: (label or _describe_key(key))
                for key, label in destination_keys.items()}
    return {key: _describe_key(key) for key in destination_keys}


def _collision(subject, other_keys):
    """The label for the first (sorted) key both bookings share, or None."""
    matched = sorted(subject.keys() & other_keys)
    return subject[matched[0]] if matched else None


def find_conflict(series_list, exclude_id, vmr_alias, start_time, end_time,
                  days, start_date, end_date, participants, *,
                  destination_keys):
    """A conflict description, or None; pure over `series_list` so imports can check unwritten rows."""
    subject = _subject_destinations(vmr_alias, destination_keys)
    days_set = set(int(d) for d in days.split(",") if d.strip())
    parts_set = set(participants)

    for s in series_list:
        if exclude_id is not None and s["id"] == exclude_id:
            continue

        if start_date > s["end_date"] or end_date < s["start_date"]:
            continue

        if start_time >= s["end_time"] or end_time <= s["start_time"]:
            continue

        s_days_set = set(int(d) for d in s["days_of_week"].split(",") if d.strip())
        if not (days_set & s_days_set):
            continue

        # Compare key sets, not aliases: a direct-external series stores ''
        # as its alias and claims no conference key.
        collision = _collision(subject, _destination_keys(s))
        if collision:
            return f"Conflict: {collision} is already used by series '{s['name']}' at this time."

        s_parts_set = set(json.loads(s["participants"]))
        overlap_parts = parts_set & s_parts_set
        if overlap_parts:
            return f"Conflict: Rooms {', '.join(overlap_parts)} are already scheduled in series '{s['name']}' at this time."

    return None


def find_occurrence_conflict(occurrences, occurrence_id, vmr_alias,
                             participants, from_utc, to_utc, window_fn, *,
                             destination_keys):
    """What the interval (from_utc, to_utc] would collide with, or None.

    Works on occurrences rather than series, so cancellations, one-offs and
    extended neighbours are seen as they are. `window_fn(occ)` returns the
    occurrence's (start, end) UTC instants.
    """
    subject = _subject_destinations(vmr_alias, destination_keys)
    parts_set = set(participants)
    for occ in occurrences:
        if occ["occurrence_id"] == occurrence_id:
            continue
        if occ.get("ended_at") is not None:
            continue
        try:
            other_start, other_end = window_fn(occ)
        except (TypeError, ValueError):
            # Unusable window: skipped, as the scheduler does.
            continue
        # Back-to-back bookings touch without conflicting.
        if other_start >= to_utc or other_end <= from_utc:
            continue

        collision = _collision(subject, _destination_keys(occ))
        if collision:
            return (f"{collision} is already booked by "
                    f"'{occ['name']}' at {occ['start_time']}")
        # Rooms a closure left out of that class are not in the way.
        overlap = parts_set & set(open_participants(occ) or [])
        if overlap:
            return (f"{', '.join(sorted(overlap))} "
                    f"{'is' if len(overlap) == 1 else 'are'} booked for "
                    f"'{occ['name']}' at {occ['start_time']}")
    return None


def check_conflict(db, exclude_id, vmr_alias, start_time, end_time, days,
                   start_date, end_date, participants, *,
                   destination_keys):
    """find_conflict against everything currently scheduled."""
    return find_conflict(db.schedule.list_series(), exclude_id, vmr_alias, start_time,
                         end_time, days, start_date, end_date, participants,
                         destination_keys=destination_keys)
