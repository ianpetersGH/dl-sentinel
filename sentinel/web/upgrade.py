"""Agent-driven upgrades (#551): stage, apply, status, backups, rollback.

Every route here is signed with `web.deploy_token` (sentinel/upgrade/
signing.py), never a session or the API bearer token, and 404s while no
deploy token is configured. Staging writes only under staging/; apply
hands the swap to the "DL Sentinel Updater" scheduled task, which the
service (SYSTEM) may start.
"""

import json
import secrets
import threading
import time
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, request

from ..build import build_info
from ..constants import APP_DIR, LIVE_OCCURRENCE_STATUSES, SEV_CRITICAL
from ..timeutil import get_zone, now_utc
from ..upgrade import backups as backup_store
from ..upgrade import journal as journal_mod
from ..upgrade import launch, signing, stage as stage_mod, window
from ..upgrade.activity import UpdaterBusy, updater_lock
from ..upgrade.health import baseline as health_baseline
from ..upgrade.integrity import verify_release
from ..upgrade.system import WindowsSystem, cmd_quote
from .common import current_service, json_body, valid_flag

bp = Blueprint("upgrade", __name__)

UPDATER_TASK = "DL Sentinel Updater"
SERVICE_TASK = "DL Sentinel"
TOKEN_TTL_SEC = 30 * 60
DISK_HEADROOM = 500 * 1024 * 1024
REQUEST_FILE = "current_request.json"
REQUEST_CMD = "current_request.cmd"
LOG_TAIL_LINES = 200
FATAL_STAGE_FLAGS = {"config_error", "unresolved_placeholder"}
_MUTATION_LOCK = threading.Lock()


def serialize_mutation(view):
    """Keep clearing a journal separate from launching a new task."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        with _MUTATION_LOCK:
            return view(*args, **kwargs)
    return wrapper


# -- plumbing ------------------------------------------------------------

def install_dir():
    return Path(current_app.config.get("INSTALL_DIR") or APP_DIR)


def staging_root():
    return install_dir() / "staging"


def backups_dir():
    return install_dir() / "backups"


def _system():
    ext = current_app.extensions
    if "upgrade_system" not in ext:
        ext["upgrade_system"] = WindowsSystem()
    return ext["upgrade_system"]


def _nonces():
    ext = current_app.extensions
    if "deploy_nonces" not in ext:
        ext["deploy_nonces"] = signing.NonceStore(
            staging_root() / ".deploy_nonces.json")
    return ext["deploy_nonces"]


def _tokens():
    ext = current_app.extensions
    if "upgrade_tokens" not in ext:
        ext["upgrade_tokens"] = ({}, threading.Lock())
    return ext["upgrade_tokens"]


def deploy_signed(view):
    """Admit only a request signed with web.deploy_token. The login gate
    lets these endpoints through (auth._deploy_signed); this is their
    whole check."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        web = current_service().config.web
        if not web.deploy_token:
            abort(404, description="Not found.")
        if web.deploy_from and request.remote_addr not in web.deploy_from:
            abort(403, description=f"Deploys are not accepted from "
                                   f"{request.remote_addr}.")
        _match, why = signing.check_header(request.headers.get(signing.HEADER))
        if why:
            return jsonify({"description": f"Deploy refused: {why}."}), 401
        body = request.get_data(cache=True)
        ok, why = signing.verify(web.deploy_token,
                                 request.headers.get(signing.HEADER),
                                 request.method, request.path, body, _nonces())
        if not ok:
            return jsonify({"description": f"Deploy refused: {why}."}), 401
        return view(*args, **kwargs)
    wrapper.deploy_signed = True
    return wrapper


def _log(message):
    current_service().log(f"Upgrade: {message} (from {request.remote_addr})")


# -- shared checks -------------------------------------------------------

def window_status(service):
    tz = get_zone(service.config.timezone)
    classes = window.classes_from_db(service.db, tz, now_utc(),
                                     LIVE_OCCURRENCE_STATUSES)
    cfg = service.config.upgrade
    local_now = now_utc().astimezone(tz).replace(tzinfo=None)
    return window.evaluate(classes, local_now,
                           morning_cutoff=cfg.window_morning_cutoff,
                           no_class_within_min=cfg.no_class_within_min)


def _db_bytes():
    db = install_dir() / "sentinel_history.db"
    return sum(p.stat().st_size for p in
               (db, db.with_name(db.name + "-wal")) if p.exists())


def gate_flags(service, allow_outside_window=False):
    """The apply-time refusals as flags: [{"code", "text"}] plus the
    window and disk detail."""
    flags = []
    win = window_status(service)
    if not win["open"] and not allow_outside_window:
        flags.append({"code": "outside_window", "text": win["reason"]})
    system = _system()
    for task in (SERVICE_TASK, UPDATER_TASK):
        if not system.task_exists(task):
            flags.append({"code": "task_missing",
                          "text": f'scheduled task "{task}" is not installed'})
    needed = _db_bytes() * 2 + DISK_HEADROOM
    free = system.disk_free(install_dir())
    if free < needed:
        flags.append({"code": "disk_short",
                      "text": f"{free // 2**20} MB free, {needed // 2**20} MB needed"})
    active = service.agent_jobs.list().get("active")
    if active:
        flags.append({"code": "fleet_job_running",
                      "text": f"fleet job {active.get('id')} "
                              f"({active.get('operation')}) is running"})
    current = journal_mod.latest(backups_dir())
    if current is not None and current.state == journal_mod.RUNNING:
        flags.append({"code": "upgrade_in_progress",
                      "text": f"{current.dir.name} is still running"})
    return flags, win, {"free_bytes": free, "needed_bytes": needed}


def _write_request(req, python, script):
    """The request, and the .cmd RUN_UPDATER.bat reads to find the
    interpreter and script."""
    root = staging_root()
    root.mkdir(parents=True, exist_ok=True)
    lines = ["@echo off",
             'set "PYTHONUTF8=1"', 'set "PYTHONDONTWRITEBYTECODE=1"',
             f'set "UPDATER_MODE={req["mode"]}"',
             f'set "UPDATER_PY={cmd_quote(python)}"',
             f'set "UPDATER_SCRIPT={cmd_quote(script)}"',
             f'set "UPDATER_REQUEST={cmd_quote(root / REQUEST_FILE)}"', ""]
    journal_mod.write_json(root / REQUEST_FILE, req)
    # Bytes, not text mode: on Windows text mode would turn \r\n into \r\r\n.
    try:
        (root / REQUEST_CMD).write_bytes("\r\n".join(lines).encode("utf-8"))
    except OSError:
        (root / REQUEST_CMD).unlink(missing_ok=True)
        launch.scrub_request(root / REQUEST_FILE)
        raise


def _start_updater():
    try:
        _system().run_task(UPDATER_TASK)
    except Exception as e:
        (staging_root() / REQUEST_CMD).unlink(missing_ok=True)
        launch.scrub_request(staging_root() / REQUEST_FILE)
        abort(409, description=f'Could not start "{UPDATER_TASK}": {e}')


def _base_request(service, mode, allow_outside_window):
    cfg = service.config.upgrade
    return {"upgrade_id": uuid.uuid4().hex, "mode": mode,
            "install_dir": str(install_dir()),
            "port": current_app.config.get("SERVICE_PORT", 8090),
            "task_name": SERVICE_TASK,
            "requested_at": datetime.now().isoformat(timespec="seconds"),
            "requested_from_ip": request.remote_addr,
            "allow_outside_window": bool(allow_outside_window),
            "health_timeout_sec": cfg.health_timeout_sec,
            "keep_versions": cfg.keep_versions}


# -- routes --------------------------------------------------------------

@bp.post("/api/admin/upgrade/stage")
@deploy_signed
def api_stage():
    service = current_service()
    try:
        manifest = json.loads(request.form.get("manifest") or "")
        values = json.loads(request.form.get("config_values") or "{}")
    except ValueError:
        abort(400, description="manifest and config_values must be JSON.")
    upload = request.files.get("package")
    if upload is None:
        abort(400, description="No package uploaded.")
    allow_downgrade = request.form.get("allow_downgrade") == "true"
    try:
        result = stage_mod.stage(
            upload.read(stage_mod.MAX_UPLOAD + 1), manifest, install_dir=install_dir(),
            staging_root=staging_root(), running_build=build_info(),
            config_values=values, allow_downgrade=allow_downgrade)
    except stage_mod.StageError as e:
        _log(f"stage refused ({e.code}): {e}")
        return jsonify({"description": str(e), "flag": e.code}), 400
    flags, win, disk = gate_flags(service)
    result["flags"] = result["flags"] + flags
    result["window"] = win
    result["disk"] = disk
    health, healthy = service.health()
    result["health_baseline"] = health_baseline(200 if healthy else 503, health)
    token = secrets.token_urlsafe(24)
    expires = time.time() + TOKEN_TTL_SEC
    table, lock = _tokens()
    with lock:
        for key in [k for k, v in table.items() if v["expires"] < time.time()]:
            del table[key]
        table[token] = {"staging_dir": result["staging_dir"],
                        "tree_sha256": result["tree_sha256"],
                        "manifest": manifest, "config_values": values,
                        "from": result["from"], "to": result["to"],
                        "flags": result["flags"],
                        "health_baseline": result["health_baseline"],
                        "expires": expires}
    result["token"] = token
    result["expires_at"] = datetime.fromtimestamp(expires).isoformat(
        timespec="seconds")
    _log(f"staged {manifest['version']} ({manifest['commit']}); "
         f"flags: {', '.join(f['code'] for f in result['flags']) or 'none'}")
    return jsonify(result)


@bp.post("/api/admin/upgrade/apply")
@deploy_signed
@serialize_mutation
def api_apply():
    service = current_service()
    body = json_body()
    token = body.get("token")
    allow = valid_flag(body, "allow_outside_window", default=False)
    simulate = valid_flag(body, "simulate_health_failure", default=False)
    allow_test = valid_flag(body, "allow_test_failure", default=False)
    table, lock = _tokens()
    with lock:
        staged = table.pop(token, None) if isinstance(token, str) else None
    if staged is None or staged["expires"] < time.time():
        abort(409, description="Unknown or expired token; run stage again.")
    flags, win, _disk = gate_flags(service, allow_outside_window=allow)
    flags = [f for f in staged["flags"] if f["code"] in FATAL_STAGE_FLAGS] + flags
    if flags:
        abort(409, description="Not applied: " + "; ".join(
            f"{f['code']}: {f['text']}" for f in flags))
    req = {**_base_request(service, "upgrade", allow),
           "staging_dir": staged["staging_dir"],
           "manifest": staged["manifest"],
           "tree_sha256": staged["tree_sha256"],
           "validation": {"planner": "installed", "bootstrap": "installed-copy",
                          "trust": "authenticated deploy upload", "sandbox": False},
           "from": staged["from"], "to": staged["to"],
           "config_values": staged["config_values"],
           "health_baseline": staged["health_baseline"],
           "simulate_health_failure": simulate and allow_test}
    try:
        verify_release(staged["staging_dir"], staged["manifest"], staged["tree_sha256"])
        python, script = launch.prepare(install_dir(), req["upgrade_id"])
    except (OSError, ValueError) as exc:
        _log(f"apply refused: {exc}")
        abort(409, description="Candidate integrity or installed bootstrap failed; stage again.")
    _write_request(req, python, script)
    _start_updater()
    _log(f"apply {staged['from'].get('version')} -> "
         f"{staged['to']['version']} requested ({req['upgrade_id']}); "
         f"window: {win['reason']}")
    return jsonify({"upgrade_id": req["upgrade_id"], "accepted": True}), 202


@bp.get("/api/admin/upgrade/status")
@deploy_signed
def api_status():
    current = journal_mod.latest(backups_dir())
    out = {"build": build_info(), "journal": None, "log_tail": []}
    if current is not None:
        out["journal"] = current.data
        log = current.dir / journal_mod.LOG_NAME
        if log.is_file():
            lines = log.read_text("utf-8", "replace").splitlines()
            out["log_tail"] = lines[-LOG_TAIL_LINES:]
    return jsonify(out)


@bp.post("/api/admin/upgrade/clear")
@deploy_signed
@serialize_mutation
def api_clear():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description="A JSON object is required.")
    upgrade_id, reason = body.get("upgrade_id"), body.get("reason")
    if not isinstance(upgrade_id, str) or not upgrade_id.strip():
        abort(400, description="upgrade_id from get_upgrade_status is required.")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        abort(400, description="A reason of 1 to 500 characters is required.")
    try:
        with updater_lock(install_dir()):
            # Check the task as well as the process lock: it covers the
            # launcher before Python starts, and older packaged updaters.
            try:
                state = _system().task_state(UPDATER_TASK)
            except Exception:
                state = None
            if state not in (1, 3):
                abort(409, description="Journal not cleared: updater task is "
                      "running, queued, missing, or its state is unknown.")
            # Read again inside both locks, after checking the actual task.
            current = journal_mod.latest(backups_dir())
            if (current is None or current.state != journal_mod.RUNNING
                    or current.data.get("upgrade_id") != upgrade_id):
                abort(409, description="No matching running journal; read "
                      "get_upgrade_status again.")
            evidence = current.dir / "journal.before-clear.json"
            journal_mod.write_json(evidence, current.data)
            current.data["cleared"] = {
                "reason": reason.strip(), "from_ip": request.remote_addr,
                "previous_state": current.state, "evidence": evidence.name}
            message = ("Journal cleared by operator. No files restored, "
                       "no rollback performed, and service health not verified.")
            current.finish(journal_mod.CLEARED, message)
    except UpdaterBusy as exc:
        abort(409, description=str(exc))
    _log(f"journal {upgrade_id} cleared: {reason.strip()}")
    return jsonify({"journal": current.data, "description": message})


@bp.get("/api/admin/upgrade/backups")
@deploy_signed
def api_backups():
    cfg = current_service().config.upgrade
    rows = backup_store.list_backups(backups_dir())
    # An incomplete backup (a refused or interrupted run) is never in the
    # keep set: it holds nothing to restore (#583 A4).
    kept = backup_store.keep_set(rows, cfg.keep_versions)
    return jsonify({"keep_versions": cfg.keep_versions, "backups": [
        {"id": b["id"], "created": b["created"].isoformat(timespec="seconds"),
         "version": b["version"], "complete": b["complete"],
         "incomplete": b["incomplete"],
         "has_db": b["has_db"], "bytes": b["bytes"], "kept": b["id"] in kept}
        for b in rows]})


@bp.post("/api/admin/upgrade/rollback")
@deploy_signed
@serialize_mutation
def api_rollback():
    service = current_service()
    body = json_body()
    backup_id = body.get("backup_id")
    allow = valid_flag(body, "allow_outside_window", default=False)
    rows = {b["id"]: b for b in backup_store.list_backups(backups_dir(),
                                                          sizes=False)}
    if not isinstance(backup_id, str) or backup_id not in rows or not rows[backup_id]["complete"]:
        abort(404, description=f"No complete upgrade backup {backup_id!r}.")
    flags, _win, _disk = gate_flags(service, allow_outside_window=allow)
    if flags:
        abort(409, description="Not applied: " + "; ".join(
            f"{f['code']}: {f['text']}" for f in flags))
    req = {**_base_request(service, "restore", allow),
           "backup_id": backup_id, "from": build_info()}
    runtime = install_dir() / "updater" / "runtime"
    _write_request(req, runtime / "python_embed" / "python.exe",
                   runtime / "tools" / "remote_upgrade.py")
    _start_updater()
    _log(f"rollback to {backup_id} requested ({req['upgrade_id']})")
    return jsonify({"upgrade_id": req["upgrade_id"], "accepted": True}), 202


# -- the result, said once ------------------------------------------------

def announce_last_result(service, backups=None):
    """Raise an alert for an upgrade that rolled back or failed, once (the
    journal records that it was said).

    Returns True when there is nothing more to say, and False when the
    newest journal is not final yet: the updater writes the final state
    only after the build it started passes its health check, which is
    after that build's own start-up. The caller looks again (#558).
    """
    newest = journal_mod.latest_dir(Path(backups) if backups else
                                    APP_DIR / "backups")
    if newest is None:
        return True
    current = journal_mod.Journal.load(newest)
    if current is None:             # being rewritten this instant
        return False
    if current.data.get("announced"):
        return True
    state = current.state
    if state not in journal_mod.FINAL_STATES:
        return False
    frm = (current.data.get("from") or {}).get("version")
    to = (current.data.get("to") or {}).get("version")
    reason = current.data.get("reason") or ""
    if state == journal_mod.SUCCEEDED:
        service.log(f"Upgrade: {current.data.get('mode')} {frm} -> {to} "
                    f"succeeded ({current.dir.name})")
    elif state in (journal_mod.ROLLED_BACK, journal_mod.FAILED_DOWN):
        service.alerter.notify(
            "Upgrade Rolled Back",
            f"Upgrade to {to} rolled back: {reason}. Running "
            f"{build_info().get('version')}. Journal: {current.dir.name}.",
            severity=SEV_CRITICAL)
    current.data["announced"] = True
    current.save()
    return True

