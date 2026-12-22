"""The typed agent fleet broker: named, bounded operations run as one
background job at a time, polled by id. Writes are prepare/apply pairs."""

from flask import Blueprint, abort, g, jsonify, request

from ..auth import bearer_allowed
from .common import current_service, json_body, required_str

bp = Blueprint("agent", __name__)


def _runtime():
    if "agent_runtime" not in g:
        g.agent_runtime = current_service().runtime_snapshot()
    return g.agent_runtime


def _agent_body():
    return json_body(allow_empty=True)


def _agent_devices(body):
    names = body.get("rooms")
    devices = [device for device in _runtime().config.devices
               if device.type == "codec" and device.ip]
    if names is None:
        return devices
    if not isinstance(names, list) or any(
            not isinstance(name, str) for name in names):
        abort(400, description="rooms must be a list of exact device names.")
    wanted = set(names)
    by_name = {device.name: device for device in devices}
    unknown = sorted(wanted - set(by_name))
    if unknown:
        abort(400, description=f"Unknown codec room(s): {', '.join(unknown)}")
    selected = []
    for name in names:
        if by_name[name] not in selected:
            selected.append(by_name[name])
    return selected


def _device_resolver():
    """A configured codec by name, for an apply that runs on the job
    thread, outside the request."""
    runtime = _runtime()
    def resolve(name):
        return next((device for device in runtime.config.devices
                     if device.name == name and device.type == "codec"
                     and device.ip), None)
    return resolve


def _pexip():
    client = _runtime().pexip
    if client is None:
        abort(409, description="Pexip is not configured.")
    return client


def _start_agent_job(operation, fn):
    service = current_service()
    from ..jobs import JobBusyError
    runtime = _runtime()
    def run():
        if not service.runtime_is_current(runtime.generation):
            raise RuntimeError("Configuration changed before the job started; prepare the operation again.")
        return fn()
    try:
        job = service.agent_jobs.start(operation, run)
    except JobBusyError as exc:
        abort(409, description=str(exc))
    return jsonify(job), 202


_LIST_PARAMS = ("summary", "limit", "operation", "status")


@bp.get("/api/agent/jobs")
def api_agent_jobs():
    """Without query parameters, every retained job with its full result,
    as always. With any of summary/limit/operation/status, the narrowed
    listing (jobs.summary_listing): summary=1 drops result bodies, limit
    defaults to 20."""
    from ..jobs import (COMPLETED_STATUSES, DEFAULT_LIST_LIMIT,
                        MAX_LIST_LIMIT, summary_listing)
    service = current_service()
    listing = service.agent_jobs.list()
    args = request.args
    if not any(key in args for key in _LIST_PARAMS):
        return jsonify(listing)
    summary = args.get("summary", "0").strip().lower()
    if summary not in ("0", "1", "true", "false"):
        abort(400, description="summary must be 1 or 0.")
    limit = args.get("limit", str(DEFAULT_LIST_LIMIT)).strip()
    if not limit.isdigit() or not 1 <= int(limit) <= MAX_LIST_LIMIT:
        abort(400, description=f"limit must be an integer from 1 to "
                               f"{MAX_LIST_LIMIT}.")
    status = args.get("status", "").strip().lower() or None
    if status is not None and status not in COMPLETED_STATUSES:
        abort(400, description="status must be one of "
                               f"{', '.join(COMPLETED_STATUSES)}.")
    return jsonify(summary_listing(
        listing, full=summary in ("0", "false"), limit=int(limit),
        operation=args.get("operation", "").strip() or None, status=status))


@bp.get("/api/agent/jobs/<job_id>")
def api_agent_job(job_id):
    """The whole job, as always. `summary=1` drops the result body;
    `room=<name>` (repeatable) keeps only those rooms' rows in the
    result's lists (jobs.narrow_job)."""
    from ..jobs import narrow_job
    service = current_service()
    job = service.agent_jobs.get(job_id)
    if job is None:
        abort(404, description=f"Unknown or expired job: {job_id}")
    args = request.args
    summary = args.get("summary", "0").strip().lower()
    if summary not in ("0", "1", "true", "false"):
        abort(400, description="summary must be 1 or 0.")
    rooms = [name.strip() for name in args.getlist("room") if name.strip()]
    return jsonify(narrow_job(job, summary=summary in ("1", "true"),
                              rooms=rooms or None))


@bp.post("/api/agent/codec/config-snapshot")
@bearer_allowed
def api_agent_codec_snapshot():
    body = _agent_body()
    devices = _agent_devices(body)
    workers = body.get("workers", 8)
    if type(workers) is not int or not 1 <= workers <= 32:
        abort(400, description="workers must be an integer from 1 to 32.")
    history = current_service().codec_history
    def run():
        from ..codec_config import capture_configurations
        rows = capture_configurations(devices, history.client_factory,
                                      workers=workers)
        # Into the config history too (#537), raising drift alerts as the
        # nightly pass does. Still read-only towards the codecs.
        results = history.record_capture_rows(rows)
        return {"devices": rows,
                "history": history.finish_pass(results, "agent snapshot")}
    return _start_agent_job("codec_config_snapshot", run)


@bp.post("/api/agent/codec/auto-answer-survey")
@bearer_allowed
def api_agent_auto_answer_survey():
    service = current_service()
    # `rooms` narrows a shallow config view; the live config is untouched.
    body = _agent_body()
    selected = _agent_devices(body)
    config = _runtime().config
    def run():
        from dataclasses import replace
        from ..codec_config import survey_auto_answer
        scoped = replace(config, devices=selected)
        return {"devices": survey_auto_answer(scoped, service.client)}
    return _start_agent_job("auto_answer_survey", run)


@bp.post("/api/agent/pexip/routing-report")
@bearer_allowed
def api_agent_pexip_routing_report():
    body = _agent_body()
    history_limit = body.get("history_limit", 200)
    if type(history_limit) is not int or not 1 <= history_limit <= 5000:
        abort(400, description="history_limit must be an integer from 1 to 5000.")
    client = _pexip()
    config = _runtime().config
    def run():
        from ..pexip_report import gather
        return gather(client, config, history_limit)
    return _start_agent_job("pexip_routing_report", run)


def _smoke_job(write, dial_destination=None):
    client = _pexip()
    service = current_service()
    config = _runtime().config
    def run():
        from ..pexip_smoke import run_smoke_check
        return run_smoke_check(client, config, db=service.db, write=write,
                               dial_destination=dial_destination)
    return _start_agent_job("pexip_smoke_check", run)


@bp.post("/api/agent/pexip/smoke-check")
@bearer_allowed
def api_agent_pexip_smoke_check():
    """Read-only: versions, schemas, listings, VMRs and registrations, for
    checking the node around a Pexip upgrade. Writes nothing on it."""
    body = _agent_body()
    unknown = sorted(set(body) - {"write"})
    if unknown or body.get("write") not in (None, False):
        abort(400, description="This endpoint is read-only; the write test "
                               "is POST /api/agent/pexip/smoke-check/write.")
    return _smoke_job(False)


@bp.post("/api/agent/pexip/smoke-check/write")
@bearer_allowed
def api_agent_pexip_smoke_check_write():
    """The read-only pass plus a temporary VMR (create, PIN, delete), and,
    with `dial_destination`, a dial into it that rings that endpoint."""
    body = _agent_body()
    unknown = sorted(set(body) - {"write", "dial_destination"})
    if unknown:
        abort(400, description=f"Unknown field(s): {', '.join(unknown)}.")
    destination = body.get("dial_destination")
    if destination is not None and (not isinstance(destination, str)
                                    or not destination.strip()
                                    or len(destination) > 250):
        abort(400, description="dial_destination must be a non-empty alias "
                               "of at most 250 characters.")
    return _smoke_job(True, destination.strip() if destination else None)


@bp.post("/api/agent/pexip/capture")
@bearer_allowed
def api_agent_pexip_capture():
    body = _agent_body()
    duration = body.get("duration_sec", 60)
    interval = body.get("interval_sec", 1.0)
    settle = body.get("settle_sec", 45)
    if (type(duration) is not int or not 1 <= duration <= 3600
            or not isinstance(interval, (int, float)) or not 0.25 <= interval <= 60
            or isinstance(interval, bool)
            or type(settle) is not int or not 0 <= settle <= 300):
        abort(400, description="duration/interval/settle are outside supported bounds.")
    client = _pexip()
    address = _runtime().config.pexip.address
    def run():
        from ..pexip_capture import Capture
        return Capture(client, address).run(
            duration, interval, settle_sec=settle)
    return _start_agent_job("pexip_capture", run)


@bp.post("/api/agent/crestron/probe")
@bearer_allowed
def api_agent_crestron_probe():
    controllers = _agent_body().get("controllers")
    required = {"asset_id", "school", "room", "model", "ip"}
    if (not isinstance(controllers, list)
            or any(not isinstance(row, dict) or not required <= set(row)
                   for row in controllers)):
        abort(400, description="controllers must be records with asset_id, school, room, model, and ip.")
    if not controllers or len(controllers) > 100:
        abort(400, description="controllers must contain 1 to 100 records.")
    from ..diagnostic_targets import approved_target
    config = _runtime().config
    if any(not approved_target(row.get("ip"), config) for row in controllers):
        abort(403, description="Every controller IP must be a configured device or an explicitly approved diagnostic target.")
    def run():
        from ..crestron import probe_controllers
        return {"controllers": probe_controllers(controllers)}
    return _start_agent_job("crestron_probe", run)


@bp.post("/api/agent/codec/listenport/prepare")
@bearer_allowed
def api_agent_listenport_prepare():
    service = current_service()
    body = _agent_body()
    devices = _agent_devices(body)
    client = _pexip()
    def run():
        from ..codec_fixes import prepare_listenport
        return prepare_listenport(service.client, client, devices)
    return _start_agent_job("listenport_prepare", run)


@bp.post("/api/agent/codec/listenport/apply")
@bearer_allowed
def api_agent_listenport_apply():
    service = current_service()
    resolve = _device_resolver()
    body = _agent_body()
    plan = body.get("plan")
    if not isinstance(plan, dict):
        abort(400, description="plan must be the object returned by prepare.")
    conference = body.get("conference")
    verify_dial = body.get("verify_dial", True)
    if not isinstance(verify_dial, bool):
        abort(400, description="verify_dial must be true or false.")
    needs_conference = verify_dial or "conference" in body
    if needs_conference and (not isinstance(conference, str)
                             or not conference.strip()):
        abort(400, description="conference must be a non-empty alias when verify_dial is true or conference is supplied.")
    client = _pexip()
    def run():
        from ..codec_fixes import apply_listenport
        from ..dialout_probe import DialoutProbe
        probe = DialoutProbe(client, codec_client=service.client, db=service.db)
        if not probe.node_is_idle():
            from ..codec_fixes import ApplyRefusedError
            raise ApplyRefusedError("participants are live on Pexip")
        return apply_listenport(
            plan, service.client, client,
            idle_fn=probe.codec_is_idle,
            verify_fn=(lambda device: probe.run(
                device, conference.strip())) if verify_dial else None,
            device_resolver=resolve)
    return _start_agent_job("listenport_apply", run)


@bp.post("/api/agent/codec/http-feedback/prepare")
@bearer_allowed
def api_agent_http_feedback_prepare():
    service = current_service()
    body = _agent_body()
    devices = _agent_devices(body)
    def run():
        from ..codec_fixes import prepare_http_feedback
        return prepare_http_feedback(
            service.client, devices,
            retired=service.config.http_feedback.retired_hosts())
    return _start_agent_job("http_feedback_prepare", run)


@bp.post("/api/agent/codec/http-feedback/apply")
@bearer_allowed
def api_agent_http_feedback_apply():
    service = current_service()
    resolve = _device_resolver()
    plan = _agent_body().get("plan")
    if not isinstance(plan, dict):
        abort(400, description="plan must be the object returned by prepare.")
    def run():
        from ..codec_fixes import apply_http_feedback
        return apply_http_feedback(
            plan, service.client, device_resolver=resolve,
            retired=service.config.http_feedback.retired_hosts())
    return _start_agent_job("http_feedback_apply", run)


@bp.post("/api/agent/codec/reboot/prepare")
@bearer_allowed
def api_agent_reboot_prepare():
    service = current_service()
    body = _agent_body()
    # No whole-fleet default for a power cycle.
    rooms = body.get("rooms")
    if not isinstance(rooms, list) or not rooms:
        abort(400, description="rooms is required: reboots are planned "
                               "for explicitly named codecs only.")
    devices = _agent_devices(body)
    def run():
        from ..codec_fixes import prepare_reboot
        return prepare_reboot(service.client, devices)
    return _start_agent_job("reboot_prepare", run)


@bp.post("/api/agent/codec/reboot/apply")
@bearer_allowed
def api_agent_reboot_apply():
    service = current_service()
    resolve = _device_resolver()
    body = _agent_body()
    plan = body.get("plan")
    if not isinstance(plan, dict):
        abort(400, description="plan must be the object returned by prepare.")
    override = body.get("override_school_hours", False)
    if not isinstance(override, bool):
        abort(400, description="override_school_hours must be true or false.")
    config = _runtime().config
    def run():
        from ..codec_fixes import apply_reboot
        return apply_reboot(plan, service.client, config=config,
                            allow_school_hours=override,
                            device_resolver=resolve)
    return _start_agent_job("reboot_apply", run)


def _optional_bool(body, key):
    value = body.get(key, False)
    if not isinstance(value, bool):
        abort(400, description=f"{key} must be true or false.")
    return value


@bp.post("/api/agent/codec/config/prepare")
@bearer_allowed
def api_agent_codec_config_prepare():
    """Read each named room's current value for each setting."""
    service = current_service()
    body = _agent_body()
    from ..codec_settings import PathError, normalize_request
    allow_risky = _optional_bool(body, "allow_risky")
    # No whole-fleet default for a write.
    rooms = body.get("rooms")
    if not isinstance(rooms, list) or not rooms:
        abort(400, description="rooms is required: codec settings are "
                               "planned for explicitly named codecs only.")
    devices = _agent_devices(body)
    try:
        wanted = normalize_request(
            [device.name for device in devices], body.get("settings"),
            body.get("room_settings"), allow_risky)
    except PathError as exc:
        abort(400, description=str(exc))
    def run():
        from ..codec_settings import prepare_codec_config
        return prepare_codec_config(service.client, devices, wanted,
                                    allow_risky=allow_risky)
    return _start_agent_job("codec_config_prepare", run)


@bp.post("/api/agent/codec/config/apply")
@bearer_allowed
def api_agent_codec_config_apply():
    service = current_service()
    resolve = _device_resolver()
    body = _agent_body()
    plan = body.get("plan")
    if not isinstance(plan, dict):
        abort(400, description="plan must be the object returned by prepare.")
    allow_risky = _optional_bool(body, "allow_risky")
    skip_in_call = _optional_bool(body, "skip_in_call")
    from ..codec_settings import PathError, normalize_settings
    settings = plan.get("room_settings")
    if plan.get("kind") != "codec_config" or not isinstance(settings, dict):
        abort(400, description="plan must be the object returned by "
                               "prepare_codec_config.")
    # The risky-path refusal answers before a job starts.
    try:
        for name, values in settings.items():
            normalize_settings(values, allow_risky,
                               label=f"room_settings[{name}]")
    except PathError as exc:
        abort(400, description=str(exc))
    def run():
        from ..codec_settings import apply_codec_config
        return apply_codec_config(
            plan, service.client, allow_risky=allow_risky,
            skip_in_call=skip_in_call,
            device_resolver=resolve,
            baseline_lookup=_baseline_lookup(service))
    return _start_agent_job("codec_config_apply", run)


def _baseline_lookup(service):
    """room -> {path: value} of its committed baseline, or None when it has
    none: how an apply result says whether a room is back at its baseline."""
    def lookup(name):
        from ..codec_history.history import settings_of
        try:
            version = service.codec_history.resolve(f"baseline:{name}")
        except LookupError:
            return None
        return settings_of(version.get("text") or "")
    return lookup


@bp.get("/api/agent/codec/read")
def api_agent_codec_read():
    """One getxml read of one room through the node: read-only,
    /Status and /Configuration only, answered inline (one bounded GET)."""
    service = current_service()
    from ..codec_settings import PathError, parse_location, read_codec
    name = request.args.get("room", "")
    device = _device_resolver()(name)
    if device is None:
        abort(404, description=f"Unknown codec room: {name!r}")
    try:
        location = parse_location(request.args.get("location", ""))
    except PathError as exc:
        abort(400, description=str(exc))
    raw = request.args.get("raw", "").lower() in ("1", "true", "yes")
    try:
        return jsonify(read_codec(service.client, device, location, raw=raw))
    except Exception as exc:
        abort(502, description=f"{name}: {type(exc).__name__}: {exc}")


@bp.post("/api/agent/pexip/participant-hangup/prepare")
@bearer_allowed
def api_agent_hangup_prepare():
    participant_id = required_str(_agent_body(), "participant_id")
    client = _pexip()
    def run():
        from ..pexip_actions import prepare_participant_hangup
        return prepare_participant_hangup(client, participant_id)
    return _start_agent_job("participant_hangup_prepare", run)


@bp.post("/api/agent/pexip/participant-hangup/apply")
@bearer_allowed
def api_agent_hangup_apply():
    plan = _agent_body().get("plan")
    if not isinstance(plan, dict):
        abort(400, description="plan must be the object returned by prepare.")
    client = _pexip()
    def run():
        from ..pexip_actions import apply_participant_hangup
        return apply_participant_hangup(client, plan)
    return _start_agent_job("participant_hangup_apply", run)
