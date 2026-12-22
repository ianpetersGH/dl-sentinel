"""The live class board: per-room leg controls, and ending or extending a
class on air. All session-only."""

from flask import Blueprint, abort, jsonify, render_template

from .. import extend, teardown
from ..constants import DIAL_DIRECTIONS, LIVE_OCCURRENCE_STATUSES
from ..timeutil import get_zone
from .common import current_service, json_body, valid_time

bp = Blueprint("board", __name__)


@bp.post("/api/board/occurrences/<int:occurrence_id>/fallback/prepare")
def api_prepare_fallback(occurrence_id):
    service = current_service()
    body = json_body()
    from ..fallback import validate_identity
    try:
        validate_identity(occurrence_id)
    except ValueError as exc:
        abort(400, description=str(exc))
    try:
        return jsonify(service.fallback.prepare(occurrence_id, body.get("action", "room_pair")))
    except ValueError as exc:
        abort(409, description=str(exc))


@bp.post("/api/board/occurrences/<int:occurrence_id>/fallback/apply")
def api_apply_fallback(occurrence_id):
    service = current_service()
    plan = json_body()
    from ..fallback import validate_identity, validate_plan_request
    try:
        validate_identity(occurrence_id)
        validate_plan_request(plan)
    except ValueError as exc:
        abort(400, description=str(exc))
    if plan.get("occurrence_id") != occurrence_id:
        abort(400, description="fallback plan belongs to another occurrence")
    from ..jobs import JobBusyError
    try:
        job = service.agent_jobs.start("class-fallback", lambda: service.fallback.apply(plan))
    except JobBusyError as exc:
        abort(409, description=str(exc))
    return jsonify(job), 202


@bp.get("/board")
def board_ui():
    # The End class button uses the same status tuple the endpoint admits.
    return render_template("board.html",
                           live_statuses=list(LIVE_OCCURRENCE_STATUSES))


@bp.get("/api/board")
def api_board():
    service = current_service()
    return jsonify(service.class_board())


def _leg_action(session_id, device_name, action):
    """Shared plumbing for the per-leg buttons; an orchestrator
    ValueError (unknown session or room) is a 404. Anything else is a
    fault in the server, so a 500, not the caller's mistake."""
    try:
        return action(session_id, device_name)
    except ValueError as e:
        abort(404, description=str(e))


@bp.post("/api/sessions/<int:session_id>/legs/<device_name>/redial")
def api_redial_leg(session_id, device_name):
    service = current_service()
    # Optional {"direction": "pexip" | "codec"} for the rest of the
    # class; absent, the leg re-dials the way it was dialled.
    body = json_body(allow_empty=True)
    direction = body.get("direction")
    if direction is not None and direction not in DIAL_DIRECTIONS:
        abort(400, description=(
            f"direction must be one of {', '.join(DIAL_DIRECTIONS)}, "
            f"got {direction!r}"))
    _leg_action(session_id, device_name,
                lambda sid, dev: service.orchestrator.redial_leg(
                    sid, dev, direction=direction))
    return jsonify({"ok": True}), 202


@bp.post("/api/sessions/<int:session_id>/legs/<device_name>/disconnect")
def api_disconnect_leg(session_id, device_name):
    service = current_service()
    _leg_action(session_id, device_name,
                lambda sid, dev: service.orchestrator.disconnect_leg(sid, dev, background=True))
    return jsonify({"ok": True}), 202


@bp.post("/api/sessions/<int:session_id>/legs/<device_name>/dialout")
def api_dialout_leg(session_id, device_name):
    service = current_service()
    # "Pull room in": Pexip dials the room rather than the room dialling.
    _leg_action(session_id, device_name,
                lambda sid, dev: service.orchestrator.dialout_leg(sid, dev, background=True))
    return jsonify({"ok": True}), 202


@bp.post("/api/board/occurrences/<int:occurrence_id>/end")
def api_end_class(occurrence_id):
    service = current_service()
    occ = service.db.calls.occurrence_detail(occurrence_id)
    if occ is None:
        abort(404, description=f"Unknown occurrence: {occurrence_id}")
    if occ["status"] not in LIVE_OCCURRENCE_STATUSES:
        abort(409, description=f"That class is {occ['status']}, not running.")
    if occ.get("ended_at"):
        # Only ended_at says the scheduler already ended it; a second
        # teardown could disconnect rooms now in the next class.
        abort(409, description=f"That class already ended "
                               f"({occ['status']}) — there is nothing to end.")

    # The same teardown the scheduler runs at the bell.
    try:
        failures = teardown.end_occurrence(
            service.db, service.orchestrator, occ,
            participants=[leg["device_name"] for leg in occ["legs"]],
            alert_fn=service.alerter.notify, log_fn=service.log,
            reason="Class board")
    except ValueError as exc:
        abort(409, description=str(exc))
    service.log(f"Class board: {occ['name']} ({occ['date']}) ended manually")
    if failures:
        # 207: ended, but at least one room did not confirm hangup.
        return jsonify({
            "ok": False,
            "failures": [{"device_name": name, "error": err}
                         for name, err in failures],
        }), 207
    return jsonify({"ok": True, "failures": []}), 200


@bp.post("/api/board/occurrences/<int:occurrence_id>/extend")
def api_extend_class(occurrence_id):
    """Push a running class's end time back to an absolute `end_time`
    ('HH:MM', local)."""
    service = current_service()
    occ = service.db.calls.occurrence_detail(occurrence_id)
    if occ is None:
        abort(404, description=f"Unknown occurrence: {occurrence_id}")
    end_time = valid_time(json_body(), "end_time")
    try:
        new_end = extend.extend_occurrence(
            service.db, occ, end_time,
            get_zone(service.config.timezone), log_fn=service.log)
    except extend.ExtensionRefused as e:
        # 409 for a schedule refusal, 400 for an invalid request.
        abort(409 if e.conflict else 400, description=str(e))
    return jsonify({
        "ok": True,
        "occurrence_id": occurrence_id,
        "end_time": new_end.strftime("%H:%M"),
        "ends_at": new_end.isoformat(),
    }), 200
