"""A fingerprint of a database's layout: its tables, columns, indexes,
views and triggers, not its rows (#583 A2).

After a failed health check the updater compares the live database's
fingerprint with the backup copy's, taken minutes earlier. The same
layout means the new build changed no tables, so the live database is
kept and nothing written since the backup is lost.

Column order does not count: ALTER TABLE ADD COLUMN appends, so a
migrated database and a fresh one list the same columns in a different
order. The stored SQL text is not read for the same reason.
"""

import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _layout(conn):
    objects = conn.execute(
        "SELECT type, name, tbl_name FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'").fetchall()
    layout = {}
    for kind, name, table in objects:
        entry = {"type": kind, "table": table}
        if kind in ("table", "view"):
            # (name, declared type, notnull, default, pk), by name.
            entry["columns"] = sorted(
                [c[1], (c[2] or "").upper(), c[3], c[4], c[5]]
                for c in conn.execute(f"PRAGMA table_xinfo({_q(name)})"))
        elif kind == "index":
            unique = {row[1]: row[2] for row in
                      conn.execute(f"PRAGMA index_list({_q(table)})")}
            entry["unique"] = unique.get(name, 0)
            entry["columns"] = [c[2] or "<expr>" for c in sorted(
                conn.execute(f"PRAGMA index_info({_q(name)})"))]
        layout[f"{kind}:{name}"] = entry
    return layout


def db_layout(path):
    """The layout fingerprint (hex sha256) of the database at `path`,
    read through a read-only connection. Raises sqlite3.Error or OSError
    when it cannot be read; callers treat that as "changed"."""
    path = Path(path)
    if not path.is_file():
        raise OSError(f"no database at {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return fingerprint(conn)
    finally:
        conn.close()


def fingerprint(conn):
    """The same fingerprint over an open connection."""
    canonical = json.dumps(_layout(conn), sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def store_classes():
    """The stores that add their own tables through `register_schema`,
    as the service builds them. A new one belongs here too, or the build
    fingerprint misses its tables (tests check the list)."""
    from ..closings.store import ClosingsStore
    from ..codec_history.store import CodecConfigStore
    from ..tutoring.store import TutoringStore
    return (TutoringStore, ClosingsStore, CodecConfigStore)


def fresh_layout():
    """The fingerprint of a new database built by this code: the core
    schema and migrations, then every registered store. Written into
    build_info.json at packaging time, so upgrade_prepare can say whether
    a release changes the layout."""
    from ..db import DB
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fresh.db"
        db = DB(path)
        try:
            for store in store_classes():
                store(db)
        finally:
            db.close()
        return db_layout(path)
