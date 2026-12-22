"""How big the database is, and which tables make it so (#583 C4).

Read-only. It opens its own read-only connection, so a scan of a large file
never holds the service's lock and never blocks a write (WAL readers do not
block writers). An in-memory database has no file to reopen and is read
through the service's connection under its lock; only tests use one.

With SQLite's `dbstat` table the sizes are exact page counts. Without it
(Python's bundled SQLite often lacks it) each table's size is its row count
times the average stored length of its newest rows, an estimate.
"""

import os
import time
from pathlib import Path

# Rows sampled per table for the estimate; the newest, which is what is
# growing now.
SAMPLE_ROWS = 500
# A row's record header, rowid and cell pointer, beyond its column bytes.
ROW_OVERHEAD = 12


def collect(db):
    """The size report for `db` (a sentinel.db.DB)."""
    started = time.monotonic()
    if str(db.path) == ":memory:":
        with db.locked() as conn:
            report = _report(conn)
        report["wal_bytes"] = 0
    else:
        conn = _open_read_only(db.path)
        try:
            report = _report(conn)
        finally:
            conn.close()
        report["wal_bytes"] = _file_size(f"{db.path}-wal")
        report["path"] = str(db.path)
    report["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return report


def _open_read_only(path):
    import sqlite3
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _report(conn):
    import sqlite3
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    tables, indexes = _schema(conn)
    try:
        tables_out = _from_dbstat(conn, tables, indexes)
        method = "dbstat"
    except sqlite3.OperationalError:
        tables_out = _estimate(conn, tables, indexes)
        method = "estimate"
    tables_out.sort(key=lambda t: (-t["bytes"], t["name"]))
    report = {
        "method": method,
        "sqlite_version": sqlite3.sqlite_version,
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist,
        "file_bytes": page_size * page_count,
        "free_bytes": page_size * freelist,
        "tables": tables_out,
    }
    if method == "estimate":
        report["note"] = ("No dbstat in this SQLite: bytes are row counts "
                          "times the average length of the newest "
                          f"{SAMPLE_ROWS} rows, without page overhead.")
    return report


def _schema(conn):
    """([table names], {index name: table name}), sqlite_ internals left
    out of the tables but kept as indexes of their table."""
    tables, indexes = [], {}
    for kind, name, table in conn.execute(
            "SELECT type, name, tbl_name FROM sqlite_master "
            "WHERE type IN ('table', 'index') ORDER BY name"):
        if kind == "table":
            if not name.startswith("sqlite_"):
                tables.append(name)
        else:
            indexes[name] = table
    return tables, indexes


def _count(conn, table):
    return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


def _from_dbstat(conn, tables, indexes):
    sizes = dict(conn.execute(
        "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name").fetchall())
    out = []
    for table in tables:
        index_bytes = sum(sizes.get(ix, 0) for ix, owner in indexes.items()
                          if owner == table)
        table_bytes = sizes.get(table, 0)
        out.append({"name": table, "rows": _count(conn, table),
                    "bytes": table_bytes + index_bytes,
                    "table_bytes": table_bytes, "index_bytes": index_bytes})
    return out


def _estimate(conn, tables, indexes):
    out = []
    for table in tables:
        rows = _count(conn, table)
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        avg_row = _avg_length(conn, table, columns) + ROW_OVERHEAD if rows else 0
        index_bytes = 0
        for ix, owner in indexes.items():
            if owner != table or not rows:
                continue
            ix_cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{ix}")')
                       if r[2] is not None]
            index_bytes += rows * (_avg_length(conn, table, ix_cols)
                                   + ROW_OVERHEAD)
        table_bytes = round(rows * avg_row)
        index_bytes = round(index_bytes)
        out.append({"name": table, "rows": rows,
                    "bytes": table_bytes + index_bytes,
                    "table_bytes": table_bytes, "index_bytes": index_bytes,
                    "avg_row_bytes": round(avg_row)})
    return out


def _avg_length(conn, table, columns):
    """Average summed byte length of `columns` over the newest rows.
    length() of a BLOB reads its size without loading it."""
    if not columns:
        return 0
    total = " + ".join(f'COALESCE(length("{c}"), 0)' for c in columns)
    value = conn.execute(
        f'SELECT AVG(n) FROM (SELECT {total} AS n FROM "{table}" '
        f"ORDER BY rowid DESC LIMIT {SAMPLE_ROWS})").fetchone()[0]
    return value or 0
