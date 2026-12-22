"""The Configs tab (#537): every codec room's config backup dates, its
version history, and a side-by-side diff of any two configs.

Read-only towards codecs. The one write is Check now, which queues a
read-only pass on the agent job runner.
"""

from datetime import datetime

from flask import Blueprint, Response, abort, jsonify, render_template, request

from ..auth import bearer_allowed
from ..codec_history.nightly import JOB_OPERATION
from ..jobs import JobBusyError
from .common import current_service, json_body

bp = Blueprint("configs", __name__)


@bp.get("/configs")
def configs_ui():
    return render_template("configs.html")


def _check_job(service):
    """The running or most recent config check job, or None."""
    jobs = service.agent_jobs.list()
    for job in [jobs["active"], *jobs["completed"]]:
        if job and job["operation"] == JOB_OPERATION:
            return job
    return None


@bp.get("/api/codec-configs")
def api_codec_configs():
    service = current_service()
    return jsonify({
        "generated_at": datetime.now().isoformat(),
        "rooms": service.codec_history.rows(),
        "nightly": service.codec_config_nightly.state(),
        "job": _check_job(service),
    })


@bp.get("/api/codec-configs/rooms/<path:name>")
def api_codec_config_room(name):
    history = current_service().codec_history.history(name)
    if history is None:
        abort(404, description=f"Unknown codec room: {name}")
    return jsonify({**history, "generated_at": datetime.now().isoformat()})


@bp.get("/api/codec-configs/diff")
def api_codec_config_diff():
    a, b = request.args.get("a"), request.args.get("b")
    if not a or not b:
        abort(400, description="a and b are required: a version id, "
                               "baseline:<room> or latest:<room>.")
    show_all = request.args.get("all", "") in ("1", "true", "yes")
    try:
        result = current_service().codec_history.diff(a, b, show_all=show_all)
    except LookupError as e:
        abort(404, description=str(e.args[0]))
    return jsonify(result)


@bp.get("/api/codec-configs/versions/<int:version_id>/download")
def api_codec_config_download(version_id):
    found = current_service().codec_history.download(version_id)
    if found is None:
        abort(404, description=f"No config version {version_id}")
    filename, text = found
    return Response(text, mimetype="text/plain",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


@bp.post("/api/codec-configs/check")
@bearer_allowed
def api_codec_config_check():
    """Read the named rooms (or every monitored codec room) now. Read-only
    GETs. A paused room is read only when named."""
    service = current_service()
    body = json_body(allow_empty=True)
    devices = service.codec_history.monitored_devices()
    names = body.get("rooms")
    if names is not None:
        devices = service.codec_history.codec_devices()
        if (not isinstance(names, list) or not names
                or any(not isinstance(n, str) for n in names)):
            abort(400, description="rooms must be a non-empty list of exact "
                                   "codec room names.")
        by_name = {d.name: d for d in devices}
        unknown = sorted(set(names) - set(by_name))
        if unknown:
            abort(400, description=f"Unknown codec room(s): {', '.join(unknown)}")
        devices = [by_name[n] for n in dict.fromkeys(names)]
    if not devices:
        abort(400, description="There are no codec rooms to read.")
    history = service.codec_history
    how = "check now" if names is None else f"check now: {', '.join(d.name for d in devices)}"
    try:
        job = service.agent_jobs.start(
            JOB_OPERATION,
            lambda: history.check(devices, how=how))
    except JobBusyError as exc:
        abort(409, description=str(exc))
    return jsonify(job), 202
