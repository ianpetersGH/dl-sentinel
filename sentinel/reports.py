"""Report query layer: pure functions of (db, config, from_date, to_date,
scope[, group]) with no clock reads, so the page and its CSV share one path.

Each report returns "rows" and "columns" (to_csv() needs only those), plus
"totals" or "summary" where it has headline numbers. Scope is (kind, value)
with kind in ("room", "school", "series"), or None for all. Occurrence-based
reports scope by a series' current participants; leg-based reports scope by
call_legs.school, frozen at dial time.
"""

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from .closures import closed_rooms, open_participants
from .constants import (
    CANCELLED_OCCURRENCE_STATUS,
    LIVE_OCCURRENCE_STATUSES,
    NOTE_PEXIP_DIALOUT,
    NOTE_RECOVERED,
)
from .orchestrator import LEG_FAILED
from .stores.calls import recorded_drop_count
from .timeutil import get_zone, local_today, observation_date, observation_order_key, parse_observed_utc, parse_stored_utc

ON_TIME_GRACE_SEC = 60            # every room connected within this of the start

def finished_occurrence(occ):
    """Terminal outcomes, with explicit ending evidence for dual-use states.

    Completed/missed were terminal before ended_at existed. Degraded/failed
    also describe live classes, so legacy rows without that marker remain
    unfinished instead of inventing a historical ending.
    """
    return (occ["status"] in ("completed", "missed")
            or occ["status"] in ("degraded", "failed") and bool(occ.get("ended_at")))


def unfinished_occurrence(occ):
    return (not occ.get("ended_at")
            and occ["status"] in ("pending", *LIVE_OCCURRENCE_STATUSES))

# Event kinds recorded durably for the error and self-report reports.
ERROR_EVENT_KINDS = (
    "teardown_failed", "vmr_provisioning_failed", "vmr_reconciliation_failed",
    "clock_jump", "scheduler_oversleep",
)
SELF_REPORT_EVENT_KINDS = ("service_downtime", "watchdog_alert")


def parse_scope(kind, value):
    """(kind, value) for a report call, or None for "all". Raises ValueError
    on an unknown kind, so the web layer can turn that into a 400."""
    if not kind or kind == "all":
        return None
    if kind not in ("room", "school", "series"):
        raise ValueError(f"unknown scope: {kind}")
    if value is None or value == "":
        raise ValueError(f"scope={kind} needs a value")
    return (kind, value)


def to_csv(result):
    """A report result's "rows" as CSV text, using "columns" for the header
    and column order — the same data the JSON response carries, so the page
    and the spreadsheet cannot disagree."""
    import csv
    import io
    columns = result.get("columns") or (list(result["rows"][0].keys())
                                        if result["rows"] else [])
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in result["rows"]:
        writer.writerow(row)
    return buf.getvalue()


# -- scope helpers ----------------------------------------------------

def _device_schools(config):
    return {d.name: d.school for d in config.devices}


def _matches_scope(scope, schools, entity_id, participants_json):
    kind, value = scope
    if kind == "series":
        return str(entity_id) == str(value)
    participants = json.loads(participants_json)
    if kind == "room":
        return value in participants
    if kind == "school":
        return any(schools.get(p) == value for p in participants)
    return True


def _occurrence_matches_scope(o, scope, schools):
    return _matches_scope(scope, schools, o["series_id"], o["participants"])


def _scoped_occurrences(db, config, from_date, to_date, scope):
    occs = db.schedule.get_occurrences(from_date, to_date)
    if not scope:
        return occs
    schools = _device_schools(config)
    return [o for o in occs if _occurrence_matches_scope(o, scope, schools)]


def _leg_matches_scope(leg, scope):
    kind, value = scope
    if kind == "room":
        return leg["device_name"] == value
    if kind == "school":
        return leg.get("school") == value
    if kind == "series":
        return leg.get("series_id") is not None and str(leg["series_id"]) == str(value)
    return True


def _scoped_legs(legs, scope):
    if not scope:
        return legs
    return [leg for leg in legs if _leg_matches_scope(leg, scope)]


def _scoped_daily_stats(rows, scope):
    """daily_room_stats scope support: room/school only; "series" is a
    no-op, since a room's uptime is not tied to a class."""
    if not scope:
        return rows
    kind, value = scope
    if kind == "room":
        return [r for r in rows if r["device_name"] == value]
    if kind == "school":
        return [r for r in rows if r.get("school") == value]
    return rows


# -- 5.1 class delivery -------------------------------------------------

def _delivery_counts(occs):
    counts = {"scheduled": len(occs), "clean": 0, "degraded": 0,
             "failed": 0, "missed": 0}
    for o in occs:
        if o["status"] == "completed":
            counts["clean"] += 1
        elif o["status"] in counts:
            counts[o["status"]] += 1
    denom = counts["scheduled"]
    counts["success_rate"] = (round(100.0 * (counts["clean"] + counts["degraded"])
                                    / denom, 1) if denom else None)
    counts["clean_rate"] = round(100.0 * counts["clean"] / denom, 1) if denom else None
    return counts


def _group_keys(o, group, config):
    if group == "school":
        participants = json.loads(o["participants"])
        schools = _device_schools(config)
        return sorted({schools.get(p, "Unassigned") for p in participants})
    if group == "week":
        d = datetime.strptime(o["date"], "%Y-%m-%d")
        return [(d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")]
    if group == "month":
        return [o["date"][:7]]
    if group == "series":
        return [o["name"]]
    return [o["date"]]     # "day", the default


def series_expected_on(series_rows, date_str):
    """Series whose own schedule would have produced an occurrence on this
    date (Materializer._expand's rule), excluding series retired before it.
    Used to count what an exception day cancelled, since those rows are gone.
    """
    weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()
    out = []
    for s in series_rows:
        if s.get("paused"):
            continue
        deactivated_at = s.get("deactivated_at")
        if deactivated_at and deactivated_at < date_str:
            continue
        days = {int(d) for d in s["days_of_week"].split(",") if d.strip()}
        if weekday in days and s["start_date"] <= date_str <= s["end_date"]:
            out.append(s)
    return out


def cancelled_by_exceptions(db, from_date, to_date, config=None, scope=None):
    """{date: {"reason": str, "cancelled": int}} for every exception day in
    range. Pass config and scope to count only the scoped series' classes."""
    exceptions = db.schedule.get_exception_days(since_date=from_date)
    exceptions = {d: r for d, r in exceptions.items() if d <= to_date}
    if not exceptions:
        return {}
    series_rows = db.schedule.list_series(include_inactive=True)
    if scope and config:
        schools = _device_schools(config)
        series_rows = [s for s in series_rows
                       if _matches_scope(scope, schools, s["id"], s["participants"])]
    occurrences = db.schedule.get_occurrences(from_date, to_date)
    # A cancelled row did not run, so it counts as absent here.
    existing = {(o["series_id"], o["date"]) for o in occurrences
                if o["status"] != CANCELLED_OCCURRENCE_STATUS}
    result = {}
    for date_str, reason in exceptions.items():
        expected = series_expected_on(series_rows, date_str)
        cancelled = sum(1 for s in expected if (s["id"], date_str) not in existing)
        result[date_str] = {"reason": reason, "cancelled": cancelled}
    return result


def cancelled_by_rule(db, from_date, to_date, config=None, scope=None):
    """How many classes were called off one at a time in range.

    Counted from the `cancellations` rules, the durable record. A rule on an
    exception day is not counted (the exception already counts it). Scope
    and retired series follow cancelled_by_exceptions.
    """
    rules = [c for c in db.schedule.get_cancellations(since_date=from_date)
             if c["date"] <= to_date]
    if not rules:
        return 0
    exceptions = db.schedule.get_exception_days(since_date=from_date)
    series_rows = db.schedule.list_series(include_inactive=True)
    if scope and config:
        schools = _device_schools(config)
        series_rows = [s for s in series_rows
                       if _matches_scope(scope, schools, s["id"], s["participants"])]

    expected_by_date = {}
    count = 0
    for rule in rules:
        date_str = rule["date"]
        if date_str in exceptions:
            continue
        if date_str not in expected_by_date:
            expected_by_date[date_str] = {
                s["id"] for s in series_expected_on(series_rows, date_str)}
        if rule["series_id"] in expected_by_date[date_str]:
            count += 1
    return count


def cancelled_by_closure(db, from_date, to_date, config=None, scope=None):
    """Classes a district closure called off outright, counted from the
    occurrence rows. A class also cancelled by hand is left to
    cancelled_by_rule."""
    occs = [o for o in _scoped_occurrences(db, config, from_date, to_date, scope)
            if o.get("closure_cancelled")]
    if not occs:
        return 0
    ruled = {(c["series_id"], c["date"])
             for c in db.schedule.get_cancellations(since_date=from_date)}
    return sum(1 for o in occs if (o["series_id"], o["date"]) not in ruled)


def class_delivery(db, config, from_date, to_date, scope=None, group="day"):
    occs = _scoped_occurrences(db, config, from_date, to_date, scope)
    still_to_run = sum(1 for o in occs if unfinished_occurrence(o))
    resolved = [o for o in occs if finished_occurrence(o)]

    totals = _delivery_counts(resolved)
    totals["still_to_run"] = still_to_run
    # Exception days and single-class cancellations never overlap.
    totals["cancelled"] = sum(
        v["cancelled"] for v in
        cancelled_by_exceptions(db, from_date, to_date, config, scope).values())
    totals["cancelled"] += cancelled_by_rule(db, from_date, to_date, config, scope)
    totals["cancelled"] += cancelled_by_closure(db, from_date, to_date, config, scope)

    buckets = defaultdict(list)
    for o in resolved:
        for key in _group_keys(o, group, config):
            buckets[key].append(o)

    rows = []
    for key in sorted(buckets):
        rows.append({"group": key, **_delivery_counts(buckets[key])})

    return {
        "totals": totals,
        "rows": rows,
        "columns": ["group", "scheduled", "clean", "degraded", "failed",
                   "missed", "success_rate", "clean_rate"],
        "group": group,
    }


# -- shared: time-to-all-connected (5.2, 5.3) ---------------------------

def _leg_time_to_utc(ts_str, tz):
    return parse_observed_utc(ts_str)


def _connect_timing(o, legs, tz):
    start = parse_stored_utc(o["starts_at_utc"])
    complete = bool(legs) and all(leg.get("connected_at") for leg in legs)
    connected_times = [_leg_time_to_utc(leg.get("connected_at"), tz) for leg in legs]
    timing_unknown = complete and any(t is None for t in connected_times)
    if not complete or timing_unknown:
        return {
            "occurrence_id": o["occurrence_id"], "date": o["date"],
            "name": o["name"], "scheduled_start": start.isoformat(),
            "first_connected": None, "last_connected": None,
            "seconds_to_all_connected": None, "on_time": None,
            "room_count": len(legs), "never_completed_the_set": not complete,
            "timing_unknown": timing_unknown,
        }
    first_c, last_c = min(connected_times), max(connected_times)
    seconds = (last_c - start).total_seconds()
    return {
        "occurrence_id": o["occurrence_id"], "date": o["date"],
        "name": o["name"], "scheduled_start": start.isoformat(),
        "first_connected": first_c.isoformat(), "last_connected": last_c.isoformat(),
        "seconds_to_all_connected": seconds,
        "on_time": seconds <= ON_TIME_GRACE_SEC, "room_count": len(legs),
        "never_completed_the_set": False, "timing_unknown": False,
    }


def _percentile(sorted_values, pct):
    if not sorted_values:
        return None
    k = max(0, min(len(sorted_values) - 1,
                   int(round(pct / 100 * (len(sorted_values) - 1)))))
    return sorted_values[k]


def _legs_by_occurrence(legs):
    by_occ = defaultdict(list)
    for leg in legs:
        if leg.get("occurrence_id") is not None:
            by_occ[leg["occurrence_id"]].append(leg)
    return by_occ


# -- 5.2 per-series reliability ------------------------------------------

def series_reliability(db, config, from_date, to_date, scope=None):
    occs = _scoped_occurrences(db, config, from_date, to_date, scope)
    resolved = [o for o in occs if finished_occurrence(o)]
    by_series = defaultdict(list)
    for o in resolved:
        by_series[o["series_id"]].append(o)

    legs = db.calls.legs_for_occurrences(o["occurrence_id"] for o in resolved)
    legs_by_occ = _legs_by_occurrence(legs)
    legs_by_series = defaultdict(list)
    resolved_ids = {o["occurrence_id"] for o in resolved}
    for leg in legs:
        if leg.get("series_id") is not None and leg.get("occurrence_id") in resolved_ids:
            legs_by_series[leg["series_id"]].append(leg)

    tz = get_zone(config.timezone)
    rows = []
    for series_id, series_occs in by_series.items():
        counts = _delivery_counts(series_occs)
        fail_counts = Counter(
            leg["device_name"] for leg in legs_by_series.get(series_id, [])
            if leg["state"] == LEG_FAILED)
        worst_room = fail_counts.most_common(1)[0][0] if fail_counts else None

        timings = [_connect_timing(o, legs_by_occ.get(o["occurrence_id"], []), tz)
                  for o in series_occs]
        seconds = sorted(t["seconds_to_all_connected"] for t in timings
                         if t["seconds_to_all_connected"] is not None)

        rows.append({
            "series_id": series_id, "name": series_occs[0]["name"],
            "scheduled": counts["scheduled"], "clean": counts["clean"],
            "degraded": counts["degraded"], "failed": counts["failed"],
            "missed": counts["missed"], "success_rate": counts["success_rate"],
            "worst_room": worst_room,
            "median_seconds_to_all_connected": _percentile(seconds, 50),
        })

    rows.sort(key=lambda r: (r["success_rate"] if r["success_rate"] is not None else 101))
    return {
        "rows": rows,
        "columns": ["series_id", "name", "scheduled", "clean", "degraded",
                   "failed", "missed", "success_rate", "worst_room",
                   "median_seconds_to_all_connected"],
    }


# -- 5.3 time to all rooms connected -------------------------------------

def time_to_connect(db, config, from_date, to_date, scope=None):
    occs = [o for o in _scoped_occurrences(db, config, from_date, to_date, scope)
           if finished_occurrence(o)]
    legs_by_occ = _legs_by_occurrence(
        db.calls.legs_for_occurrences(o["occurrence_id"] for o in occs))
    tz = get_zone(config.timezone)

    rows = [_connect_timing(o, legs_by_occ.get(o["occurrence_id"], []), tz)
           for o in occs]
    completed = [r for r in rows if r["seconds_to_all_connected"] is not None]
    seconds = sorted(r["seconds_to_all_connected"] for r in completed)
    n = len(seconds)

    return {
        "rows": rows,
        "columns": ["occurrence_id", "date", "name", "scheduled_start",
                   "first_connected", "last_connected",
                   "seconds_to_all_connected", "on_time", "room_count",
                   "never_completed_the_set", "timing_unknown"],
        "summary": {
            "median_seconds": _percentile(seconds, 50),
            "p90_seconds": _percentile(seconds, 90),
            "pct_on_time": (round(100.0 * sum(1 for r in completed if r["on_time"]) / n, 1)
                           if n else None),
            "never_completed_the_set": sum(r["never_completed_the_set"] for r in rows),
            "timing_unknown": sum(r["timing_unknown"] for r in rows),
            "total": len(rows),
            "by_room_count": dict(Counter(r["room_count"] for r in rows)),
        },
    }


# -- 5.4 room reliability -------------------------------------------------

def _recorded_drops(leg):
    return recorded_drop_count(leg.get("drop_count"), leg.get("note"))


def _drop_count_note(legs):
    note = ("Recorded drops. Full tracking began in 2.15.0; earlier history "
            "may be incomplete.")
    legacy = sum(leg.get("drop_count") is None for leg in legs)
    if legacy:
        note += (f" {legacy} legacy leg(s) have no counter; only surviving "
                 "drop notes are included, so zero does not prove no drops.")
    return note


def room_reliability(db, config, from_date, to_date, scope=None):
    legs = _scoped_legs(db.calls.legs_in_range(from_date, to_date, get_zone(config.timezone)), scope)
    by_room = defaultdict(list)
    for leg in legs:
        by_room[leg["device_name"]].append(leg)

    rows = []
    for device, room_legs in by_room.items():
        connected = [leg for leg in room_legs if leg.get("connected_at")]
        first_try = sum(1 for leg in connected if (leg["attempts"] or 0) <= 1)
        after_retry = len(connected) - first_try
        via_fallback = sum(1 for leg in connected
                          if leg.get("dial_direction") != "pexip"
                          and (leg.get("note") or "").startswith(NOTE_PEXIP_DIALOUT))
        failed = sum(1 for leg in room_legs if leg["state"] == LEG_FAILED)
        mid_class_drops = sum(_recorded_drops(leg) for leg in room_legs)
        redials = sum(leg.get("redials") or 0 for leg in room_legs)
        exhausted = sum(1 for leg in room_legs if leg.get("recovery_exhausted"))
        avg_attempts = (round(sum((leg["attempts"] or 0) for leg in connected) / len(connected), 2)
                       if connected else None)
        errors = Counter(leg["last_error"] for leg in room_legs if leg.get("last_error"))
        most_common_error = errors.most_common(1)[0][0] if errors else None
        school = next((leg.get("school") for leg in room_legs if leg.get("school")), None)

        rows.append({
            "device_name": device, "school": school, "attempted": len(room_legs),
            "connected_first_try": first_try, "connected_after_retry": after_retry,
            "connected_via_fallback": via_fallback, "failed": failed,
            "mid_class_drops": mid_class_drops, "redials": redials,
            "drop_count_note": _drop_count_note(room_legs),
            "recovery_exhausted": exhausted, "avg_attempts_per_connect": avg_attempts,
            "most_common_error": most_common_error,
        })

    rows.sort(key=lambda r: (r["school"] or "", r["device_name"]))
    return {
        "rows": rows,
        "columns": ["device_name", "school", "attempted", "connected_first_try",
                   "connected_after_retry", "connected_via_fallback", "failed",
                   "mid_class_drops", "redials", "recovery_exhausted",
                   "avg_attempts_per_connect", "most_common_error", "drop_count_note"],
    }


# -- 5.4b rolling 30-day room scorecard and deciles ----------------------

def room_scorecard(db, config=None, days=30, to_date=None):
    """Rolling summary per room over `days` ending at `to_date` (default
    today)."""
    if to_date:
        if isinstance(to_date, str):
            to_dt = datetime.strptime(to_date, "%Y-%m-%d")
        else:
            to_dt = to_date
    else:
        to_dt = datetime.fromisoformat(local_today(config.timezone if config else "America/New_York"))

    to_date_str = to_dt.strftime("%Y-%m-%d")
    from_dt = to_dt - timedelta(days=days - 1)
    from_date_str = from_dt.strftime("%Y-%m-%d")

    legs = db.calls.legs_in_range(from_date_str, to_date_str, get_zone(config.timezone) if config else None)
    by_room = defaultdict(list)
    for leg in legs:
        if leg.get("device_name"):
            by_room[leg["device_name"]].append(leg)

    devices = set(by_room.keys())
    if config and getattr(config, "devices", None):
        for dev in config.devices:
            devices.add(dev.name)

    half_days = max(1, days // 2)
    cutoff_str = (to_dt - timedelta(days=half_days - 1)).strftime("%Y-%m-%d")

    scorecard = {}
    for device in sorted(devices):
        room_legs = by_room.get(device, [])
        attempts = len(room_legs)

        connected = [leg for leg in room_legs if leg.get("connected_at")]
        first_try = sum(1 for leg in connected if (leg.get("attempts") or 0) <= 1)
        first_try_pct = (round(100.0 * first_try / attempts, 1) if attempts > 0 else None)

        failed_legs = [leg for leg in room_legs if leg.get("state") == LEG_FAILED]
        failed = len(failed_legs)

        mid_class_drops = sum(_recorded_drops(leg) for leg in room_legs)

        last_failure = None
        if failed_legs:
            def _fail_time(leg):
                return leg.get("session_date") or leg.get("occurrence_date") or ""
            sorted_fails = sorted(failed_legs, key=_fail_time)
            ts = _fail_time(sorted_fails[-1])
            if ts:
                last_failure = ts[:10]

        last_ok = None
        if connected:
            def _ok_time(leg):
                return observation_order_key(leg.get("connected_at") or leg.get("session_created_at"),
                                             get_zone(config.timezone) if config else get_zone())
            sorted_ok = sorted(connected, key=_ok_time)
            last_leg = sorted_ok[-1]
            last_ok = last_leg.get("connected_at") or last_leg.get("session_created_at")

        recent_legs = [leg for leg in room_legs if (leg.get("session_date") or leg.get("occurrence_date") or "") >= cutoff_str]
        prior_legs = [leg for leg in room_legs if (leg.get("session_date") or leg.get("occurrence_date") or "") < cutoff_str]

        recent_fails = sum(1 for leg in recent_legs if leg.get("state") == LEG_FAILED)
        prior_fails = sum(1 for leg in prior_legs if leg.get("state") == LEG_FAILED)

        recent_fail_rate = (recent_fails / len(recent_legs)) if recent_legs else 0.0
        prior_fail_rate = (prior_fails / len(prior_legs)) if prior_legs else 0.0

        if recent_fail_rate > prior_fail_rate:
            trend = "worse"
        elif recent_fail_rate < prior_fail_rate:
            trend = "better"
        else:
            trend = "stable"

        scorecard[device] = {
            "attempts": attempts,
            "failed": failed,
            "first_try_pct": first_try_pct,
            "mid_class_drops": mid_class_drops,
            "drop_count_note": _drop_count_note(room_legs),
            "last_failure": last_failure,
            "last_ok": last_ok,
            "last_ok_time_basis": observation_date(last_ok, get_zone(config.timezone) if config else get_zone())[1]
            if last_ok else None,
            "trend": trend,
            "attempts_30d": attempts,
            "failed_30d": failed,
        }

    return scorecard


def get_room_scorecard(db, config=None, days=30):
    """The rolling room scorecard ending today, computed on each call."""
    return room_scorecard(db, config, days=days)


def worst_decile_rooms(scorecard):
    """List of room names in the worst decile (top 10% worst reliability)
    among rooms with at least 1 failure."""
    if not scorecard:
        return []

    rooms_with_fails = []
    for room, data in scorecard.items():
        if data.get("failed", 0) > 0 and data.get("attempts", 0) > 0:
            fail_rate = data["failed"] / data["attempts"]
            rooms_with_fails.append((room, fail_rate, data["failed"]))

    if not rooms_with_fails:
        return []

    rooms_with_fails.sort(key=lambda r: (-r[1], -r[2], r[0]))
    total_rooms = len(scorecard)
    cutoff = max(1, int(round(total_rooms * 0.10)))
    return [r[0] for r in rooms_with_fails[:cutoff]]


# -- 5.5 endpoint uptime and availability ---------------------------------

def endpoint_uptime(db, config, from_date, to_date, scope=None):
    rows_raw = _scoped_daily_stats(db.fleet.daily_room_stats_range(from_date, to_date), scope)
    by_room = defaultdict(list)
    for r in rows_raw:
        by_room[r["device_name"]].append(r)

    rows = []
    for device, days in by_room.items():
        polls = sum(d["polls"] for d in days)
        up = sum(d["up_polls"] for d in days)
        hours_polls = sum(d["hours_polls"] for d in days)
        hours_up = sum(d["hours_up_polls"] for d in days)
        rows.append({
            "device_name": device,
            "school": next((d.get("school") for d in days if d.get("school")), None),
            "uptime_pct_24h": round(100.0 * up / polls, 1) if polls else None,
            "uptime_pct_school_hours": (round(100.0 * hours_up / hours_polls, 1)
                                       if hours_polls else None),
            "outages": sum(d["outages"] for d in days),
            "longest_outage_sec": max((d["longest_outage_sec"] for d in days), default=0),
            "flap_count": sum(d["transitions"] for d in days),
            "unregistered_polls": sum(d["unregistered_polls"] for d in days),
        })

    rows.sort(key=lambda r: (r["school"] or "", r["device_name"]))
    return {
        "rows": rows,
        "columns": ["device_name", "school", "uptime_pct_24h",
                   "uptime_pct_school_hours", "outages", "longest_outage_sec",
                   "flap_count", "unregistered_polls"],
        "window": {"from": from_date, "to": to_date},
    }


# -- 5.6 usage minutes -----------------------------------------------------

def _leg_duration_minutes(leg, tz):
    """(minutes, was_estimated), or (None, False) without a usable duration.
    Legacy/invalid/reversed timestamps cannot establish elapsed minutes. The end falls back from disconnected_at to the session's
    ended_at to the occurrence's scheduled end."""
    if not leg.get("connected_at"):
        return None, False
    connected = _leg_time_to_utc(leg["connected_at"], tz)
    if connected is None:
        return None, False

    if leg.get("disconnected_at"):
        ended = _leg_time_to_utc(leg["disconnected_at"], tz)
        return ((ended - connected).total_seconds() / 60.0, False) \
            if ended is not None and ended >= connected else (None, False)
    if leg.get("session_ended_at"):
        ended = _leg_time_to_utc(leg["session_ended_at"], tz)
        return ((ended - connected).total_seconds() / 60.0, True) \
            if ended is not None and ended >= connected else (None, False)
    if leg.get("ends_at_utc"):
        ended = parse_stored_utc(leg["ends_at_utc"])
        return ((ended - connected).total_seconds() / 60.0, True) \
            if ended is not None and ended >= connected else (None, False)
    return None, False


def usage_minutes(db, config, from_date, to_date, scope=None):
    legs = _scoped_legs(db.calls.legs_in_range(from_date, to_date, get_zone(config.timezone)), scope)
    tz = get_zone(config.timezone)

    by_room = defaultdict(float)
    estimated = 0
    with_duration = 0
    unknown_duration = 0
    for leg in legs:
        minutes, was_estimated = _leg_duration_minutes(leg, tz)
        if minutes is None:
            unknown_duration += bool(leg.get("connected_at"))
            continue
        with_duration += 1
        if was_estimated:
            estimated += 1
        by_room[leg["device_name"]] += minutes

    observed_rows = _scoped_daily_stats(db.fleet.daily_room_stats_range(from_date, to_date), scope)
    observed_total = round(sum(r["in_call_minutes"] for r in observed_rows), 1)

    rows = [{"room": room, "delivered_minutes": round(minutes, 1)}
           for room, minutes in sorted(by_room.items())]
    return {
        "rows": rows,
        "columns": ["room", "delivered_minutes"],
        "summary": {
            "delivered_total_minutes": round(sum(by_room.values()), 1),
            "observed_total_minutes": observed_total,
            "delivered_legs_estimated": f"{estimated} of {with_duration}",
            "delivered_legs_unknown": unknown_duration,
        },
    }


# -- 5.7 errors and failures -----------------------------------------------

def _categorize_leg_error(last_error):
    if not last_error:
        return None
    if last_error.startswith("rejected:"):
        return "dial_rejected"
    if last_error.startswith("unreachable:"):
        return "codec_unreachable"
    if last_error == "dialed but never connected":
        return "dialed_never_connected"
    if last_error.startswith("fallback dial-out"):
        return "fallback_failed"
    if "re-dial" in last_error or "recovery" in last_error:
        return "recovery_failed"
    return "other"


def errors_and_failures(db, config, from_date, to_date, scope=None):
    legs = _scoped_legs(db.calls.legs_in_range(from_date, to_date, get_zone(config.timezone)), scope)

    dial_categories = Counter()
    fallback_rescued = 0
    mid_class_drops = 0
    mid_class_recovered = 0
    for leg in legs:
        cat = _categorize_leg_error(leg.get("last_error"))
        if cat and leg["state"] == LEG_FAILED:
            dial_categories[cat] += 1
        if (leg.get("connected_at")
                and leg.get("dial_direction") != "pexip"
                and (leg.get("note") or "").startswith(NOTE_PEXIP_DIALOUT)):
            fallback_rescued += 1
        note = leg.get("note") or ""
        mid_class_drops += _recorded_drops(leg)
        if NOTE_RECOVERED in note:
            mid_class_recovered += 1

    top_errors = Counter(leg["last_error"] for leg in legs if leg.get("last_error"))

    occs = _scoped_occurrences(db, config, from_date, to_date, scope)
    missed = [o for o in occs if o["status"] == "missed"]

    period_length = (datetime.strptime(to_date, "%Y-%m-%d")
                     - datetime.strptime(from_date, "%Y-%m-%d")).days + 1
    prev_to = (datetime.strptime(from_date, "%Y-%m-%d")
              - timedelta(days=1)).strftime("%Y-%m-%d")
    prev_from = (datetime.strptime(prev_to, "%Y-%m-%d")
                - timedelta(days=period_length - 1)).strftime("%Y-%m-%d")
    prev_events = db.fleet.event_counts_by_kind(prev_from, prev_to, ERROR_EVENT_KINDS)
    this_events = db.fleet.event_counts_by_kind(from_date, to_date, ERROR_EVENT_KINDS)

    rows = [{"cause": cat, "count": count} for cat, count in
           sorted(dial_categories.items(), key=lambda kv: -kv[1])]
    rows.append({"cause": "fallback_rescued", "count": fallback_rescued})
    rows.append({"cause": "mid_class_drops", "count": mid_class_drops,
                 "drop_count_note": _drop_count_note(legs)})
    rows.append({"cause": "mid_class_recovered", "count": mid_class_recovered})
    rows.append({"cause": "occurrences_missed", "count": len(missed)})
    for kind, count in this_events.items():
        rows.append({"cause": kind, "count": count,
                    "previous_period": prev_events.get(kind)})

    return {
        "rows": rows,
        "columns": ["cause", "count", "previous_period", "drop_count_note"],
        "top_errors": top_errors.most_common(10),
        "missed_occurrences": [{"occurrence_id": o["occurrence_id"],
                                "date": o["date"], "name": o["name"]}
                               for o in missed],
    }


# -- 5.8 service self-report -----------------------------------------------

def service_self_report(db, from_date, to_date):
    """Global — not scope-filterable, since none of heartbeats/backups/
    watchdog events are tied to a room, school, or series."""
    events = db.fleet.event_counts_by_kind(from_date, to_date, SELF_REPORT_EVENT_KINDS)
    heartbeats = db.get_heartbeats()
    return {
        "rows": [{"component": name, "last_heartbeat": info["ts"],
                 "detail": info["detail"]} for name, info in heartbeats.items()],
        "columns": ["component", "last_heartbeat", "detail"],
        "summary": {
            "downtime_windows": events["service_downtime"],
            "watchdog_alerts_fired": events["watchdog_alert"],
        },
    }


# -- 5.9 media quality ------------------------------------------------------

def media_quality(db, config, from_date, to_date, scope=None):
    legs = _scoped_legs(db.calls.legs_in_range(from_date, to_date, get_zone(config.timezone)), scope)
    degraded = [leg for leg in legs if leg.get("quality_flag") == "degraded"]

    by_room = defaultdict(list)
    for leg in degraded:
        by_room[leg["device_name"]].append(leg["max_packet_loss_pct"] or 0.0)

    rows = []
    for device, losses in by_room.items():
        losses_sorted = sorted(losses)
        rows.append({
            "device_name": device, "degraded_legs": len(losses),
            "worst_loss_pct": max(losses_sorted),
            "median_loss_pct": _percentile(losses_sorted, 50),
        })
    rows.sort(key=lambda r: -r["worst_loss_pct"])

    # Only a leg that was sampled carries a flag. None sampled is "never
    # measured", which must not read as "no problems" (#569: the codec is
    # sampled too, so Pexip is no longer the test).
    return {
        "rows": rows,
        "columns": ["device_name", "degraded_legs", "worst_loss_pct", "median_loss_pct"],
        "no_data": not any(leg.get("quality_flag") for leg in legs),
    }


# -- 5.10 schedule inventory and peak concurrency ---------------------------

def _occurrence_window(o):
    return parse_stored_utc(o["starts_at_utc"]), parse_stored_utc(o["ends_at_utc"])


def schedule_inventory(db, config, from_date, to_date, scope=None):
    occs = _scoped_occurrences(db, config, from_date, to_date, scope)

    by_period = Counter((o["start_time"], o["end_time"]) for o in occs)
    # Rooms that take part: a district closure leaves some out.
    room_count_dist = Counter(len(open_participants(o) or []) for o in occs)

    events = []
    for o in occs:
        start, end = _occurrence_window(o)
        weight = len(open_participants(o) or [])
        events.append((start, weight))
        events.append((end, -weight))
    events.sort(key=lambda e: (e[0], -e[1]))    # starts before ends at a tie
    concurrent = 0
    peak = 0
    peak_at = None
    for ts, delta in events:
        concurrent += delta
        if concurrent > peak:
            peak = concurrent
            peak_at = ts

    rows = [{"start_time": start, "end_time": end, "classes": count}
           for (start, end), count in sorted(by_period.items())]

    return {
        "rows": rows,
        "columns": ["start_time", "end_time", "classes"],
        "summary": {
            "total_classes": len(occs),
            "peak_concurrent_legs": peak,
            "peak_at": peak_at.isoformat() if peak_at else None,
            "room_count_distribution": dict(room_count_dist),
        },
    }


# -- 5.11 exception day impact ----------------------------------------------

def closure_impact(db, config, from_date, to_date):
    """One row per district closure: classes it called off, and classes that
    ran without the district's rooms."""
    closed = [c for c in db.schedule.get_district_closures(since_date=from_date)
              if c["date"] <= to_date]
    if not closed:
        return []
    schools = _device_schools(config) if config else {}
    by_date = defaultdict(list)
    for o in db.schedule.get_occurrences(closed[0]["date"], closed[-1]["date"]):
        if closed_rooms(o):
            by_date[o["date"]].append(o)
    rows = []
    for c in closed:
        hit = [o for o in by_date[c["date"]]
               if any(schools.get(r) == c["district"] for r in closed_rooms(o))]
        rows.append({"date": c["date"], "district": c["district"],
                     "reason": c["reason"] or "",
                     "cancelled": sum(1 for o in hit if o.get("closure_cancelled")),
                     "trimmed": sum(1 for o in hit if not o.get("closure_cancelled"))})
    return rows


def exception_day_impact(db, from_date, to_date, config=None):
    """Exception days, which are not scope-filterable, plus district
    closures with the count of classes that ran without the district."""
    impact = cancelled_by_exceptions(db, from_date, to_date)
    rows = [{"date": date, "district": "All", "reason": v["reason"],
             "cancelled": v["cancelled"], "trimmed": 0}
           for date, v in sorted(impact.items())]
    rows = sorted(rows + closure_impact(db, config, from_date, to_date),
                  key=lambda r: (r["date"], r["district"] != "All", r["district"]))
    return {
        "rows": rows,
        "columns": ["date", "district", "reason", "cancelled", "trimmed"],
        "summary": {"total_cancelled": sum(r["cancelled"] for r in rows),
                    "total_trimmed": sum(r["trimmed"] for r in rows)},
    }


# -- registry ---------------------------------------------------------------

REPORTS = {
    "class_delivery": class_delivery,
    "series_reliability": series_reliability,
    "time_to_connect": time_to_connect,
    "room_reliability": room_reliability,
    "endpoint_uptime": endpoint_uptime,
    "usage_minutes": usage_minutes,
    "errors_and_failures": errors_and_failures,
    "service_self_report": service_self_report,
    "media_quality": media_quality,
    "schedule_inventory": schedule_inventory,
    "exception_day_impact": exception_day_impact,
}


def run_report(name, db, config, from_date, to_date, scope=None, group=None):
    if name not in REPORTS:
        raise KeyError(name)
    fn = REPORTS[name]
    if name == "service_self_report":
        return fn(db, from_date, to_date)
    if name == "exception_day_impact":
        return fn(db, from_date, to_date, config)
    if name == "class_delivery":
        return fn(db, config, from_date, to_date, scope=scope, group=group or "day")
    return fn(db, config, from_date, to_date, scope=scope)
