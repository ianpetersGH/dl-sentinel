"""When prod may be upgraded (#551, the operator 2026-11-30).

Open when no class is on air, none starts within `no_class_within_min`,
and either today's last class has ended (the window then runs to
`morning_cutoff` the next morning) or today has no classes. Tutoring is
not a constraint. Cancelled and paused classes do not count.
"""

from datetime import datetime, timedelta

NOT_COUNTED = ("cancelled", "paused")


def evaluate(classes, now, morning_cutoff="07:00", no_class_within_min=30):
    """`classes`: today's (and any still-running) classes as dicts with
    name, status, start, end (naive local datetimes), live (bool),
    paused (bool). `now`: naive local. Returns
    {"open", "reason", "next_open"} with next_open an ISO string or None."""
    counted = [c for c in classes
               if c.get("status") not in NOT_COUNTED and not c.get("paused")]
    live = [c for c in counted if c.get("live")]
    if live:
        last_end = max(c["end"] for c in live)
        return _closed(f"{live[0]['name']} is on air", last_end)

    soon = [c for c in counted
            if c["start"] > now
            and c["start"] - now <= timedelta(minutes=no_class_within_min)]
    if soon:
        first = min(soon, key=lambda c: c["start"])
        return _closed(f"{first['name']} starts at "
                       f"{first['start']:%H:%M}, within "
                       f"{no_class_within_min} min",
                       max(c["end"] for c in counted))

    cutoff = datetime.combine(now.date(), _hhmm(morning_cutoff))
    if now < cutoff:
        return {"open": True, "next_open": None,
                "reason": f"before {morning_cutoff}, ahead of the school day"}

    today = [c for c in counted if c["start"].date() == now.date()]
    if not today:
        return {"open": True, "next_open": None, "reason": "no classes today"}
    last_end = max(c["end"] for c in today)
    if last_end <= now:
        return {"open": True, "next_open": None,
                "reason": f"today's last class ended {last_end:%H:%M}"}
    return _closed(f"classes run until {last_end:%H:%M} today", last_end)


def _closed(reason, next_open):
    return {"open": False, "reason": reason,
            "next_open": next_open.isoformat(timespec="minutes")
            if next_open else None}


def _hhmm(text):
    return datetime.strptime(text, "%H:%M").time()


def classes_from_db(db, tz, now_utc, live_statuses):
    """Today's classes (and yesterday's still on air) for evaluate()."""
    from ..timeutil import occurrence_window
    local_now = now_utc.astimezone(tz)
    today = local_now.strftime("%Y-%m-%d")
    yesterday = (local_now - timedelta(days=1)).strftime("%Y-%m-%d")
    out = []
    for occ in db.schedule.get_occurrences(yesterday, today):
        try:
            start, end = occurrence_window(occ, tz)
        except ValueError:
            continue
        live = (occ.get("status") in live_statuses
                and not occ.get("ended_at"))
        if occ["date"] != today and not live:
            continue
        out.append({"name": occ.get("name") or f"occurrence {occ.get('occurrence_id')}",
                    "status": occ.get("status"),
                    "paused": bool(occ.get("paused")),
                    "live": live,
                    "start": start.astimezone(tz).replace(tzinfo=None),
                    "end": end.astimezone(tz).replace(tzinfo=None)})
    return out
