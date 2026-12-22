"""Read-only restore-point checks and evidence-preserving quarantine."""

import os
import sqlite3
import uuid
from contextlib import closing
from functools import lru_cache
from pathlib import Path


def verify_backup(path):
    """Require a self-contained, readable Sentinel history and schedule copy."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("backup is not a regular file")
    stat = path.stat()
    _verify_unchanged(path.resolve(), stat.st_dev, stat.st_ino, stat.st_size,
                      stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=128)
def _verify_unchanged(path, *_identity):
    # Read-only checks of unchanged backup files need not rescan their pages
    # on every health request or schedule apply. Replacement/edits invalidate.
    # Backup files are immutable and must not depend on a live WAL sidecar.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1",
                                 uri=True)) as copy:
        if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("backup integrity check failed")
        for table in ("polls", "events", "settings", "daily_room_stats",
                      "series", "occurrences", "call_sessions", "call_legs"):
            copy.execute(f"SELECT 1 FROM {table} LIMIT 1")


def flush_file(path):
    """Finish buffered writes before a file is published as a restore point."""
    with path.open("rb+") as handle:
        os.fsync(handle.fileno())


def quarantine(path):
    """Keep bytes for investigation outside normal completed-copy retention."""
    target = path.with_name(f"recovery-{path.name.lstrip('.')}-{uuid.uuid4().hex}")
    path.rename(target)
    return target
