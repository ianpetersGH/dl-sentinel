"""The reviewed Zoom migration journal and its recoverable transitions."""

from flask import Blueprint, abort, current_app, jsonify, request

from ..auth import bearer_allowed
from ..destinations import DestinationError
from ..series import SeriesConflict
from ..zoom_migration import MigrationConflict, MigrationError
from .common import json_body
from .zoom import _zoom_call

bp = Blueprint("zoom_migration", __name__)


def _manager():
    return current_app.extensions["zoom_migration"]


def _call(fn, *args, **kwargs):
    try:
        return jsonify(_zoom_call(lambda: fn(*args, **kwargs)))
    except (MigrationConflict, SeriesConflict) as error:
        abort(409, description=str(error))
    except (MigrationError, DestinationError) as error:
        abort(400, description=str(error))


@bp.post("/api/schedule/zoom-migrations/prepare")
@bearer_allowed
def prepare():
    return _call(_manager().prepare, json_body())


@bp.get("/api/schedule/zoom-migrations")
def journal():
    try:
        before = int(request.args["before"]) if "before" in request.args else None
        limit = int(request.args.get("limit", "100"))
    except ValueError:
        abort(400, description="before and limit must be integers.")
    return _call(_manager().journal, before=before, limit=limit)


@bp.get("/api/schedule/zoom-migrations/<token>")
def status(token):
    return _call(_manager().get, token)


@bp.post("/api/schedule/zoom-migrations/<token>/apply")
@bearer_allowed
def apply(token):
    body = json_body()
    return _call(_manager().apply, token, body.get("plan"), body.get("acknowledge_warnings", False))


@bp.post("/api/schedule/zoom-migrations/<token>/reconcile")
@bearer_allowed
def reconcile(token):
    body = json_body()
    return _call(_manager().reconcile, token, meeting_id=body.get("meeting_id"),
                 no_meeting_created=body.get("no_meeting_created", False))


@bp.post("/api/schedule/zoom-migrations/<token>/refresh-plan")
@bearer_allowed
def refresh_plan(token):
    return _call(_manager().refresh_plan, token)


@bp.post("/api/schedule/zoom-migrations/<token>/rollback-plan")
@bearer_allowed
def prepare_rollback(token):
    return _call(_manager().prepare_rollback, token)


@bp.post("/api/schedule/zoom-migrations/<token>/rollback")
@bearer_allowed
def rollback(token):
    return _call(_manager().rollback, token, json_body().get("plan"))


@bp.post("/api/schedule/zoom-migrations/<token>/abandon")
@bearer_allowed
def abandon(token):
    return _call(_manager().abandon, token)
