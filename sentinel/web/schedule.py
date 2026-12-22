"""The schedule: series, materialized classes, cancellations, no-school
days, and the whole schedule as files (export and apply)."""

import json
import socket
from datetime import datetime, timezone

from flask import Blueprint, Response, abort, jsonify, render_template, request

from .. import (__version__, closures, schedule_apply, schedule_export,
                schedule_files, validate)
from .. import reports as reports_lib
from ..auth import bearer_allowed
from ..series import SeriesConflict, save_series
from ..constants import (CANCELLED_OCCURRENCE_STATUS, LIVE_OCCURRENCE_STATUSES,
                         MAX_NAME_LEN)
from ..destinations import KIND_EXTERNAL, KIND_VMR, MODE_DIRECT, connection_type
from ..timeutil import get_zone, hhmm_to_minutes, local_minutes
from .common import (class_today, current_service, json_body,
                     layout_options, participants_list, valid_date, valid_time)
from .fields import series_fields

bp = Blueprint("schedule", __name__)

# An online apply's outcome as an HTTP status; the rest are 200.
APPLY_STATUS = {schedule_apply.STALE: 409, schedule_apply.INVALID: 422,
                schedule_apply.FAILED: 500}


@bp.get("/schedule")
def schedule_ui():
    # The partner filter boxes come from config.connection_types (#473).
    return render_template(
        "schedule.html",
        connection_types=current_service().config.connection_types)


@bp.get("/api/schedule/series")
def api_get_series():
    """Every series, with derived `one_off` and `past` flags."""
    service = current_service()
    include_inactive = request.args.get("include_inactive") in ("1", "true")
    today = class_today(service)
    lookup = service.db.schedule.list_external_destinations()
    rows = []
    for s in service.db.schedule.list_series(include_inactive):
        rows.append({**s,
                     "connection_type": connection_type(
                         s, lookup, service.config.connection_types),
                     "participants": participants_list(s.get("participants")),
                     "auto_reconnect": bool(s.get("auto_reconnect", 1)),
                     "paused": bool(s.get("paused", 0)),
                     "outside_participant_expected": bool(s["outside_participant_expected"]),
                     # null, not "": "use the configured default".
                     "host_view": s.get("host_view") or None,
                     "one_off": s["start_date"] == s["end_date"],
                     "past": s["end_date"] < today})
    return jsonify({"series": rows})


@bp.get("/api/schedule/occurrences")
def api_get_occurrences():
    """Materialized classes over a window, each with `start_min` /
    `end_min` (minutes past local midnight) computed server-side so DST
    stays next to timeutil."""
    service = current_service()
    from_date = request.args.get("from") or class_today(service)
    to_date = request.args.get("to") or from_date
    for label, value in (("from", from_date), ("to", to_date)):
        try:
            validate.to_date(value)
        except ValueError:
            abort(400, description=f"{label} must be a date in YYYY-MM-DD form.")

    tz = get_zone(service.config.timezone)
    lookup = service.db.schedule.list_external_destinations()
    rows = []
    for occ in service.db.schedule.get_occurrences(from_date, to_date):
        rows.append({
            **occ,
            "connection_type": connection_type(
                occ, lookup, service.config.connection_types),
            "participants": participants_list(occ.get("participants")),
            "outside_participant_expected": bool(occ["outside_participant_expected"]),
            "closed_rooms": closures.closed_rooms(occ),
            "closure_cancelled": bool(occ.get("closure_cancelled")),
            "start_min": local_minutes(occ.get("starts_at_utc"), tz),
            "end_min": local_minutes(occ.get("ends_at_utc"), tz),
        })

    scorecard = reports_lib.get_room_scorecard(service.db, service.config)
    worst_decile = reports_lib.worst_decile_rooms(scorecard)

    return jsonify({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "timezone": service.config.timezone,
        # Rooms dial at the bell; the calendar draws no pre-roll band.
        "dial_lead_sec": 0,
        "view": {
            "day_start_min": hhmm_to_minutes(service.config.schedule_day_start),
            "day_end_min": hhmm_to_minutes(service.config.schedule_day_end),
        },
        # Full-name -> short-name map for column heads and chips.
        "display_names": service.config.display_names,
        "occurrences": rows,
        "room_scorecard": scorecard,
        "worst_decile_rooms": worst_decile,
    })


@bp.get("/api/schedule/occurrences/<int:occurrence_id>")
def api_get_occurrence(occurrence_id):
    """One class with its session and per-room legs (the call log)."""
    service = current_service()
    detail = service.db.calls.occurrence_detail(occurrence_id)
    if detail is None:
        abort(404, description=f"Unknown occurrence: {occurrence_id}")
    if detail.get("session"):
        detail["session"].pop("origin_runtime", None)
    return jsonify({**detail, "timezone": service.config.timezone})


def _occurrence_or_404(occurrence_id):
    service = current_service()
    occ = service.db.calls.occurrence_detail(occurrence_id)
    if occ is None:
        abort(404, description=f"Unknown occurrence: {occurrence_id}")
    return occ


@bp.post("/api/schedule/occurrences/<int:occurrence_id>/cancel")
@bearer_allowed
def api_cancel_occurrence(occurrence_id):
    """Call off one class on one date.

    Writes a `cancellations` rule (so it survives materialization); the
    occurrence's 'cancelled' status is its projection.
    """
    service = current_service()
    body = json_body(allow_empty=True)
    reason = body.get("reason") or ""
    if not isinstance(reason, str) or len(reason) > MAX_NAME_LEN:
        abort(400, description="reason must be a short string.")
    reason = reason.strip()

    occ = _occurrence_or_404(occurrence_id)
    status = occ.get("status")
    if status == CANCELLED_OCCURRENCE_STATUS:
        # Idempotent.
        return jsonify({"ok": True, "occurrence_id": occurrence_id,
                        "series_id": occ["series_id"], "date": occ["date"],
                        "status": CANCELLED_OCCURRENCE_STATUS})
    if status in LIVE_OCCURRENCE_STATUSES:
        abort(409, description="That class is in progress. Use End class "
                               "on the Class Board to stop it now.")
    if status in ("completed", "missed"):
        abort(409, description=f"That class already {status}; it cannot "
                               f"be cancelled after the fact.")

    service.db.schedule.add_cancellation(occ["series_id"], occ["date"], reason)
    service.log(f"Scheduler: {occ['name']!r} on {occ['date']} cancelled"
                + (f" ({reason})" if reason else ""))
    return jsonify({"ok": True, "occurrence_id": occurrence_id,
                    "series_id": occ["series_id"], "date": occ["date"],
                    "status": CANCELLED_OCCURRENCE_STATUS})


@bp.delete("/api/schedule/occurrences/<int:occurrence_id>/cancel")
@bearer_allowed
def api_uncancel_occurrence(occurrence_id):
    """Restore a called-off class, today or later only (a past date
    would be marked missed)."""
    service = current_service()
    occ = _occurrence_or_404(occurrence_id)
    if occ.get("status") != CANCELLED_OCCURRENCE_STATUS:
        abort(409, description="That class is not cancelled.")
    if occ.get("closure_cancelled") and not any(
            c["series_id"] == occ["series_id"]
            for c in service.db.schedule.get_cancellations(since_date=occ["date"])
            if c["date"] == occ["date"]):
        abort(409, description=(
            f"That class was called off by a district closure "
            f"({occ.get('closure_note') or 'district closed'}). Remove the "
            f"closure on the schedule page to restore it."))
    if occ["date"] < class_today(service):
        abort(400, description="That date has passed; a cancelled class "
                               "cannot be restored after its day.")
    restore = "paused" if occ.get("paused") else "pending"
    service.db.schedule.remove_cancellation(occ["series_id"], occ["date"],
                                            restore_status=restore)
    # A district closure may keep it cancelled; report the real status.
    restore = (service.db.calls.occurrence_detail(occurrence_id) or {}).get(
        "status", restore)
    service.log(f"Scheduler: {occ['name']!r} on {occ['date']} restored "
                f"({restore})")
    return jsonify({"ok": True, "occurrence_id": occurrence_id,
                    "status": restore})


@bp.post("/api/schedule/series")
@bearer_allowed
def api_post_series():
    """Create a series, or edit one when the body carries its `id`."""
    service = current_service()
    body = json_body()
    series_id = body.get("id")
    # A cold layout cache can call Pexip. Resolve it before taking the
    # database write lock; destination/alias checks remain inside it.
    allowed_layouts = frozenset(value for value, _ in layout_options(service))
    with service.db.transaction():
        existing = None
        if series_id is not None:
            if not isinstance(series_id, int) or isinstance(series_id, bool):
                abort(400, description="id must be an integer.")
            existing = service.db.schedule.get_series(series_id)
            if existing is None or not existing.get("active", 1):
                abort(404, description=f"Unknown series: {series_id}")

        fields, keys = series_fields(body, service, existing, allowed_layouts=allowed_layouts)
        try:
            series_id = save_series(
                service.db, fields, today=class_today(service),
                series_id=series_id, existing=existing, destination_keys=keys)
        except SeriesConflict as e:
            abort(409, description=str(e))
    # On the scheduler thread, off the request thread.
    warnings = []
    try:
        service.trigger_materialize()
    except Exception:
        warnings.append("Class saved, but materialization failed; retry reconciliation, not the save.")
        service.log(warnings[-1])
    return jsonify({"id": series_id, "warnings": warnings}), 201


@bp.post("/api/schedule/series/<int:series_id>/copy")
@bearer_allowed
def api_copy_series(series_id):
    """A pre-filled body for a new series, not a created row; submit it
    to POST /api/schedule/series. Works on a retired series too."""
    service = current_service()
    series = service.db.schedule.get_series(series_id)
    if series is None:
        abort(404, description=f"Unknown series: {series_id}")
    # An external class is copied without a vmr_alias (create refuses
    # both), so a bridged copy gets its own conference.
    if (series.get("destination_kind") or KIND_VMR) == KIND_EXTERNAL:
        destination = {
            "external_destination_id": series["external_destination_id"],
            "external_mode": series.get("external_mode") or MODE_DIRECT,
        }
    else:
        destination = {"vmr_alias": series["vmr_alias"]}
    return jsonify({
        "name": f"{series['name']} (copy)",
        **destination,
        "start_time": series["start_time"],
        "end_time": series["end_time"],
        "days_of_week": series["days_of_week"],
        "start_date": series["start_date"],
        "end_date": series["end_date"],
        "participants": json.loads(series["participants"]),
        "auto_reconnect": bool(series["auto_reconnect"]),
        "outside_participant_expected": bool(series["outside_participant_expected"]),
        "paused": False,
        "host_view": series.get("host_view") or None,
    })


@bp.delete("/api/schedule/series/<int:series_id>")
@bearer_allowed
def api_delete_series(series_id):
    service = current_service()
    series = service.db.schedule.get_series(series_id)
    if series is None or not series.get("active", 1):
        abort(404, description=f"Unknown series: {series_id}")
    # Soft delete: unrun occurrences are cancelled, history stays, and a
    # class on air runs to its end.
    cancelled, live = service.db.schedule.deactivate_series(
        series_id, today=class_today(service))
    body = {"ok": True, "cancelled_occurrences": cancelled}
    if live:
        body["note"] = ("A class from this series is on air now. It will "
                        "run to its scheduled end and disconnect normally.")
    return jsonify(body)


@bp.post("/api/schedule/series/<int:series_id>/pause")
@bearer_allowed
def api_pause_series(series_id):
    """Pause or unpause a series: no dialling or readiness checks, still
    visible on the schedule."""
    service = current_service()
    body = json_body(allow_empty=True)
    paused = body.get("paused", True)
    if not isinstance(paused, bool):
        abort(400, description="paused must be a boolean.")
    today = class_today(service)
    result = service.db.schedule.set_series_paused(series_id, paused, today)
    if result is None:
        abort(404, description=f"Unknown series: {series_id}")
    affected, live = result
    if not paused:
        service.trigger_materialize()
    series = service.db.schedule.get_series(series_id) or {}
    name = series.get("name", "")
    action = "paused" if paused else "resumed"
    service.log(f"Scheduler: series {series_id} ({name!r}) {action}")
    resp = {
        "ok": True,
        "id": series_id,
        "name": name,
        "paused": paused,
        "affected_occurrences": affected,
    }
    if live:
        resp["note"] = ("A class from this series is on air now. It will "
                        "run to its scheduled end and disconnect normally.")
    return jsonify(resp)


# No-school days: `district` absent or "All" closes every district; a
# district name closes only its rooms.

@bp.get("/api/schedule/exceptions")
def api_get_exceptions():
    service = current_service()
    return jsonify({
        # "All" days, in the shape older callers read.
        "exceptions": service.db.schedule.get_exception_days(),
        "closures": service.db.schedule.get_district_closures(),
        "districts": closures.closable_districts(
            service.config.devices, service.config.fleet_policy.closure_excluded_schools),
    })


def _exception_request(body):
    """(date, district or None for All, reason, until or None), validated.

    `until` ('HH:MM') makes a district closure a delayed opening: only
    classes starting before it lose the district's rooms."""
    service = current_service()
    date = valid_date(body, "date")
    reason = body.get("reason") or ""
    if not isinstance(reason, str) or len(reason) > MAX_NAME_LEN:
        abort(400, description="reason must be a short string.")
    district = body.get("district")
    if district is not None and not isinstance(district, str):
        abort(400, description="district must be a string.")
    until = body.get("until")
    if until is not None and not isinstance(until, str):
        abort(400, description="until must be a time in HH:MM form.")
    until = valid_time(body, "until") if (until or "").strip() else None
    if closures.is_all(district):
        if until:
            abort(400, description="A delayed opening needs a district; "
                                   "add one per district.")
        return date, None, reason.strip(), None
    district = district.strip()
    known = closures.closable_districts(
            service.config.devices, service.config.fleet_policy.closure_excluded_schools)
    if district not in known:
        abort(400, description=f"Unknown district: {district}. "
                               f"Known: {', '.join(known)}.")
    if date < class_today(service):
        abort(400, description="That date has passed; a district can "
                               "only be closed today or later.")
    return date, district, reason.strip(), until


def _exception_preview(date, district, reason, until):
    service = current_service()
    return closures.preview_day(service.db, service.config.devices, date,
                                district, reason, until)


@bp.post("/api/schedule/exceptions/preview")
@bearer_allowed
def api_preview_exception():
    date, district, reason, until = _exception_request(json_body())
    return jsonify({"date": date,
                    "district": district or closures.ALL_DISTRICTS,
                    "reason": reason, "until": until,
                    **_exception_preview(date, district, reason, until)})


@bp.post("/api/schedule/exceptions")
@bearer_allowed
def api_post_exception():
    service = current_service()
    date, district, reason, until = _exception_request(json_body())
    plan = _exception_preview(date, district, reason, until)
    if district is None:
        cancelled = service.db.schedule.add_exception_day(date, reason)
    else:
        service.db.schedule.add_district_closure(date, district, reason, until)
        # Rebuild the date's rows without the closed rooms.
        service.rematerialize_now()
        cancelled = len(plan["cancelled"])
    service.log(f"Scheduler: no-school day {date} "
                f"({district or closures.ALL_DISTRICTS}"
                + (f" until {until}" if until else "")
                + (f", {reason}" if reason else "") + ")")
    return jsonify({"ok": True, "date": date,
                    "district": district or closures.ALL_DISTRICTS,
                    "until": until,
                    "cancelled_occurrences": cancelled, **plan}), 201


@bp.delete("/api/schedule/exceptions/<date>")
@bearer_allowed
def api_delete_exception(date):
    service = current_service()
    district = request.args.get("district")
    if closures.is_all(district):
        service.db.schedule.remove_exception_day(date)
    elif not service.db.schedule.remove_district_closure(date, district.strip()):
        abort(404, description=f"{district} is not closed on {date}.")
    else:
        service.rematerialize_now()
        return jsonify({"ok": True})

    # Adding an exception deleted the date's pending occurrences, and
    # reopening a district drops rooms back in: rebuild now, not nightly.
    service.trigger_materialize()
    return jsonify({"ok": True})


@bp.get("/api/schedule/export")
def api_schedule_export():
    """The whole schedule as the six repo files: a zip, or `?format=json`.

    A read, so bearer GET reaches it; it persists any newly minted
    `series.source_key`, since later applies match by it.
    """
    service = current_service()
    try:
        files = schedule_export.export_files(service.db)
    except schedule_export.ExportError as e:
        # A class the format cannot describe: 409, naming it.
        abort(409, description=str(e))
    metadata = schedule_export.export_metadata(
        schedule_files.schedule_fingerprint(files),
        socket.gethostname(), __version__)

    if (request.args.get("format") or "").strip().lower() == "json":
        payload = dict(files)
        payload[schedule_files.METADATA_FILE] = (
            schedule_export.metadata_text(metadata))
        return jsonify({"files": payload, "metadata": metadata})

    return Response(
        schedule_export.zip_export(files, metadata),
        mimetype="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="schedule.zip"'})


@bp.post("/api/schedule/apply")
@bearer_allowed
def api_schedule_apply():
    """Apply the five schedule files to the running server.

    Same planner and writer as the offline tool, under the DB lock, with
    retired rooms deleted from Pexip inline. Body: `files` (all five),
    optional `base_fingerprint` (a mismatch is a 409 with the diff unless
    `force`), and `dry_run`. No confirm token.
    """
    service = current_service()
    body = json_body()
    files = body.get("files")
    if (not isinstance(files, dict)
            or not all(isinstance(v, str) for v in files.values())):
        abort(400, description="files must be an object of "
                               "{filename: csv text}.")
    try:
        outcome, result = schedule_apply.apply_online(
            service, files, base_fingerprint=body.get("base_fingerprint"),
            force=bool(body.get("force")), dry_run=bool(body.get("dry_run")))
    except schedule_export.ExportError as e:
        abort(409, description=str(e))
    return jsonify(result), APPLY_STATUS.get(outcome, 200)
