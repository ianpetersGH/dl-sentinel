"""The updater: back up, stop, swap, patch config, start, health-gate,
restore on failure, prune (#551).

The code and database are backed up while the service still runs (the
sqlite backup API on its own connection is safe against the live WAL
database), so the service is down only for the swap and start. The
config is copied after the stop, since pauses and other API writes
change it while the service runs (#583).

Runs as the "DL Sentinel Updater" scheduled task (SYSTEM), from the staged
package for an upgrade, or from a runtime copy for a restore, so nothing
it runs from is replaced underneath it. Every OS action goes through a
`System` (WindowsSystem in production, a fake in tests).

A request (staging/current_request.json, written by the service):

    {"upgrade_id", "mode": "upgrade" | "restore", "install_dir",
     "staging_dir" (upgrade), "backup_id" (restore), "from", "to",
     "config_values", "port", "task_name", "requested_at",
     "requested_from_ip", "health_timeout_sec", "keep_versions",
     "simulate_health_failure", "health_baseline"}
"""

import hashlib
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backups as backup_store
from . import patches as patch_mod
from .activity import updater_lock
from .dblayout import db_layout, fingerprint
from .health import baseline as health_baseline, unchanged_backup_problem
from .integrity import verify_release
from .launch import scrub_request
from .journal import (FAILED_DOWN, MANIFEST_NAME, REFUSED, ROLLED_BACK,
                      RUNNING, SUCCEEDED, Journal, latest, write_json)

UPGRADE_STEPS = ("preflight", "backup", "stop", "backup config", "swap",
                 "config", "start", "health", "prune")
RESTORE_STEPS = ("preflight", "stop", "restore", "start", "health")
# After a failed upgrade: the old build's start and health check.
RESTORED_START = "start (restored)"
RESTORED_HEALTH = "health (restored)"
REQUEST_MAX_AGE_SEC = 600
STOP_WAIT_SEC = 30
HEALTH_POLL_SEC = 5
DISK_HEADROOM = 500 * 1024 * 1024
DB_NAME = "sentinel_history.db"
CONFIG_NAME = "sentinel_config.json"
PACKAGE_NAME = "package.zip"
STAGING_KEEP = 2
RESTORE_JOURNALS_KEEP = 5
COMPONENTS = ("poller", "scheduler", "maintenance")


class StepFailed(Exception):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove(path):
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _copy(src, dst):
    src, dst = Path(src), Path(dst)
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)


def _mb(size):
    return "none" if size is None else f"{size / 2**20:.1f} MB"


def _parse_local(text):
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


def _tick_after_start(last_ok, started):
    """New UTC heartbeat versus the live startup observation.

    Old packages restored during rollback still report naive host wall time.
    Keep their existing wall-time gate, without assigning their historical
    database rows an invented offset. This is a live package compatibility
    check, not persisted downtime measurement.
    """
    if last_ok is None:
        return False
    if last_ok.tzinfo is None:
        start = started.astimezone().replace(tzinfo=None)
    else:
        last_ok = last_ok.astimezone(timezone.utc)
        start = started.astimezone(timezone.utc)
    return last_ok >= start - timedelta(seconds=5)


class Updater:
    def __init__(self, request, system, installer=None):
        """`installer`: tools/upgrade_install.py's module (plan_upgrade,
        perform_upgrade), needed for an upgrade, not a restore."""
        self.req = request
        self.sys = system
        self.installer = installer
        self.install = Path(request["install_dir"])
        self.backups_dir = self.install / "backups"
        self.staging_dir = self.install / "staging"
        self.port = int(request.get("port") or 8090)
        self.task = request.get("task_name") or "DL Sentinel"
        self.journal = None

    # -- entry --------------------------------------------------------

    def run(self):
        """Run the request to a final state; returns the journal."""
        with updater_lock(self.install):
            return self._run_locked()

    def _run_locked(self):
        if self.req.get("mode") == "restore":
            # A killed updater cannot run its finally block. Recovery owns
            # the process lock now, so no active request can still need these.
            scrub_request(self.staging_dir / "current_request.json")
        stuck = latest(self.backups_dir, prefixes=("upgrade_", "restore_"))
        if (stuck is not None and stuck.state == RUNNING
                and stuck.data.get("upgrade_id") != self.req.get("upgrade_id")):
            what = self._recover_stuck(stuck)
            if self.req.get("mode") == "upgrade":
                return self._refuse_new(
                    f"a previous upgrade was found stopped part way; it was "
                    f"{what} first. Re-request this one.")
        if self.req.get("mode") == "restore":
            return self._run_restore()
        return self._run_upgrade()

    def _new_journal(self, kind, steps):
        stamp = self.sys.now().strftime("%Y%m%d_%H%M%S")
        frm = (self.req.get("from") or {}).get("version") or "unknown"
        to = (self.req.get("to") or {}).get("version") or "unknown"
        name = (f"upgrade_{stamp}_{frm}-to-{to}" if kind == "upgrade"
                else f"restore_{stamp}_{self.req.get('backup_id') or 'latest'}")
        self.journal = Journal.create(
            self.backups_dir / name, self.req.get("upgrade_id"),
            kind, self.req.get("from"), self.req.get("to"), steps)
        self.journal.data["request"] = {
            k: v for k, v in self.req.items() if k != "config_values"}
        self.journal.save()
        return self.journal

    def _refuse_new(self, reason):
        j = self._new_journal("upgrade", UPGRADE_STEPS)
        j.fail("preflight", reason)
        return self._refuse(reason)

    def _refuse(self, reason):
        """End the run `refused`. Nothing was changed, so its backup
        payload is dropped; the journal and log stay (#583 A4)."""
        j = self.journal
        for step in j.data["steps"]:
            if step["status"] == "pending":
                j.skip(step["name"], "not run: the upgrade was refused")
        j.finish(REFUSED, reason)
        try:
            freed = backup_store.discard_payload(j.dir)
        except OSError as e:
            j.log(f"could not delete the refused run's backup: {e}")
        else:
            if freed:
                j.log(f"deleted the refused run's backup ({freed} bytes)")
        return j

    # -- upgrade ------------------------------------------------------

    def _run_upgrade(self):
        j = self._new_journal("upgrade", UPGRADE_STEPS)
        pkg = Path(self.req["staging_dir"]) / "package"
        try:
            self._step("preflight", self._preflight_upgrade, pkg)
        except StepFailed as e:
            return self._refuse(str(e))
        # Hot: the service keeps running while code and database copy.
        try:
            self._step("backup", self._backup, pkg)
        except StepFailed as e:
            return self._refuse(f"backup failed, nothing was changed: {e}")
        try:
            self._step("stop", self._stop)
        except StepFailed as e:
            self._start_and_check(self.req.get("from"), quiet=True)
            return self._refuse(f"could not stop the service, nothing was "
                                f"changed: {e}")
        try:
            self._step("backup config", self._backup_config)
        except StepFailed as e:
            self._start_and_check(self.req.get("from"), quiet=True)
            return self._refuse(f"config backup failed, nothing was "
                                f"changed: {e}")
        try:
            self._step("swap", self._swap, pkg, self._plan)
            self._step("config", self._apply_config, pkg)
            self._step("start", self._start)
            self._step("health", self._health, self.req.get("to"),
                       simulate=bool(self.req.get("simulate_health_failure")))
        except StepFailed as e:
            return self._restore_after_failure(str(e))
        try:
            self._step("prune", self._prune)
        except StepFailed as e:
            j.log(f"prune failed (upgrade stands): {e}")
        j.finish(SUCCEEDED)
        return j

    def _step(self, name, fn, *args, **kwargs):
        self.journal.begin(name)
        try:
            result = fn(*args, **kwargs)
        except StepFailed as e:
            self.journal.fail(name, str(e))
            raise
        except Exception as e:                    # anything else is a failure too
            self.journal.fail(name, f"{type(e).__name__}: {e}")
            raise StepFailed(f"{name}: {type(e).__name__}: {e}") from e
        detail = result if isinstance(result, str) else None
        self.journal.done(name, detail)
        return result

    def _preflight_upgrade(self, pkg):
        requested = _parse_local(self.req.get("requested_at"))
        if requested is None:
            raise StepFailed("request has no requested_at")
        age = (self.sys.now() - requested).total_seconds()
        if age > REQUEST_MAX_AGE_SEC:
            raise StepFailed(f"request is {int(age)} s old (max "
                             f"{REQUEST_MAX_AGE_SEC}); stage and apply again")
        if not pkg.is_dir():
            raise StepFailed(f"staged package missing: {pkg}")
        self.req["tree_sha256"] = verify_release(
            self.req["staging_dir"], self.req.get("manifest"), self.req.get("tree_sha256"))
        self._common_preflight()
        return f"request {int(age)} s old, package verified"

    def _common_preflight(self):
        if not self.sys.task_exists(self.task):
            raise StepFailed(f'scheduled task "{self.task}" not found')
        db = self.install / DB_NAME
        db_bytes = sum(p.stat().st_size for p in
                       (db, db.with_name(DB_NAME + "-wal")) if p.exists())
        needed = db_bytes * 2 + DISK_HEADROOM
        free = self.sys.disk_free(self.install)
        if free < needed:
            raise StepFailed(f"not enough disk: {free // 2**20} MB free, "
                             f"{needed // 2**20} MB needed")
        pid = self.sys.listener_pid(self.port)
        if pid is not None and not self._is_ours(pid):
            raise StepFailed(f"port {self.port} is held by "
                             f"{self.sys.process_image(pid) or 'an unknown process'}, "
                             f"not DL Sentinel; nothing was changed")
        # The first upgrade from an older server has no prepare baseline.
        # Read it before changing anything; never replace one from prepare,
        # since a problem that appeared since then is new.
        if "health_baseline" not in self.req:
            self.req["health_baseline"] = health_baseline(
                *self.sys.healthz(self.port))
            self.journal.data["request"]["health_baseline"] = self.req[
                "health_baseline"]
            self.journal.save()

    def _is_ours(self, pid):
        return self._image_is_ours(self.sys.process_image(pid))

    def _image_is_ours(self, image):
        if not image:
            return False
        ours = self.install / "python_embed" / "python.exe"
        return os.path.normcase(os.path.abspath(image)) == \
            os.path.normcase(os.path.abspath(ours))

    # -- stop / start / health ----------------------------------------

    def _stop(self):
        # Looked up before the task is ended: a service the task started
        # dies with it, and then there is no listener left to name.
        was = self.sys.listener_pid(self.port)
        self.sys.end_task(self.task)
        pid = self.sys.listener_pid(self.port)
        if pid is not None:
            image = self.sys.process_image(pid)
            if image is None:
                # Gone between netstat and the lookup: the task's service
                # still exiting (2026-12-03). The wait below sees it out.
                pid = None
            elif not self._image_is_ours(image):
                raise StepFailed(f"port {self.port} held by {image}")
            else:
                self.sys.kill(pid)
        waited = 0
        while not self.sys.port_free(self.port):
            if waited >= STOP_WAIT_SEC:
                raise StepFailed(f"port {self.port} still in use after "
                                 f"{STOP_WAIT_SEC} s")
            self.sys.sleep(1)
            waited += 1
        if pid:
            return f"stopped (pid {pid})"
        if was:
            return f'stopped (pid {was}, by ending task "{self.task}")'
        return "was not running"

    def _start(self):
        self._start_time = self.sys.now()
        self.sys.run_task(self.task)
        return f'started task "{self.task}"'

    def _health(self, build, simulate=False):
        if simulate:
            raise StepFailed("simulated health failure (drill)")
        timeout = int(self.req.get("health_timeout_sec") or 180)
        started = getattr(self, "_start_time", None) or self.sys.now()
        deadline = self.sys.monotonic() + timeout
        last = "no answer"
        while True:
            ok, why = self._healthy(build, started)
            if ok:
                return why
            last = why
            if self.sys.monotonic() >= deadline:
                raise StepFailed(f"not healthy after {timeout} s: {last}")
            self.sys.sleep(HEALTH_POLL_SEC)

    def _healthy(self, build, started):
        status, body = self.sys.healthz(self.port)
        if status is None:
            return False, "no answer on /healthz"
        if not isinstance(body, dict):
            return False, f"/healthz {status} with no JSON"
        got = body.get("build") or {}
        want_v, want_c = (build or {}).get("version"), (build or {}).get("commit")
        if want_v and got.get("version") != want_v:
            return False, f"running {got.get('version')}, expected {want_v}"
        if want_c and got.get("commit") and got.get("commit") != want_c:
            return False, f"running commit {got.get('commit')}, expected {want_c}"
        if status not in (200, 503):
            return False, f"/healthz {status}"
        components = body.get("components") or {}
        for name in COMPONENTS:
            comp = components.get(name)
            if not comp:
                return False, f"{name} missing from /healthz"
            if comp.get("expected", True) is False:
                continue
            if not comp.get("alive"):
                return False, f"{name} not alive"
            if comp.get("stale"):
                return False, f"{name} heartbeat is stale"
            last_ok = _parse_local(comp.get("last_ok"))
            if not _tick_after_start(last_ok, started):
                return False, f"{name} has not ticked since the start"
        problems = body.get("problems") or []
        # Recovery checks belong to the interrupted journal, not the new
        # request that discovered it.
        health_request = (self.journal.data.get("request", self.req)
                          if self.journal is not None else self.req)
        allowed = unchanged_backup_problem(
            body, health_request.get("health_baseline"))
        if problems and (not allowed or any(p != allowed for p in problems)):
            return False, f"/healthz {status}: {problems}"
        if (status == 503 or body.get("ok") is False) and not allowed:
            return False, f"/healthz {status}"
        if allowed:
            return True, (f"healthy on {got.get('version')} ({got.get('commit')}); "
                          f"pre-existing backup problem remains: {allowed}")
        return True, (f"healthy on {got.get('version')} "
                      f"({got.get('commit')})")

    def _start_and_check(self, build, quiet=False):
        """Best effort: bring the service back and say whether it is up."""
        try:
            self._start()
            return self._health(build)
        except Exception as e:
            if not quiet:
                raise
            self.journal.log(f"restart after a refused upgrade: {e}")
            return None

    # -- backup / swap / config ---------------------------------------

    def _backup(self, pkg):
        """Code and database, while the service runs. The manifest is
        written `complete: false`; the config copy after the stop
        completes it."""
        self._plan = plan = self.installer.plan_upgrade(pkg, self.install)
        bdir = self.journal.dir
        code = bdir / "code"
        code.mkdir(exist_ok=True)
        clock = time.perf_counter()
        existing, added = [], []
        for name in plan["replace"]:
            src = self.install / name
            if src.exists():
                _copy(src, code / name)
                existing.append(name)
            else:
                added.append(name)
        seconds = {"code_copy": round(time.perf_counter() - clock, 1)}
        db = self.install / DB_NAME
        wal = db.with_name(DB_NAME + "-wal")
        sizes = {"db": db.stat().st_size if db.exists() else None,
                 "wal": wal.stat().st_size if wal.exists() else None}
        db_info = self._backup_db(bdir / DB_NAME)
        seconds.update((db_info or {}).pop("seconds", {}))
        manifest = {
            "from": self.req.get("from"), "to": self.req.get("to"),
            "created": self.sys.now().isoformat(timespec="seconds"),
            "code_items": existing, "added_items": added,
            "config": None, "db": db_info, "hot": True,
            "sizes_before": sizes, "seconds": seconds, "complete": False}
        write_json(bdir / MANIFEST_NAME, manifest)
        self._manifest = manifest
        return (f"hot; code {seconds['code_copy']} s; "
                f"db {_mb(sizes['db'])} + wal {_mb(sizes['wal'])}: "
                + ", ".join(f"{k.replace('db_', '')} {seconds[k]} s"
                            for k in ("db_copy", "integrity", "hash")
                            if k in seconds))

    def _backup_db(self, dest):
        """The sqlite backup API on its own connection: a consistent copy
        of the live WAL database. Returns {bytes, sha256, layout,
        seconds}, or None when there is no database."""
        src = self.install / DB_NAME
        if not src.exists():
            return None
        seconds = {}
        clock = time.perf_counter()
        source = sqlite3.connect(str(src), timeout=30)
        target = sqlite3.connect(str(dest))
        try:
            source.backup(target)
            seconds["db_copy"] = round(time.perf_counter() - clock, 1)
            clock = time.perf_counter()
            check = target.execute("PRAGMA integrity_check").fetchone()[0]
            seconds["integrity"] = round(time.perf_counter() - clock, 1)
            layout = fingerprint(target)
        finally:
            target.close()
            source.close()
        if check != "ok":
            raise StepFailed(f"backup DB integrity_check: {check}")
        clock = time.perf_counter()
        digest = sha256_file(dest)
        seconds["hash"] = round(time.perf_counter() - clock, 1)
        return {"bytes": dest.stat().st_size, "sha256": digest,
                "layout": layout, "seconds": seconds}

    def _backup_config(self):
        """After the stop: the config as the service left it. Only now is
        the backup complete."""
        bdir = self.journal.dir
        manifest = self._manifest
        cfg = self.install / CONFIG_NAME
        clock = time.perf_counter()
        if cfg.exists():
            shutil.copy2(cfg, bdir / CONFIG_NAME)
            manifest["config_sha256"] = sha256_file(bdir / CONFIG_NAME)
        manifest["config"] = cfg.exists()
        manifest["seconds"]["config_copy"] = round(
            time.perf_counter() - clock, 1)
        manifest["complete"] = True
        write_json(bdir / MANIFEST_NAME, manifest)
        return (f"config {'copied' if cfg.exists() else 'absent'} in "
                f"{manifest['seconds']['config_copy']} s; backup complete")

    def _swap(self, pkg, plan):
        verify_release(self.req["staging_dir"], self.req.get("manifest"), self.req.get("tree_sha256"))
        self.installer.perform_upgrade(pkg, self.install, plan,
                                       self.journal.dir / "installer")
        return f"replaced {len(plan['replace'])} item(s)"

    def _apply_config(self, pkg):
        verify_release(self.req["staging_dir"], self.req.get("manifest"), self.req.get("tree_sha256"))
        cfg_path = self.install / CONFIG_NAME
        live = json.loads(cfg_path.read_text("utf-8"))
        all_patches = patch_mod.load(pkg / patch_mod.PATCH_DIR)
        todo = patch_mod.pending(all_patches,
                                 (self.req.get("from") or {}).get("version"))
        new, changes, unresolved = patch_mod.apply(
            live, todo, self.req.get("config_values") or {})
        if unresolved:
            raise StepFailed("config values missing: " + ", ".join(unresolved))
        if changes:
            tmp = cfg_path.with_name(cfg_path.name + ".tmp")
            tmp.write_text(json.dumps(new, indent=2) + "\n", "utf-8")
            os.replace(tmp, cfg_path)
        ok, output = self.sys.check_config(self.install, cfg_path)
        if not ok:
            raise StepFailed("--check-config failed: " + output.strip()[-800:])
        return (f"{len(changes)} change(s) from {len(todo)} patch(es); "
                "check-config ok")

    # -- restore ------------------------------------------------------

    def _restore_after_failure(self, reason):
        j = self.journal
        j.log(f"restoring the backup: {reason}")
        # The upgrade's own steps keep what happened to them: what never
        # ran says so, and the restored build's start and health check are
        # steps of their own, so the failed one is not written over.
        for step in j.data["steps"]:
            if step["status"] == "pending":
                j.skip(step["name"], "not run: the upgrade was rolled back")
        try:
            self._step("restore", self._restore_files, j.dir,
                       keep_same_layout=True)
            self._step(RESTORED_START, self._start)
            self._step(RESTORED_HEALTH, self._health, self.req.get("from"))
        except StepFailed as e:
            j.finish(FAILED_DOWN, f"{reason}; restore failed too: {e}")
            return j
        j.finish(ROLLED_BACK, reason)
        return j

    def _restore_files(self, bdir, keep_same_layout=False):
        """Put a backup back. With `keep_same_layout` (a rollback during
        the upgrade, #583 A2) the live database stays when its layout
        matches the backup's: the new build changed no tables, and what
        was written since the backup is kept. `upgrade_rollback` always
        restores the database."""
        bdir = Path(bdir)
        manifest = json.loads((bdir / MANIFEST_NAME).read_text("utf-8"))
        if not manifest.get("complete"):
            raise StepFailed(f"backup {bdir.name} is incomplete")
        # Whatever is up must be down before files move.
        self._stop()
        for name in manifest.get("added_items") or []:
            _remove(self.install / name)
        for name in manifest.get("code_items") or []:
            _remove(self.install / name)
            _copy(bdir / "code" / name, self.install / name)
        if manifest.get("config") and (bdir / CONFIG_NAME).exists():
            shutil.copy2(bdir / CONFIG_NAME, self.install / CONFIG_NAME)
        kept = keep_same_layout and self._db_layout_unchanged(manifest)
        if kept:
            self.journal.log(f"database kept: {kept}")
            return f"restored {bdir.name}; database kept: {kept}"
        if manifest.get("db"):
            for suffix in ("", "-wal", "-shm"):
                _remove(self.install / (DB_NAME + suffix))
            shutil.copy2(bdir / DB_NAME, self.install / DB_NAME)
            got = sha256_file(self.install / DB_NAME)
            if got != manifest["db"]["sha256"]:
                raise StepFailed("restored DB does not match the backup")
        return f"restored {bdir.name}"

    def _db_layout_unchanged(self, manifest):
        """A reason string when the live database's layout matches the
        backup's, else None (changed, unreadable, or an old backup with
        no layout recorded): then the database is restored."""
        want = (manifest.get("db") or {}).get("layout")
        if not want:
            return None
        try:
            live = db_layout(self.install / DB_NAME)
        except (sqlite3.Error, OSError) as e:
            self.journal.log(f"live database layout unreadable ({e}); "
                             "restoring the database")
            return None
        if live != want:
            self.journal.log("database layout changed; restoring the "
                             "database")
            return None
        return "layout unchanged"

    def _run_restore(self):
        target = self._restore_target()
        if target is None:
            j = self._new_journal("restore", RESTORE_STEPS)
            j.fail("preflight", "no complete upgrade backup to restore")
            j.finish(REFUSED, "no complete upgrade backup to restore")
            return j
        manifest = json.loads((target / MANIFEST_NAME).read_text("utf-8"))
        self.req = {**self.req, "backup_id": target.name,
                    "from": self.req.get("from"), "to": manifest.get("from")}
        j = self._new_journal("restore", RESTORE_STEPS)
        try:
            self._step("preflight", self._common_preflight)
        except StepFailed as e:
            j.finish(REFUSED, str(e))
            return j
        try:
            self._step("stop", self._stop)
            self._step("restore", self._restore_files, target)
            self._step("start", self._start)
            self._step("health", self._health, manifest.get("from"))
        except StepFailed as e:
            j.finish(FAILED_DOWN, str(e))
            return j
        j.finish(SUCCEEDED, f"restored {target.name}")
        return j

    def _restore_target(self):
        wanted = self.req.get("backup_id")
        for b in backup_store.list_backups(self.backups_dir, sizes=False):
            if not b["complete"]:
                continue
            if wanted in (None, "", "latest") or b["id"] == wanted:
                return b["path"]
        return None

    def _recover_stuck(self, stuck):
        """A journal left `running`: the updater died part way. Files are
        put back only if it had started changing them (an upgrade's swap,
        a restore's restore). Before that nothing was changed (the backup
        runs hot), so the service is just brought up. Returns what was
        done, for the new run's reason."""
        self.journal = stuck
        stuck.log("found stuck in 'running' by a new updater run; recovering")
        restoring = stuck.data.get("mode") == "restore"
        status = {s["name"]: s["status"] for s in stuck.data.get("steps", [])}
        for step in stuck.data.get("steps", []):
            if step["status"] == "running":
                stuck.fail(step["name"], "interrupted: the updater stopped")
        changing = "restore" if restoring else "swap"
        if status.get(changing) in (None, "pending", "skipped"):
            self._ensure_started(stuck.data.get("from"))
            self._refuse(f"stopped part way before the {changing}; nothing "
                         "was changed, service left running")
            return "closed (nothing had been changed)"
        if restoring:
            # Finish the restore it was asked for.
            source = self.backups_dir / str(
                (stuck.data.get("request") or {}).get("backup_id") or "")
            build, names = stuck.data.get("to"), ("start", "health")
        else:
            source = stuck.dir
            build, names = stuck.data.get("from"), (RESTORED_START,
                                                    RESTORED_HEALTH)
        try:
            self._step("restore", self._restore_files, source,
                       keep_same_layout=not restoring)
            self._step(names[0], self._start)
            self._step(names[1], self._health, build)
        except StepFailed as e:
            stuck.finish(FAILED_DOWN, f"recovery failed: {e}")
            return "found unrecoverable"
        for step in stuck.data["steps"]:
            if step["status"] == "pending":
                stuck.skip(step["name"], "not run: the updater stopped")
        if restoring:
            stuck.finish(SUCCEEDED, "restore finished by a later updater run")
        else:
            stuck.finish(ROLLED_BACK, "recovered after the updater stopped "
                         "part way")
        return "restored"

    def _ensure_started(self, build):
        """Start the service unless ours is already listening."""
        pid = self.sys.listener_pid(self.port)
        if pid is not None and self._is_ours(pid):
            self.journal.log(f"service already running (pid {pid})")
            return
        self._start_and_check(build, quiet=True)

    # -- prune --------------------------------------------------------

    def _prune(self):
        keep = int(self.req.get("keep_versions") or 2)
        deleted = backup_store.prune(self.backups_dir, keep,
                                     protect={self.journal.dir.name})
        staged = sorted((p for p in self.staging_dir.iterdir() if p.is_dir()),
                        key=lambda p: p.stat().st_mtime, reverse=True) \
            if self.staging_dir.is_dir() else []
        current = Path(self.req["staging_dir"]).name
        keep_staging = {current} | {p.name for p in staged[:STAGING_KEEP]}
        gone_staging = backup_store.prune_staging(self.staging_dir,
                                                  keep_staging)
        restores = sorted((p for p in self.backups_dir.iterdir()
                           if p.is_dir() and p.name.startswith("restore_")),
                          key=lambda p: p.name, reverse=True)
        for old in restores[RESTORE_JOURNALS_KEEP:]:
            shutil.rmtree(old, ignore_errors=True)
        freed = sum(d["bytes"] or 0 for d in deleted)
        whole = [d["id"] for d in deleted if not d.get("payload_only")]
        payloads = [d["id"] for d in deleted if d.get("payload_only")]
        self.journal.data["pruned"] = {"backups": whole,
                                       "incomplete_payloads": payloads,
                                       "staging": gone_staging,
                                       "bytes_freed": freed}
        self.journal.save()
        return (f"deleted {len(whole)} backup(s), {len(payloads)} "
                f"incomplete backup payload(s), {len(gone_staging)} "
                f"staged package(s); freed {freed // 2**20} MB")
