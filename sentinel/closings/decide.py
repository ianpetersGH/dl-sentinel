"""Shadow verdicts and their impact. Pure, apart from `schedule_rows`, which
only reads the schedule.

A sighting's columns come from `sighting_fields`. After each pass the open
sightings are folded into one verdict per (district, school date) by
`fold`, and each verdict's impact is worked out with closures.closure_plan,
the same rule a real closure uses. Nothing here writes.
"""

import re
from datetime import datetime

from .. import closures
from ..db import parse_json_list
from . import names, parse
from .sources import BY_ID, KIND_CONFIRM, KIND_CONTEXT

# Most to least drastic, for picking the verdict a district shows.
_RANK = {parse.WOULD_CLOSE: 3, parse.WOULD_DELAY: 2,
         parse.WOULD_DISMISS_EARLY: 1}
_CLOSINGISH = ("closed", "closing", "closure", "delay", "delayed",
               "early dismissal", "dismiss", "snow day", "remote learning",
               "no school", "cancel")


def sighting_fields(source_id, entry, first_seen_utc, *, tz, lookup,
                    districts, is_school_day, harmless=()):
    """The parsed columns of a new sighting: match, status, scope, date and
    verdict. `first_seen_utc` is an aware-UTC ISO string."""
    source = BY_ID.get(source_id)
    seen_local = datetime.fromisoformat(first_seen_utc).astimezone(tz)
    today = seen_local.date()
    if source is not None and source.kind == KIND_CONTEXT:
        return {"district": None, "match_kind": "none", "status": parse.OTHER,
                "scope": None, "qualifiers": None, "provisional": 0,
                "applies_date": today.isoformat(), "date_basis": "today",
                "date_conflict": 0, "verdict": parse.IGNORE,
                "verdict_reason": "weather context only"}
    if source is not None and source.kind == KIND_CONFIRM:
        text = f"{entry['name']} {entry['status']}".lower()
        looks = any(w in text for w in _CLOSINGISH)
        day = re.search(r"\b(monday|tuesday|wednesday|thursday|friday)\b",
                        entry["name"].lower())
        weekday = parse.WEEKDAYS.index(day.group(1)) if day else None
        when, basis = parse.applies_date(weekday, seen_local, is_school_day)
        return {"district": source.district, "match_kind": "site",
                "status": _site_status(text) if looks else parse.OTHER,
                "scope": None, "qualifiers": None, "provisional": 0,
                "applies_date": when.isoformat(), "date_basis": basis,
                "date_conflict": 0, "verdict": parse.IGNORE,
                "verdict_reason": ("district site popup mentions a closing; "
                                   "confirmation only") if looks else
                                  "district site popup; confirmation only"}

    matched, kind = names.match(entry["name"], lookup, districts)
    p = parse.parse_status(entry["status"], harmless)
    when, basis = parse.applies_date(
        p["weekday"], seen_local, is_school_day,
        early_at=p["at_time"] if p["status"] == parse.EARLY else None)
    exp = parse.parse_expires(entry.get("expires"))
    verdict, reason = parse.verdict_for(p, bool(matched), when, today,
                                        entry.get("expires"))
    return {"district": ", ".join(matched) or None, "match_kind": kind,
            "status": p["status"], "delay_hours": p["delay_hours"],
            "at_time": p["at_time"], "scope": p["scope"],
            "qualifiers": "; ".join(p["qualifiers"]) or None,
            "provisional": int(p["provisional"]),
            "applies_date": when.isoformat(), "date_basis": basis,
            "date_conflict": int(parse.date_conflict(exp, when)),
            "verdict": verdict, "verdict_reason": reason}


def _site_status(text):
    """A district popup's gist, by keyword: a confirmation, never a verdict."""
    if "early dismissal" in text or "dismiss" in text:
        return parse.EARLY
    if "delay" in text:
        return parse.DELAYED
    if "remote" in text:
        return parse.REMOTE
    return parse.CLOSED


def split_districts(value):
    return [d.strip() for d in (value or "").split(",") if d.strip()]


def until_for(sighting, delay_base):
    """The time a delay or early dismissal is read as, or None."""
    if sighting["verdict"] == parse.WOULD_DELAY:
        if sighting.get("at_time"):
            return sighting["at_time"]
        if sighting.get("delay_hours") is not None:
            return parse.add_hours(delay_base, sighting["delay_hours"])
    if sighting["verdict"] == parse.WOULD_DISMISS_EARLY:
        return sighting.get("at_time")
    return None


def fold(open_sightings, delay_base):
    """{(district, date): {verdict, until_time, sighting_ids}} from the open
    decision-source sightings. Agreement gives that verdict; any review, or
    two different verdicts or times, gives review."""
    groups = {}
    for s in open_sightings:
        if s["verdict"] == parse.IGNORE:
            continue
        for district in split_districts(s["district"]):
            groups.setdefault((district, s["applies_date"]), []).append(s)
    out = {}
    for key, rows in groups.items():
        verdicts = {(r["verdict"], until_for(r, delay_base)) for r in rows}
        ids = sorted(r["id"] for r in rows)
        if len(verdicts) == 1:
            verdict, until = next(iter(verdicts))
        else:
            verdict, until = parse.REVIEW, None
        out[key] = {"verdict": verdict, "until_time": until,
                    "sighting_ids": ids}
    return out


def schedule_rows(db, date):
    """The classes still to run on `date`, as closures.preview_day reads
    them: the date's pending occurrences if materialized, else the series
    that would produce them minus hand cancellations. Read-only."""
    from ..reports import series_expected_on
    rows = db.schedule.get_occurrences(date, date)
    if rows:
        return [o for o in rows if o["status"] == "pending"
                and o.get("ended_at") is None]
    ruled = {c["series_id"] for c in db.schedule.get_cancellations()
             if c["date"] == date}
    return [s for s in series_expected_on(db.schedule.list_series(), date)
            if s["id"] not in ruled]


def impact(rows, district, verdict, until, schools, closed_schools=None):
    """{"cancelled": [...], "trimmed": [...], "listed": [...]} for one
    verdict. Each entry names the class, its start, and the occurrence id
    (or series id when not yet materialized).

    would_close: what closing the district would cancel or trim.
    would_delay: what a delayed opening until `until` would cancel or trim
    (closure_plan's own rule: classes starting before `until`).
    would_dismiss_early: classes with the district's rooms ending after
    `until`, listed only.
    """
    out = {"cancelled": [], "trimmed": [], "listed": []}
    if verdict not in _RANK:
        return out
    for row in sorted(rows, key=lambda r: (r.get("start_time") or "",
                                           r.get("name") or "")):
        entry = {"name": row.get("name"), "start_time": row.get("start_time"),
                 "outside_participant_expected": closures.expects_outside_participant(row),
                 "end_time": row.get("end_time"),
                 "occurrence_id": row.get("occurrence_id"),
                 "series_id": row.get("series_id", row.get("id"))}
        if verdict == parse.WOULD_DISMISS_EARLY:
            rooms = [p for p in (parse_json_list(
                row.get("participants")) or []) if schools.get(p) == district]
            if rooms and until and (row.get("end_time") or "") > until:
                out["listed"].append({**entry, "rooms": rooms})
            continue
        shadow = {"reason": "shadow",
                  "until": until if verdict == parse.WOULD_DELAY else None}
        plan = closures.closure_plan(
            row, {**(closed_schools or {}), district: shadow}, schools)
        if not plan or district not in {schools.get(r)
                                        for r in plan["closed_rooms"]}:
            continue
        entry.update(closed_rooms=plan["closed_rooms"],
                     open_rooms=plan["open_rooms"])
        out["cancelled" if plan["cancel"] else "trimmed"].append(entry)
    return out


def before_deadline(now_local, date_str, deadline_hhmm):
    """Was `now_local` before `deadline_hhmm` on `date_str`?"""
    stamp = f"{date_str}T{deadline_hhmm}"
    return now_local.strftime("%Y-%m-%dT%H:%M") < stamp


VERDICT_WORDS = {
    parse.WOULD_CLOSE: "would close",
    parse.WOULD_DELAY: "would delay",
    parse.WOULD_DISMISS_EARLY: "would dismiss early",
    parse.REVIEW: "needs review",
    parse.WITHDRAWN: "withdrawn",
}


def to_enter(district, date, verdict, until):
    """The closure an operator would enter for this verdict, as one
    sentence, or None when there is nothing to enter."""
    if verdict == parse.WOULD_CLOSE:
        return (f"To act, add a no-school day for {district} on {date} "
                f"(all day).")
    if verdict == parse.WOULD_DELAY and until:
        return (f"To act, add a no-school day for {district} on {date} "
                f"with until {until}: classes starting before {until} "
                f"run without {district}, later ones as scheduled.")
    if verdict == parse.WOULD_DISMISS_EARLY:
        return ("Early dismissal has no closure type yet; cancel the "
                "listed occurrences by hand if needed.")
    return None


def impact_lines(imp):
    """Impact as short text lines for an alert message."""
    lines = []
    for label, key in (("cancel", "cancelled"), ("trim", "trimmed"),
                       ("listed", "listed")):
        for e in imp.get(key) or []:
            ref = (f"occ {e['occurrence_id']}" if e.get("occurrence_id")
                   else f"series {e.get('series_id')}")
            lines.append(f"{label}: {e['name']} {e['start_time']} ({ref})")
    return lines
