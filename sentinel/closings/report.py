"""Read-only views over the closings tables: source health and the
per-date timeline (the replay report)."""

import json
from datetime import date as date_cls, datetime, timedelta

from ..timeutil import parse_local, store_utc
from . import decide, parse
from .sources import BY_ID, SOURCES


def _local(iso, tz):
    if not iso:
        return None
    return datetime.fromisoformat(iso).astimezone(tz).strftime(
        "%Y-%m-%d %H:%M")


def health(watcher):
    """Per-source health, plus mode and pass times."""
    store, tz = watcher.store, watcher.tz
    out = []
    for s in SOURCES:
        h = store.source_health(s.id)
        last = h["last_fetch"] or {}
        err = h["last_error"] or {}
        row = {
            "source": s.id, "label": s.label, "kind": s.kind,
            "parser": s.parser, "url": s.url,
            "last_fetch_at": _local(last.get("fetched_at_utc"), tz),
            "last_parse_state": last.get("parse_state"),
            "last_entry_count": last.get("entry_count"),
            "last_http_status": last.get("http_status"),
            "last_elapsed_ms": last.get("elapsed_ms"),
            "last_success_at": _local((h["last_success"] or {}).get(
                "fetched_at_utc"), tz),
            "consecutive_failures": h["consecutive_failures"],
            "last_error_at": _local(err.get("fetched_at_utc"), tz),
            "last_error_class": err.get("error_class"),
            "last_error": err.get("error"),
            "last_change_at": _local(h["last_change"], tz),
            "headers": json.loads(last["headers_json"])
            if last.get("headers_json") else None,
        }
        if s.parser == "tv_listing":
            body = store.latest_body(s.id)
            if body is not None:
                try:
                    state, _, directory = parse.parse_tv_listing(body)
                    if state == parse.OK_EMPTY and directory is not None:
                        row["directory_missing"] = \
                            watcher.directory_missing(s, directory)
                        row["directory_size"] = len(directory)
                    elif state == parse.OK_EMPTY:
                        row["directory_missing"] = None
                        row["directory_note"] = ("quiet, but the page does "
                                                 "not list the directory "
                                                 "(storm-day wording)")
                    else:
                        row["directory_missing"] = None
                        row["directory_note"] = ("closings active; the "
                                                 "directory shows on a "
                                                 "quiet page only")
                except parse.ParseError:
                    row["directory_missing"] = None
        out.append(row)
    ok = sum(1 for r in out if (r["last_parse_state"] or "").startswith("ok_"))
    return {
        "mode": watcher.config.closings.mode,
        "running": watcher.is_alive(),
        "last_pass_at": _local(watcher.last_pass_at, tz),
        "last_pass": watcher.last_pass_summary,
        "next_pass_at": _local(watcher.next_pass_at(), tz),
        "sources_ok": ok, "sources_total": len(out),
        "sources": out,
    }


def _sighting_view(s, tz):
    source = BY_ID.get(s["source"])
    return {
        "id": s["id"], "source": s["source"],
        "source_label": source.label if source else s["source"],
        "raw_name": s["raw_name"], "raw_status": s["raw_status"],
        "raw_expires": s["raw_expires"],
        "first_seen": _local(s["first_seen_utc"], tz),
        "last_seen": _local(s["last_seen_utc"], tz),
        "gone_at": _local(s["gone_at_utc"], tz),
        "seen_count": s["seen_count"], "district": s["district"],
        "match_kind": s["match_kind"], "status": s["status"],
        "delay_hours": s["delay_hours"], "at_time": s["at_time"],
        "scope": s["scope"], "qualifiers": s["qualifiers"],
        "provisional": bool(s["provisional"]),
        "applies_date": s["applies_date"], "date_basis": s["date_basis"],
        "date_conflict": bool(s["date_conflict"]),
        "verdict": s["verdict"], "verdict_reason": s["verdict_reason"],
    }


def sightings(store, tz, **filters):
    return [_sighting_view(s, tz) for s in store.sightings(**filters)]


def _decision_view(d, tz, deadline):
    return {
        "id": d["id"], "district": d["district"], "date": d["date"],
        "verdict": d["verdict"],
        "verdict_words": decide.VERDICT_WORDS.get(d["verdict"], d["verdict"]),
        "until_time": d["until_time"],
        # The no-school day to enter by hand for this verdict, if any.
        "to_enter": decide.to_enter(d["district"], d["date"], d["verdict"],
                                    d["until_time"]),
        "decided_at": _local(d["decided_at_utc"], tz),
        "before_deadline": bool(d["before_deadline"]),
        "deadline": deadline,
        "sighting_ids": json.loads(d["sighting_ids"] or "[]"),
        "impact": json.loads(d["impact_json"]) if d["impact_json"] else None,
        "superseded_at": _local(d["superseded_at_utc"], tz),
    }


def current_decisions(store, tz, deadline, from_date):
    return [_decision_view(d, tz, deadline)
            for d in store.current_decisions(from_date)]


def timeline(store, db, tz, date, deadline):
    """The replay report for one school date: per district, first seen per
    source, status changes, decisions, what Sentinel actually did, and the
    recorded truth. Plus unmatched near misses and source gaps between 18:00
    the day before and 08:15."""
    day = date_cls.fromisoformat(date)
    window_start, _ = parse_local((day - timedelta(days=1)).isoformat(),
                                  "18:00", tz)
    window_end, _ = parse_local(date, "08:15", tz)
    # Everything that could apply: sightings for the date, plus anything
    # alive in the run-up (an entry read as another date still matters).
    rows = {s["id"]: s for s in store.sightings(date=date,
                                                 include_unmatched=True,
                                                 limit=5000)}
    for s in store.sightings_seen_between(store_utc(window_start),
                                          store_utc(window_end)):
        rows.setdefault(s["id"], s)
    districts = {}

    def bucket(name):
        return districts.setdefault(name, {
            "district": name, "first_seen_by_source": {}, "sightings": [],
            "decisions": [], "actual": {}, "truth": []})

    near_misses = []
    for s in sorted(rows.values(), key=lambda r: (r["first_seen_utc"],
                                                  r["id"])):
        view = _sighting_view(s, tz)
        if s["match_kind"] == "near_miss":
            near_misses.append(view)
        for d in decide.split_districts(s["district"]):
            b = bucket(d)
            b["sightings"].append(view)
            if s["applies_date"] == date:
                first = b["first_seen_by_source"].get(s["source"])
                if first is None or view["first_seen"] < first:
                    b["first_seen_by_source"][s["source"]] = view["first_seen"]
    for d in store.decisions_for_date(date):
        bucket(d["district"])["decisions"].append(
            _decision_view(d, tz, deadline))
    closures = db.schedule.closures_by_date(date).get(date, {})
    for district, closure in closures.items():
        bucket(district)["actual"]["district_closure"] = (
            (closure["reason"] or "(no reason)")
            + (f" until {closure['until']}" if closure["until"] else ""))
    exception = db.schedule.get_exception_days().get(date)
    cancels = [c for c in db.schedule.get_cancellations()
               if c["date"] == date]
    for t in store.truth_for_date(date):
        bucket(t["district"])["truth"].append({
            "decision": t["decision"], "detail": t["detail"],
            "heard_at": t["heard_at"], "heard_from": t["heard_from"],
            "recorded_at": _local(t["recorded_at_utc"], tz)})
    gaps = [{"source": f["source"], "at": _local(f["fetched_at_utc"], tz),
             "parse_state": f["parse_state"],
             "error_class": f["error_class"], "error": f["error"]}
            for f in store.failures_between(store_utc(window_start),
                                            store_utc(window_end))]
    return {
        "date": date, "deadline": deadline,
        "window": {"from": window_start.astimezone(tz).strftime(
            "%Y-%m-%d %H:%M"), "to": f"{date} 08:15"},
        "districts": sorted(districts.values(), key=lambda b: b["district"]),
        "exception_day": exception,
        "cancellations": cancels,
        "near_misses": near_misses,
        "source_gaps": gaps,
    }
