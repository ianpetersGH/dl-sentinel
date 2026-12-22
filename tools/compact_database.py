"""Check or compact an explicitly chosen database during attended downtime.

This does not stop Sentinel, prune rows, change its schema, or restore a
backup. See runbook section 6 before using --apply on an installed database.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from sentinel.upgrade.dblayout import fingerprint  # noqa: E402

SPACE_MARGIN = 64 * 1024 * 1024


def _paths(database, backup):
    database, backup = Path(database).resolve(), Path(backup).resolve()
    if not database.is_file():
        raise ValueError(f"Database does not exist: {database}")
    for parent in database.parents:
        if (parent / ".git").exists() and database == parent / "sentinel_history.db":
            raise ValueError("Refusing the source checkout's sentinel_history.db")
    if backup == database or backup.exists():
        raise ValueError(f"Backup must be a new file: {backup}")
    if not backup.parent.is_dir():
        raise ValueError(f"Create the backup directory first: {backup.parent}")
    return database, backup


def _snapshot(conn):
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Database integrity check failed")
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    counts = {}
    for name in names:
        quoted = '"' + name.replace('"', '""') + '"'
        counts[name] = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {"integrity": "ok", "layout": fingerprint(conn), "rows": counts,
            "database_bytes": pages * page_size, "free_bytes": free * page_size,
            "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
            "application_id": conn.execute("PRAGMA application_id").fetchone()[0]}


def _same_contents(before, after):
    for field in ("layout", "rows", "user_version", "application_id"):
        if before[field] != after[field]:
            raise ValueError(f"Database {field} changed; keep the backup and investigate")


def _check_space(database, backup, size):
    # VACUUM may need twice the database size in additional space. Include
    # the backup on its volume, and check the temporary-file volume too.
    requirements = {}
    for path, needed in ((database.parent, 2 * size),
                         (backup.parent, size)):
        volume = path.stat().st_dev
        previous = requirements.get(volume, (path, 0))[1]
        requirements[volume] = (path, previous + needed)
    temporary = Path(tempfile.gettempdir())
    volume = temporary.stat().st_dev
    previous = requirements.get(volume, (temporary, 0))[1]
    requirements[volume] = (temporary, max(previous, 2 * size))
    for path, needed in requirements.values():
        if shutil.disk_usage(path).free < needed + SPACE_MARGIN:
            raise ValueError(f"Not enough free disk space on the volume containing {path}")


def compact(database, backup, *, apply=False, service_stopped=False):
    """Return counts/layout/sizes only. No configuration or row values are read out."""
    database, backup = _paths(database, backup)
    if apply and not service_stopped:
        raise ValueError("--apply requires --service-stopped after the runbook shutdown checks")
    result = {"mode": "apply" if apply else "preview",
              "database": str(database), "backup": str(backup)}
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(database.as_uri() + f"?mode={mode}",
                                 uri=True, timeout=1)) as source:
        if apply:
            # Retain an exclusive lock across commits, backup and VACUUM.
            # A competing connection must fail this before a backup is made.
            source.execute("PRAGMA locking_mode=EXCLUSIVE")
            source.execute("BEGIN EXCLUSIVE")
            source.commit()
        else:
            source.execute("BEGIN")
        before = _snapshot(source)
        result["before"] = before
        _check_space(database, backup, before["database_bytes"])
        if not apply:
            return result

        # Reserve the exact backup name without overwriting any prior copy.
        with backup.open("xb"):
            pass
        try:
            with closing(sqlite3.connect(backup, timeout=1)) as target:
                source.backup(target)
                # Make the backup a self-contained file, including committed
                # source WAL frames. There is no raw main-file copying here.
                target.execute("PRAGMA journal_mode=DELETE")
                checked = _snapshot(target)
                _same_contents(before, checked)
        except Exception as exc:
            raise RuntimeError(
                "Backup could not be verified; source was not compacted. "
                f"Unverified backup retained at {backup}") from exc
        result["backup_verified"] = True
        try:
            source.execute("VACUUM")
            checkpoint = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint[0] != 0:
                raise ValueError("Could not finish the WAL checkpoint")
            after = _snapshot(source)
            _same_contents(before, after)
        except Exception as exc:
            raise RuntimeError(
                f"Compaction did not finish its checks. Verified backup retained at {backup}; "
                "keep Sentinel stopped and investigate before restoring or restarting") from exc
        result["after"] = after
        result["bytes_reclaimed"] = before["database_bytes"] - after["database_bytes"]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True,
                        help="new backup filename in an existing directory")
    parser.add_argument("--apply", action="store_true", help="back up, verify, then compact")
    parser.add_argument("--service-stopped", action="store_true",
                        help="attest that service, watchdog and updater are stopped")
    args = parser.parse_args(argv)
    try:
        result = compact(args.db, args.backup, apply=args.apply,
                         service_stopped=args.service_stopped)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"Compaction refused or failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
