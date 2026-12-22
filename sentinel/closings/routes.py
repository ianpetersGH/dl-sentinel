"""The closings watcher's JSON API (#535), shadow only. Behind the
default-deny gate; the bearer token may read everything and may call the
two writes, fetch-now (a pass that writes only closings tables) and truth
(one closing_truth row). Nothing here touches the schedule.

    GET  /api/closings/health
    POST /api/closings/fetch-now
    GET  /api/closings/sightings   ?date=&district=&source=&include_unmatched=
    GET  /api/closings/decisions   ?from=  (current verdicts, today on)
    GET  /api/closings/timeline    ?date=
    GET  /api/closings/fetches/<id>
    POST /api/closings/truth
    GET  /api/closings/truth       ?date=
"""

from datetime import date as date_cls

from flask import Blueprint, abort, current_app, jsonify, request

from .. import closures
from ..auth import bearer_allowed
from ..timeutil import get_zone, local_today, now_utc, store_utc
from . import report
from .sources import BY_ID
from .store import TRUTH_DECISIONS

closings_blueprint = Blueprint("closings", __name__)
MAX_TEXT = 500


def _service():
    return current_app.config["SERVICE"]


def _tz(service):
    return get_zone(service.config.timezone)


def _date_arg(value, name, required=False):
    if not value:
        if required:
            abort(400, description=f"{name} is required (YYYY-MM-DD).")
        return None
    try:
        return date_cls.fromisoformat(value).isoformat()
    except ValueError:
        abort(400, description=f"{name} must be YYYY-MM-DD, got {value!r}.")


@closings_blueprint.get("/api/closings/health")
def api_health():
    return jsonify(report.health(_service().closings_watcher))


@closings_blueprint.post("/api/closings/fetch-now")
@bearer_allowed
def api_fetch_now():
    """One pass over every source now; answers when it finishes."""
    service = _service()
    if service.config.closings.mode != "shadow":
        abort(409, description="The closings watcher is off "
                               "(closings.mode). Nothing was fetched.")
    summary = service.closings_watcher.fetch_now()
    out = report.health(service.closings_watcher)
    out["pass"] = summary
    return jsonify(out)


@closings_blueprint.get("/api/closings/sightings")
def api_sightings():
    service = _service()
    args = request.args
    include = (args.get("include_unmatched") or "").lower() in (
        "1", "true", "yes")
    source = args.get("source") or None
    if source and source not in BY_ID:
        abort(400, description=f"Unknown source: {source}.")
    try:
        limit = max(1, min(int(args.get("limit") or 500), 5000))
    except ValueError:
        abort(400, description="limit must be a whole number.")
    return jsonify({"sightings": report.sightings(
        service.closings_store, _tz(service),
        date=_date_arg(args.get("date"), "date"),
        district=args.get("district") or None, source=source,
        include_unmatched=include, limit=limit)})


@closings_blueprint.get("/api/closings/decisions")
def api_decisions():
    service = _service()
    start = _date_arg(request.args.get("from"), "from") or local_today(
        service.config.timezone)
    return jsonify({"mode": service.config.closings.mode, "from": start,
                    "decisions": report.current_decisions(
                        service.closings_store, _tz(service),
                        service.config.closings.decision_deadline, start)})


@closings_blueprint.get("/api/closings/timeline")
def api_timeline():
    service = _service()
    date = _date_arg(request.args.get("date"), "date") or local_today(
        service.config.timezone)
    return jsonify(report.timeline(service.closings_store, service.db,
                                   _tz(service), date,
                                   service.config.closings.decision_deadline))


@closings_blueprint.get("/api/closings/fetches/<int:fetch_id>")
def api_fetch(fetch_id):
    row = _service().closings_store.get_fetch(fetch_id)
    if row is None:
        abort(404, description=f"No closings fetch {fetch_id}.")
    body = row.pop("body", None)
    row["body"] = body.decode("utf-8", "replace") if isinstance(
        body, (bytes, bytearray)) else body
    return jsonify(row)


@closings_blueprint.get("/api/closings/truth")
def api_truth_list():
    service = _service()
    date = _date_arg(request.args.get("date"), "date", required=True)
    return jsonify({"date": date,
                    "truth": service.closings_store.truth_for_date(date)})


@closings_blueprint.post("/api/closings/truth")
@bearer_allowed
def api_truth():
    """Record what a district actually decided. Writes one closing_truth
    row and nothing else."""
    service = _service()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description="Expected a JSON object.")
    date = _date_arg(body.get("date"), "date", required=True)
    district = body.get("district")
    known = closures.closable_districts(
            service.config.devices, service.config.fleet_policy.closure_excluded_schools)
    if district not in known:
        abort(400, description=f"Unknown district: {district!r}. "
                               f"Known: {', '.join(known)}.")
    decision = body.get("decision")
    if decision not in TRUTH_DECISIONS:
        abort(400, description="decision must be one of "
                               f"{', '.join(TRUTH_DECISIONS)}.")
    text = {}
    for key in ("detail", "heard_at", "heard_from"):
        value = body.get(key)
        if value is not None and (not isinstance(value, str)
                                  or len(value) > MAX_TEXT):
            abort(400, description=f"{key} must be a string of at most "
                                   f"{MAX_TEXT} characters.")
        text[key] = value
    rid = service.closings_store.add_truth(
        date, district, decision, text["detail"], text["heard_at"],
        text["heard_from"], store_utc(now_utc()))
    return jsonify({"id": rid, "date": date, "district": district,
                    "decision": decision, **text}), 201
