"""District closures: one district's no-school day.

A class with closed rooms runs without them while at least two sites
(open rooms plus far ends) remain, and is cancelled otherwise.

A closure is all day, or a delayed opening with an `until` time ('HH:MM'):
then only classes starting before `until` lose the district's rooms, and a
class starting at or after it runs as scheduled (#535).

`closed_schools` maps district -> closure, where a closure is either a
reason string (all day) or {"reason", "until"} (closures_by_date's shape).
"""

import json

from .db import parse_json_list
from .destinations import KIND_EXTERNAL, expects_outside_participant

# Two sites make a class: somebody teaching and somebody taught.
MIN_SITES = 2


def school_map(devices):
    """{device name: school}; a room with no school is never closed."""
    return {d.name: d.school for d in devices if getattr(d, "school", None)}


def closable_districts(devices, excluded=()):
    """The districts a closure can name: every school except `excluded`
    (config.fleet_policy.closure_excluded_schools)."""
    return sorted({s for s in school_map(devices).values()
                   if s and s not in excluded})


def far_end_sites(row):
    """Sites that are not our rooms: the external bridge, plus each external caller."""
    if not expects_outside_participant(row):
        return 0
    sites = 1 if row.get("destination_kind") == KIND_EXTERNAL else 0
    sites += len(parse_json_list(row.get("external_sites")) or [])
    return max(1, sites)


def closure_entry(value):
    """(reason, until) of one closed_schools value; until None is all day."""
    if isinstance(value, dict):
        return (value.get("reason") or "").strip(), value.get("until") or None
    return (value or "").strip(), None


def reaches(value, start_time):
    """Does this closure take rooms out of a class starting at `start_time`?
    All day always does; a delayed opening only before its `until`."""
    until = closure_entry(value)[1]
    return until is None or (start_time or "") < until


def closure_note(closed_schools):
    """One "<school> closed [until HH:MM] (<reason>)" clause per district,
    joined by "; "."""
    parts = []
    for school in sorted(closed_schools):
        reason, until = closure_entry(closed_schools[school])
        parts.append(f"{school} closed" + (f" until {until}" if until else "")
                     + (f" ({reason})" if reason else ""))
    return "; ".join(parts)


def closure_plan(row, closed_schools, schools):
    """{closed_rooms, open_rooms, cancel, note} for one class, or None if unaffected."""
    if not closed_schools:
        return None
    start = row.get("start_time")
    active = {d: v for d, v in closed_schools.items() if reaches(v, start)}
    participants = parse_json_list(row.get("participants")) or []
    closed = [p for p in participants if schools.get(p) in active]
    if not closed:
        return None
    open_rooms = [p for p in participants if p not in closed]
    hit = {schools[p]: active[schools[p]] for p in closed}
    return {
        "closed_rooms": closed,
        "open_rooms": open_rooms,
        "cancel": len(open_rooms) + far_end_sites(row) < MIN_SITES,
        "note": closure_note(hit),
    }


def closed_rooms(row):
    """The rooms a closure took out of this occurrence, as a list."""
    return parse_json_list(row.get("closed_rooms")) or []


def open_participants(row):
    """Participants minus closed rooms; None when participants will not parse."""
    participants = parse_json_list(row.get("participants"))
    if participants is None:
        return None
    closed = set(closed_rooms(row))
    return [p for p in participants if p not in closed]


def encode_rooms(rooms):
    """The closed_rooms column value: JSON, or NULL for none."""
    return json.dumps(list(rooms)) if rooms else None


ALL_DISTRICTS = "All"


def is_all(district):
    """Blank or "all" (any case) means every district."""
    return not district or str(district).strip().lower() == "all"


def preview(rows, closed_schools, district, reason, schools, until=None):
    """{"cancelled": [...], "trimmed": [...]} for closing `district` (until
    `until` when given); writes nothing."""
    out = {"cancelled": [], "trimmed": []}
    for row in sorted(rows, key=lambda r: (r.get("start_time") or "",
                                           r.get("name") or "")):
        entry = {"name": row.get("name"), "start_time": row.get("start_time"),
                 "outside_participant_expected": expects_outside_participant(row)}
        if is_all(district):
            out["cancelled"].append({
                **entry, "closed_rooms": parse_json_list(row.get("participants")) or [],
                "open_rooms": []})
            continue
        plan = closure_plan(
            row, {**(closed_schools or {}),
                  district: {"reason": reason, "until": until}}, schools)
        if not plan or district not in {schools.get(r) for r in plan["closed_rooms"]}:
            continue
        entry.update(closed_rooms=plan["closed_rooms"], open_rooms=plan["open_rooms"])
        out["cancelled" if plan["cancel"] else "trimmed"].append(entry)
    return out


def preview_day(db, devices, date, district, reason, until=None):
    """What a no-school day (`district` None for all; `until` for a
    delayed opening) would do to the
    classes still to run on `date`: the date's occurrences if materialized,
    else the series that would produce them, minus hand cancellations."""
    # Imported here: reports imports this module.
    from .reports import series_expected_on
    rows = db.schedule.get_occurrences(date, date)
    if rows:
        rows = [o for o in rows if o["status"] == "pending"
                and o.get("ended_at") is None]
    else:
        ruled = {c["series_id"] for c in db.schedule.get_cancellations()
                 if c["date"] == date}
        rows = [s for s in series_expected_on(db.schedule.list_series(), date)
                if s["id"] not in ruled]
    existing = db.schedule.closures_by_date(date).get(date, {})
    return preview(rows, existing, district, reason, school_map(devices),
                   until)
