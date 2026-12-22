"""Upgrade backups under backups/: list and prune (#551).

Only `upgrade_*` directories are touched. The nightly
`sentinel_history-*.db` copies (maintenance keeps 14) and
`schedule_apply_*` backups are never listed or deleted here.

An updater run's backup is complete once its manifest says so. One that
is not (a refused or interrupted run) holds no backup worth keeping: it
never takes a `keep_versions` slot, and its payload goes while its
journal and log stay, so the history still reads (#583 A4).
"""

import re
import shutil
from datetime import datetime
from pathlib import Path

from .journal import JOURNAL_NAME, LOG_NAME, MANIFEST_NAME, read_json

PREFIX = "upgrade_"
_STAMP_RE = re.compile(r"^upgrade_(\d{8}_\d{6})")
# tools/upgrade_install.py's report: "  install (old):  <path>   version 2.11.0"
_LEGACY_VERSION_RE = re.compile(r"install \(old\):.*version\s+(\S+)")


def _size(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _created(path):
    m = _STAMP_RE.match(path.name)
    if m:
        return datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
    return datetime.fromtimestamp(path.stat().st_mtime)


def _captured_version(path):
    """The version whose state this backup holds (the upgrade's "from")."""
    manifest = read_json(path / MANIFEST_NAME)
    if isinstance(manifest, dict):
        version = (manifest.get("from") or {}).get("version")
        if version:
            return version
    report = path / "upgrade_report.txt"       # upgrade_install.py runs
    if report.is_file():
        m = _LEGACY_VERSION_RE.search(report.read_text("utf-8", "replace"))
        if m and m.group(1) != "unknown":
            return m.group(1)
    return None


def discard_payload(path):
    """Delete a backup's payload (code, database, config, manifest),
    keeping its journal and log. Returns the bytes freed."""
    freed = 0
    for entry in Path(path).iterdir():
        if entry.name in (JOURNAL_NAME, LOG_NAME):
            continue
        if entry.is_dir() and not entry.is_symlink():
            freed += _size(entry)
            shutil.rmtree(entry, ignore_errors=True)
        else:
            freed += entry.stat().st_size
            entry.unlink(missing_ok=True)
    return freed


def list_backups(backups_dir, sizes=True):
    """Newest first: {id, path, created, version, complete, incomplete,
    has_db, bytes}. `incomplete`: an updater run (journal or manifest)
    whose backup never completed; a by-hand upgrade_install.py backup has
    neither and is not."""
    backups_dir = Path(backups_dir)
    if not backups_dir.is_dir():
        return []
    out = []
    for path in backups_dir.iterdir():
        if not (path.is_dir() and path.name.startswith(PREFIX)):
            continue
        manifest = read_json(path / MANIFEST_NAME) or {}
        complete = bool(manifest.get("complete"))
        updater_run = ((path / MANIFEST_NAME).exists()
                       or (path / JOURNAL_NAME).exists())
        out.append({"id": path.name, "path": path,
                    "created": _created(path),
                    "version": _captured_version(path),
                    "complete": complete,
                    "incomplete": updater_run and not complete,
                    "has_db": (path / "sentinel_history.db").is_file(),
                    "bytes": _size(path) if sizes else None})
    out.sort(key=lambda b: b["created"], reverse=True)
    return out


def keep_set(backups, keep_versions=2):
    """Ids kept: every backup of the newest `keep_versions` distinct
    captured versions (by recency). A backup with no readable version is
    its own group. Incomplete backups are never kept."""
    kept, groups = set(), []
    for b in backups:
        if b.get("incomplete"):
            continue
        group = b["version"] or f"?{b['id']}"
        if group not in groups:
            if len(groups) >= keep_versions:
                continue
            groups.append(group)
        kept.add(b["id"])
    return kept


def prune(backups_dir, keep_versions=2, protect=()):
    """Delete upgrade backups outside the keep set, and the payload of
    incomplete ones older than every protected one (their journals stay).
    Returns [{"id", "bytes", "payload_only"}]. `protect` ids are never
    touched."""
    backups = list_backups(backups_dir)
    kept = keep_set(backups, keep_versions) | set(protect)
    current = [b["created"] for b in backups if b["id"] in set(protect)]
    deleted = []
    for b in backups:
        if b["id"] in kept:
            continue
        if b["incomplete"]:
            if current and b["created"] >= min(current):
                continue
            freed = discard_payload(b["path"])
            if freed:
                deleted.append({"id": b["id"], "bytes": freed,
                                "payload_only": True})
            continue
        shutil.rmtree(b["path"], ignore_errors=True)
        deleted.append({"id": b["id"], "bytes": b["bytes"],
                        "payload_only": False})
    return deleted


def prune_staging(staging_dir, keep):
    """Delete staged packages except the directory names in `keep`."""
    staging_dir = Path(staging_dir)
    deleted = []
    if not staging_dir.is_dir():
        return deleted
    for path in staging_dir.iterdir():
        if path.is_dir() and path.name not in keep:
            shutil.rmtree(path, ignore_errors=True)
            deleted.append(path.name)
    return deleted
