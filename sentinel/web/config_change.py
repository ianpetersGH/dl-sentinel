"""Config-only changes, applied to the running service with no restart
(#583 C2). Attended: the operator is present, and apply happens the moment it is
asked for. Nothing here schedules anything.

Prepare patches a copy of the live sentinel_config.json with the ops
config_patches/ uses, checks the copy with the install's own
`dl_sentinel.py --check-config`, and returns the masked diff, any new
warnings, the settings that need a restart, and a 30-minute token. It
writes nothing to the live config. Apply backs the file up, writes the
prepared config, checks it again and reloads it; any failure puts the
backup back. Signed with web.deploy_token, like the upgrade routes.
"""

import contextlib
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, request

from ..config import ConfigError, load_config, require_web_config
from ..config_reload import restart_only_changes
from ..upgrade import journal as journal_mod
from ..upgrade import patches as patch_mod
from ..upgrade import stage as stage_mod
from .common import current_service, json_body
from .upgrade import (TOKEN_TTL_SEC, backups_dir, deploy_signed, install_dir,
                      staging_root)

bp = Blueprint("config_change", __name__)

BACKUP_PREFIX = "config_"
KEEP_BACKUPS = 20
PATCH_LABEL = "config-change"
RESTART_NOTE = ("The change is on disk, but these settings take effect only "
                "at the next restart, which the operator does: ")


def _log(message):
    current_service().log(f"Config change: {message} "
                          f"(from {request.remote_addr})")


def _tokens():
    ext = current_app.extensions
    if "config_change_tokens" not in ext:
        ext["config_change_tokens"] = ({}, threading.Lock())
    return ext["config_change_tokens"]


def live_path(service):
    """The file the running service loaded, which reload re-reads."""
    return Path(service.config.raw_path or
                install_dir() / "sentinel_config.json")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _encode(config):
    return (json.dumps(config, indent=2) + "\n").encode("utf-8")


def write_atomic(path, data):
    """Swap `data` in with os.replace, as persist_device_monitor does, so
    a crash cannot leave the file half-written."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name,
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def check_file(path):
    """(ok, errors, warnings) from the running install's own
    --check-config. A check that cannot run is a failed check."""
    try:
        return stage_mod.check_config(install_dir(), path)
    except (OSError, subprocess.SubprocessError) as e:
        return False, [f"could not run --check-config: {e}"], []


def _check(config):
    """check_file on a copy of `config`. The copy holds secrets, so it is
    removed after."""
    work = staging_root() / "config_change"
    work.mkdir(parents=True, exist_ok=True)
    path = work / f"check_{secrets.token_hex(4)}.json"
    path.write_bytes(_encode(config))
    try:
        # --check-config deliberately accepts missing auth for offline tools.
        # A live change must meet the web server's startup requirements too.
        require_web_config(load_config(path).web, action="change config")
        return check_file(path)
    except ConfigError as e:
        return False, [str(e)], []
    finally:
        path.unlink(missing_ok=True)


def _upgrade_running():
    current = journal_mod.latest(backups_dir())
    if current is not None and current.state == journal_mod.RUNNING:
        return current.dir.name
    return None


def save_backup(data, now=None):
    """Copy the live config's bytes to backups/config_<stamp>.json and keep
    the newest KEEP_BACKUPS of those. Nothing else in backups/ is touched."""
    folder = backups_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    path = folder / f"{BACKUP_PREFIX}{stamp}.json"
    n = 1
    while path.exists():
        n += 1
        path = folder / f"{BACKUP_PREFIX}{stamp}_{n}.json"
    path.write_bytes(data)
    ours = sorted(p for p in folder.glob(f"{BACKUP_PREFIX}*.json")
                  if p.is_file())
    for old in ours[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)
    return path


# -- routes --------------------------------------------------------------

@bp.post("/api/admin/config/prepare")
@deploy_signed
def api_prepare():
    service = current_service()
    body = json_body()
    ops = body.get("operations")
    description = str(body.get("description") or "").strip()
    values = body.get("config_values") or {}
    if not isinstance(values, dict):
        abort(400, description="config_values must be an object.")
    try:
        patch_mod.check_ops(ops, "operations")
        if not ops:
            raise patch_mod.PatchError("operations is empty")
    except patch_mod.PatchError as e:
        abort(400, description=str(e))
    path = live_path(service)
    live_bytes = path.read_bytes()
    try:
        live = json.loads(live_bytes)
    except ValueError as e:
        abort(409, description=f"The live config is not JSON: {e}")
    patch = {"version": PATCH_LABEL, "ops": ops}
    try:
        new, changes, unresolved = patch_mod.apply(live, [patch], values)
    except (patch_mod.PatchError, TypeError, AttributeError) as e:
        abort(400, description=f"The operations do not apply: {e}")
    # A set to the value already there is not a change worth showing.
    changes = [c for c in changes if c["before"] != c["after"]]

    flags = []
    if not changes:
        flags.append({"code": "no_change",
                      "text": "the operations change nothing in the live "
                              "config"})
    if unresolved:
        flags.append({"code": "unresolved_placeholder",
                      "text": "config values missing from the laptop: "
                              + ", ".join(unresolved)})
    ok, errors, warnings = _check(new)
    _ok0, _e0, before = _check(live)
    new_warnings = [w for w in warnings if w not in before]
    if not ok:
        flags.append({"code": "config_error",
                      "text": "the new config fails --check-config: "
                              + " | ".join(errors)})
    running = _upgrade_running()
    if running:
        flags.append({"code": "upgrade_in_progress",
                      "text": f"{running} is still running"})
    needs_restart = restart_only_changes(live, new)
    result = {"description": description,
              "config_path": str(path),
              "config_diff": patch_mod.masked_changes(changes),
              "check_config": {"ok": ok, "errors": errors,
                               "new_warnings": new_warnings},
              "needs_restart": needs_restart,
              "flags": flags, "token": None, "expires_at": None}
    if needs_restart:
        result["restart_note"] = RESTART_NOTE + ", ".join(needs_restart)
    # Only a change that can go on gets a token; an upgrade in progress is
    # checked again at apply.
    if not [f for f in flags if f["code"] != "upgrade_in_progress"]:
        token = secrets.token_urlsafe(24)
        expires = time.time() + TOKEN_TTL_SEC
        table, lock = _tokens()
        with lock:
            for key in [k for k, v in table.items()
                        if v["expires"] < time.time()]:
                del table[key]
            table[token] = {"base_sha": _sha(live_bytes), "config": new,
                            "changes": result["config_diff"],
                            "needs_restart": needs_restart,
                            "description": description, "expires": expires}
        result["token"] = token
        result["expires_at"] = datetime.fromtimestamp(expires).isoformat(
            timespec="seconds")
    _log(f"prepared {len(changes)} change(s)"
         f"{' (' + description + ')' if description else ''}; "
         f"flags: {', '.join(f['code'] for f in flags) or 'none'}")
    return jsonify(result)


@bp.post("/api/admin/config/apply")
@deploy_signed
def api_apply():
    service = current_service()
    body = json_body()
    token = body.get("token")
    table, lock = _tokens()
    with lock:
        prepared = table.pop(token, None) if isinstance(token, str) else None
    if prepared is None or prepared["expires"] < time.time():
        abort(409, description="Unknown or expired token; run "
                               "prepare_config_change again.")
    running = _upgrade_running()
    if running:
        abort(409, description=f"Not applied: upgrade {running} is still "
                               "running.")
    with service._lifecycle_lock, service._config_write_lock:
        return _apply_prepared(service, prepared)


def _apply_prepared(service, prepared):
    path = live_path(service)
    new_bytes = _encode(prepared["config"])
    # Held while the file is compared and swapped, so a pause written by
    # the service itself cannot land in between.
    with service._config_write_lock:
        old_bytes = path.read_bytes()
        if _sha(old_bytes) != prepared["base_sha"]:
            abort(409, description="Not applied: sentinel_config.json "
                                   "changed since prepare; run "
                                   "prepare_config_change again.")
        backup = save_backup(old_bytes)
        write_atomic(path, new_bytes)

    def fail(stage, detail, reloaded_service):
        write_atomic(path, old_bytes)
        out = {"description": f"Not applied: {stage} failed ({detail}). "
                              f"sentinel_config.json was restored from "
                              f"{backup.name}.",
               "stage": stage, "restored": True, "backup": backup.name}
        if reloaded_service:
            try:
                service.reload_config(path)
                out["description"] += " The restored file was reloaded."
            except Exception as e:     # say so; the file is already back
                out["description"] += (f" Reloading the restored file "
                                       f"failed too: {e}. Restart the "
                                       "service.")
        else:
            out["description"] += " The running service never loaded it."
        _log(out["description"])
        return jsonify(out), 500

    ok, errors, _warnings = check_file(path)
    if not ok:
        return fail("--check-config", " | ".join(errors), False)
    try:
        summary = service.reload_config(path)
    except Exception as e:
        return fail("reload", e, True)
    out = {"applied": prepared["changes"],
           "description": prepared["description"],
           "backup": backup.name, "reload": summary,
           "needs_restart": prepared["needs_restart"]}
    if prepared["needs_restart"]:
        out["restart_note"] = RESTART_NOTE + ", ".join(
            prepared["needs_restart"])
    _log(f"applied {len(prepared['changes'])} change(s)"
         f"{' (' + prepared['description'] + ')' if prepared['description'] else ''}; "
         f"backup {backup.name}; settings reloaded: "
         f"{','.join(summary.get('settings_changed') or []) or 'none'}"
         + (f"; restart needed for {','.join(prepared['needs_restart'])}"
            if prepared["needs_restart"] else ""))
    return jsonify(out)
