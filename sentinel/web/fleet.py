"""The dashboard and room pages, fleet status, alerts, ad-hoc calls,
config reload, the dial-direction override and the watchdog's /healthz."""

from datetime import datetime

from flask import Blueprint, abort, jsonify, render_template, request

from .. import db_stats
from ..auth import bearer_allowed
from ..config import ConfigError
from .common import current_service, json_body
from .fields import connect_destination

bp = Blueprint("fleet", __name__)


@bp.get("/")
def dashboard():
    return render_template("dashboard.html")


@bp.get("/api/status")
def api_status():
    service = current_service()
    return jsonify(service.snapshot())


@bp.get("/api/device/<name>")
def api_device(name):
    service = current_service()
    detail = service.device_detail(name)
    if detail is None:
        abort(404, description=f"Unknown device: {name}")
    return jsonify(detail)


@bp.get("/room/<name>")
def room_ui(name):
    """Renders for any name; the page reports an unknown room itself."""
    return render_template("room.html", room_name=name)


@bp.get("/api/room/<name>")
def api_room(name):
    service = current_service()
    detail = service.room_detail(name)
    if detail is None:
        abort(404, description=f"Unknown device: {name}")
    return jsonify(detail)


@bp.post("/api/device/<name>/monitor")
def api_device_monitor(name):
    """Pause/resume monitoring for one device.

    Pausing silences DOWN alerts; a paused room that answers the daily
    ping sweep is resumed automatically.
    """
    service = current_service()
    body = json_body()
    monitor = body.get("monitor")
    if not isinstance(monitor, bool):
        abort(400, description="monitor must be true or false.")
    result = service.set_device_monitor(name, monitor, source="web")
    if result is None:
        abort(404, description=f"Unknown device: {name}")
    return jsonify(result)


@bp.get("/api/sweep")
def api_sweep():
    service = current_service()
    return jsonify(service.sweep())


@bp.get("/api/log")
def api_log():
    service = current_service()
    return jsonify({"lines": service.log_lines()})


@bp.get("/api/db-stats")
def api_db_stats():
    """Per-table database size (#583 C4), read on its own read-only
    connection so the scan never holds the service's lock."""
    return jsonify(db_stats.collect(current_service().db))


@bp.get("/api/alerts")
def api_alerts():
    service = current_service()
    return jsonify({
        "generated_at": datetime.now().isoformat(),
        "active": service.db.alerts.active_alerts(),
        "recent_resolved": service.db.alerts.recent_resolved_alerts(),
        "counts": service.db.alerts.active_alert_counts(),
        # Failing devices with no open alert; PAUSED never counts.
        "unalerted_failing": service.unalerted_failing(),
    })


@bp.post("/api/alerts/ack")
def api_alerts_ack():
    """Acknowledge alerts by id. Idempotent: resolved or unknown ids are
    ignored, and the response counts what closed."""
    service = current_service()
    body = json_body()
    ids = body.get("ids")
    if (not isinstance(ids, list) or not ids
            or not all(type(i) is int and 0 < i <= 2**63 - 1 for i in ids)):
        abort(400, description="ids must be a non-empty list of alert ids.")
    return jsonify({"resolved": service.db.alerts.resolve_alerts(ids)})


@bp.get("/api/sessions")
def api_sessions():
    service = current_service()
    return jsonify({
        "sessions": service.orchestrator.sessions_snapshot(),
    })


@bp.post("/api/connect")
def api_connect():
    """Ad-hoc dial to a raw `destination`, a `zoom` block or an
    `external_destination_id`; answers with what it actually dialled.

    The Zoom URI is built here, not trusted from the browser.
    """
    service = current_service()
    body = json_body()
    destination, kind = connect_destination(body, service)
    try:
        session_id = service.orchestrator.connect_now(
            body.get("devices") or [], destination, destination_kind=kind)
    except ValueError as e:
        abort(400, description=str(e))
    return jsonify({"session_id": session_id, "destination": destination,
                    "destination_kind": kind}), 202


@bp.post("/api/sessions/<int:session_id>/disconnect")
def api_disconnect(session_id):
    service = current_service()
    try:
        service.orchestrator.disconnect(session_id)
    except ValueError as e:
        abort(404, description=str(e))
    return jsonify({"ok": True}), 202


@bp.post("/api/reload")
def api_reload():
    """Re-read sentinel_config.json into the running service. A file
    that will not load is a 400 and changes nothing."""
    service = current_service()
    try:
        summary = service.reload_config()
    except ConfigError as e:
        abort(400, description=str(e))
    return jsonify({"ok": True, **summary}), 200


@bp.get("/api/settings/dial-direction")
def api_get_dial_direction():
    service = current_service()
    return jsonify(service.dial_direction_state())


@bp.post("/api/settings/dial-direction")
@bearer_allowed
def api_set_dial_direction():
    """Set or clear the runtime override of `dial_direction`.

    Body {"direction": "pexip" | "codec" | null}; null restores the config
    value. Applies from the next class started, not to one on air.
    """
    service = current_service()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "direction" not in body:
        abort(400, description=(
            'Body must be {"direction": "pexip" | "codec" | null}.'))
    try:
        state = service.set_dial_direction(body["direction"])
    except ValueError as e:
        abort(400, description=str(e))
    return jsonify({
        "ok": True, **state,
        "note": ("Applies from the next class the scheduler starts. A "
                 "class on air keeps the direction it was placed with; "
                 "use the board's per-room Re-dial for that."),
    })


@bp.get("/healthz")
def healthz():
    """Watchdog: 200 when the service's threads are ticking, 503 when it
    is merely running; the body says which stopped."""
    service = current_service()
    payload, ok = service.health()
    return jsonify(payload), 200 if ok else 503
