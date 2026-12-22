"""The closings watcher's tables and every query against them.

The watcher writes only these tables (and alerts, through the alerter). It
reads the schedule to work out impact and never writes it. Every statement
takes the shared lock (`db.locked()`); the watcher does all HTTP first and
calls in here only afterwards, so no request ever runs under the lock.
Instants are aware UTC ISO strings; `applies_date` / `date` are local.
"""

import json
import re
from datetime import datetime, timedelta, timezone

from ..timeutil import store_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS closing_bodies (
    sha256 TEXT PRIMARY KEY, body BLOB NOT NULL, first_seen_utc TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS closing_fetches (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL,
    fetched_at_utc TEXT NOT NULL, elapsed_ms INTEGER, http_status INTEGER,
    error_class TEXT, error TEXT, body_sha256 TEXT, changed INTEGER NOT NULL,
    headers_json TEXT,
    parse_state TEXT NOT NULL,
    entry_count INTEGER);
CREATE INDEX IF NOT EXISTS idx_closing_fetches_source
    ON closing_fetches(source, fetched_at_utc);
-- Source health reads the newest inserted rows, not timestamp order.
CREATE INDEX IF NOT EXISTS idx_closing_fetches_source_id
    ON closing_fetches(source, id);

CREATE TABLE IF NOT EXISTS closing_sightings (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL,
    raw_name TEXT NOT NULL, raw_status TEXT NOT NULL, raw_expires TEXT,
    first_seen_utc TEXT NOT NULL, last_seen_utc TEXT NOT NULL,
    gone_at_utc TEXT,
    seen_count INTEGER NOT NULL,
    district TEXT,             -- comma-joined when one name closes several
    match_kind TEXT NOT NULL,  -- exact | near_miss | none | site
    status TEXT,
    delay_hours REAL, at_time TEXT,
    scope TEXT,
    qualifiers TEXT, provisional INTEGER NOT NULL DEFAULT 0,
    applies_date TEXT, date_basis TEXT,
    date_conflict INTEGER NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL,
    verdict_reason TEXT);
CREATE INDEX IF NOT EXISTS idx_closing_sightings_date
    ON closing_sightings(applies_date, district);
CREATE INDEX IF NOT EXISTS idx_closing_sightings_open
    ON closing_sightings(source, gone_at_utc);

CREATE TABLE IF NOT EXISTS closing_decisions (
    id INTEGER PRIMARY KEY, district TEXT NOT NULL, date TEXT NOT NULL,
    verdict TEXT NOT NULL, until_time TEXT, decided_at_utc TEXT NOT NULL,
    before_deadline INTEGER NOT NULL, sighting_ids TEXT NOT NULL,
    impact_json TEXT,
    superseded_at_utc TEXT);
CREATE INDEX IF NOT EXISTS idx_closing_decisions_date
    ON closing_decisions(date, district);

CREATE TABLE IF NOT EXISTS closing_truth (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL, district TEXT NOT NULL,
    decision TEXT NOT NULL,
    detail TEXT, heard_at TEXT, heard_from TEXT, recorded_at_utc TEXT NOT NULL);

-- One row per alert raised, so a restart never raises it again.
CREATE TABLE IF NOT EXISTS closing_alert_marks (
    key TEXT PRIMARY KEY, raised_at_utc TEXT NOT NULL);
"""
_MIGRATIONS = ()

TRUTH_DECISIONS = ("open", "closed", "delayed", "early_dismissal", "remote")
# Headers worth keeping from a response; everything else is dropped.
KEPT_HEADERS = ("date", "age", "expires", "last-modified", "etag",
                "cache-control", "x-cache")

# Text a source rewrites on every request although nothing changed: The TV listing's
# "This page created <clock>" and the NWS collection's top-level "updated".
# Left in, every fetch stored a new ~35 KB body (#583 C4). The fetch row
# keeps its own time, so the stored body loses nothing.
VOLATILE = (
    (re.compile(rb"This page created [^<]*"), b"This page created [time]"),
    (re.compile(rb'\n    "updated": "[^"]*"'), b'\n    "updated": "[time]"'),
)
# Raw bodies are for checking a parse; the sightings keep what was parsed.
# Each source's newest body is kept whatever its age.
BODY_RETENTION_DAYS = 30
FETCH_RETENTION_DAYS = 90


def stable_body(body):
    """`body` with the per-request stamps replaced, so an unchanged page
    hashes the same."""
    for pattern, replacement in VOLATILE:
        body = pattern.sub(replacement, body)
    return body


def _cutoff(days):
    """Fetch times are aware UTC ISO strings, so the cutoff is too."""
    return store_utc(datetime.now(timezone.utc) - timedelta(days=days))


class ClosingsStore:
    def __init__(self, db):
        self.db = db
        db.register_schema(SCHEMA, _MIGRATIONS)

    def _rows(self, sql, params=()):
        with self.db.locked():
            cur = self.db.dict_cursor()
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    # -- one pass ---------------------------------------------------------

    def record_pass(self, results, now_iso, sighting_fields_fn):
        """Write one pass's fetches and sighting changes in one transaction.

        `results` is a list of fetch dicts (source, url, fetched_at_utc,
        elapsed_ms, http_status, error_class, error, body, headers,
        parse_state, entries). `sighting_fields_fn(source, entry, first_seen)`
        returns the parsed columns for a new sighting.

        A successful fetch updates the source's open sightings: one still
        listed gets last_seen and seen_count, one no longer listed gets
        gone_at. A failed fetch touches no sighting. Returns {"new": [...],
        "gone": [...]} as sighting rows.
        """
        import hashlib
        new_rows, gone_rows = [], []
        with self.db.locked() as conn:
            for r in results:
                sha = None
                changed = 0
                body = r.get("body")
                if body is not None:
                    body = stable_body(body)
                    sha = hashlib.sha256(body).hexdigest()
                    conn.execute(
                        "INSERT OR IGNORE INTO closing_bodies (sha256, body,"
                        " first_seen_utc) VALUES (?, ?, ?)",
                        (sha, body, r["fetched_at_utc"]))
                    prev = conn.execute(
                        "SELECT body_sha256 FROM closing_fetches WHERE "
                        "source = ? AND body_sha256 IS NOT NULL "
                        "ORDER BY id DESC LIMIT 1", (r["source"],)).fetchone()
                    changed = int(prev is None or prev[0] != sha)
                headers = {k: v for k, v in (r.get("headers") or {}).items()
                           if k.lower() in KEPT_HEADERS}
                conn.execute(
                    "INSERT INTO closing_fetches (source, url, fetched_at_utc,"
                    " elapsed_ms, http_status, error_class, error, body_sha256,"
                    " changed, headers_json, parse_state, entry_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (r["source"], r["url"], r["fetched_at_utc"],
                     r.get("elapsed_ms"), r.get("http_status"),
                     r.get("error_class"), r.get("error"), sha, changed,
                     json.dumps(headers) if headers else None,
                     r["parse_state"], len(r.get("entries") or [])))
                if r["parse_state"] not in ("ok_empty", "ok_entries"):
                    continue
                cur = self.db.dict_cursor()
                cur.execute("SELECT * FROM closing_sightings WHERE source = ?"
                            " AND gone_at_utc IS NULL", (r["source"],))
                open_rows = {(o["raw_name"], o["raw_status"]): dict(o)
                             for o in cur.fetchall()}
                seen = set()
                for entry in r.get("entries") or []:
                    key = (entry["name"], entry["status"])
                    if key in seen:
                        continue
                    seen.add(key)
                    if key in open_rows:
                        conn.execute(
                            "UPDATE closing_sightings SET last_seen_utc = ?,"
                            " seen_count = seen_count + 1, raw_expires = ? "
                            "WHERE id = ?",
                            (r["fetched_at_utc"], entry.get("expires"),
                             open_rows[key]["id"]))
                        continue
                    f = sighting_fields_fn(r["source"], entry,
                                           r["fetched_at_utc"])
                    cols = {"source": r["source"], "raw_name": entry["name"],
                            "raw_status": entry["status"],
                            "raw_expires": entry.get("expires"),
                            "first_seen_utc": r["fetched_at_utc"],
                            "last_seen_utc": r["fetched_at_utc"],
                            "seen_count": 1, **f}
                    names = ", ".join(cols)
                    marks = ", ".join("?" for _ in cols)
                    rid = conn.execute(
                        f"INSERT INTO closing_sightings ({names}) "
                        f"VALUES ({marks})", tuple(cols.values())).lastrowid
                    new_rows.append({"id": rid, **cols})
                for key, row in open_rows.items():
                    if key not in seen:
                        conn.execute("UPDATE closing_sightings SET "
                                     "gone_at_utc = ? WHERE id = ?",
                                     (r["fetched_at_utc"], row["id"]))
                        gone_rows.append({**row,
                                          "gone_at_utc": r["fetched_at_utc"]})
            self.db.commit()
        return {"new": new_rows, "gone": gone_rows}

    # -- sightings and fetches ---------------------------------------------

    def open_matched_sightings(self, from_date):
        """Open sightings with a district and a verdict, applying from
        `from_date` on."""
        return self._rows(
            "SELECT * FROM closing_sightings WHERE gone_at_utc IS NULL "
            "AND district IS NOT NULL AND district != '' "
            "AND applies_date >= ? ORDER BY id", (from_date,))

    def sightings(self, date=None, district=None, source=None,
                  include_unmatched=False, limit=500):
        where, params = [], []
        if date:
            where.append("applies_date = ?")
            params.append(date)
        if district:
            where.append("(',' || REPLACE(district, ', ', ',') || ',') "
                         "LIKE ?")
            params.append(f"%,{district},%")
        if source:
            where.append("source = ?")
            params.append(source)
        if not include_unmatched:
            where.append("match_kind IN ('exact', 'site')")
        sql = "SELECT * FROM closing_sightings"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY first_seen_utc DESC, id DESC LIMIT ?"
        params.append(int(limit))
        return self._rows(sql, tuple(params))

    def sightings_seen_between(self, start_utc, end_utc):
        """Every sighting alive at some point in [start, end]."""
        return self._rows(
            "SELECT * FROM closing_sightings WHERE first_seen_utc <= ? "
            "AND (gone_at_utc IS NULL OR gone_at_utc >= ?) "
            "ORDER BY first_seen_utc, id", (end_utc, start_utc))

    def get_fetch(self, fetch_id):
        rows = self._rows(
            "SELECT f.*, b.body FROM closing_fetches f LEFT JOIN "
            "closing_bodies b ON b.sha256 = f.body_sha256 WHERE f.id = ?",
            (fetch_id,))
        return rows[0] if rows else None

    def recent_fetches(self, source, limit=20):
        return self._rows(
            "SELECT id, source, fetched_at_utc, elapsed_ms, http_status, "
            "error_class, error, changed, parse_state, entry_count, "
            "headers_json, body_sha256 FROM closing_fetches WHERE source = ?"
            " ORDER BY id DESC LIMIT ?", (source, int(limit)))

    def latest_body(self, source):
        rows = self._rows(
            "SELECT b.body FROM closing_fetches f JOIN closing_bodies b "
            "ON b.sha256 = f.body_sha256 WHERE f.source = ? "
            "ORDER BY f.id DESC LIMIT 1", (source,))
        return rows[0]["body"] if rows else None

    def failures_between(self, start_utc, end_utc):
        return self._rows(
            "SELECT id, source, fetched_at_utc, error_class, error, "
            "parse_state FROM closing_fetches WHERE fetched_at_utc >= ? AND "
            "fetched_at_utc <= ? AND parse_state IN ('fetch_error', "
            "'parse_error', 'unparsed_active') ORDER BY fetched_at_utc",
            (start_utc, end_utc))

    def source_health(self, source):
        """{last_fetch, last_success, consecutive_failures, last_error,
        last_change} for one source."""
        recent = self.recent_fetches(source, limit=50)
        out = {"last_fetch": recent[0] if recent else None,
               "last_success": None, "consecutive_failures": 0,
               "last_error": None, "last_change": None}
        for f in recent:
            ok = f["parse_state"] in ("ok_empty", "ok_entries")
            if ok and out["last_success"] is None:
                out["last_success"] = f
            if not ok and out["last_error"] is None:
                out["last_error"] = f
            if f["changed"] and out["last_change"] is None:
                out["last_change"] = f["fetched_at_utc"]
        for f in recent:
            if f["parse_state"] in ("ok_empty", "ok_entries"):
                break
            out["consecutive_failures"] += 1
        return out

    # -- retention (the nightly maintenance pass) ----------------------------

    def prune_old_fetches(self, retention_days=FETCH_RETENTION_DAYS):
        """Drop fetch rows past the window, except each source's newest, so
        health still has a last fetch. Returns the row count."""
        with self.db.locked() as conn:
            cur = conn.execute(
                "DELETE FROM closing_fetches WHERE fetched_at_utc < ? AND id "
                "NOT IN (SELECT MAX(id) FROM closing_fetches GROUP BY source)",
                (_cutoff(retention_days),))
            self.db.commit()
            return cur.rowcount

    def prune_old_bodies(self, retention_days=BODY_RETENTION_DAYS,
                         batch=500):
        """Drop raw bodies that no fetch inside the window uses, keeping
        each source's newest. In batches, each its own transaction, so a
        large first prune never holds the lock for long; the keep rule is
        re-checked in every DELETE, so a body a pass has just fetched again
        is never dropped. Returns the row count."""
        cutoff = _cutoff(retention_days)
        removed = 0
        while True:
            with self.db.locked() as conn:
                cur = conn.execute(
                    "DELETE FROM closing_bodies WHERE rowid IN ("
                    " SELECT rowid FROM closing_bodies WHERE first_seen_utc < ?"
                    " AND sha256 NOT IN (SELECT body_sha256 FROM"
                    "  closing_fetches WHERE body_sha256 IS NOT NULL AND"
                    "  (fetched_at_utc >= ? OR id IN (SELECT MAX(id) FROM"
                    "   closing_fetches WHERE body_sha256 IS NOT NULL"
                    "   GROUP BY source)))"
                    " LIMIT ?)", (cutoff, cutoff, int(batch)))
                self.db.commit()
            removed += cur.rowcount
            if cur.rowcount < batch:
                return removed

    # -- decisions -------------------------------------------------------

    def current_decisions(self, from_date=None):
        sql = "SELECT * FROM closing_decisions WHERE superseded_at_utc IS NULL"
        params = ()
        if from_date:
            sql += " AND date >= ?"
            params = (from_date,)
        return self._rows(sql + " ORDER BY date, district", params)

    def decisions_for_date(self, date):
        return self._rows("SELECT * FROM closing_decisions WHERE date = ? "
                          "ORDER BY district, id", (date,))

    def write_decision(self, row, now_iso):
        """Supersede the (district, date)'s current decision and add `row`.
        Returns the new id."""
        with self.db.locked() as conn:
            conn.execute(
                "UPDATE closing_decisions SET superseded_at_utc = ? WHERE "
                "district = ? AND date = ? AND superseded_at_utc IS NULL",
                (now_iso, row["district"], row["date"]))
            rid = conn.execute(
                "INSERT INTO closing_decisions (district, date, verdict, "
                "until_time, decided_at_utc, before_deadline, sighting_ids, "
                "impact_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (row["district"], row["date"], row["verdict"],
                 row.get("until_time"), now_iso, int(row["before_deadline"]),
                 json.dumps(row["sighting_ids"]),
                 json.dumps(row.get("impact")) if row.get("impact") is not None
                 else None)).lastrowid
            self.db.commit()
            return rid

    # -- alert de-duplication ------------------------------------------------

    def claim_alert(self, key, now_iso):
        """True the first time `key` is claimed, ever; False after. Lives in
        the database, so a restart does not re-alert."""
        with self.db.locked() as conn:
            cur = conn.execute("INSERT OR IGNORE INTO closing_alert_marks "
                               "(key, raised_at_utc) VALUES (?, ?)",
                               (key, now_iso))
            self.db.commit()
            return cur.rowcount == 1

    # -- truth -------------------------------------------------------------

    def add_truth(self, date, district, decision, detail, heard_at,
                  heard_from, now_iso):
        with self.db.locked() as conn:
            rid = conn.execute(
                "INSERT INTO closing_truth (date, district, decision, detail,"
                " heard_at, heard_from, recorded_at_utc) VALUES "
                "(?, ?, ?, ?, ?, ?, ?)",
                (date, district, decision, detail, heard_at, heard_from,
                 now_iso)).lastrowid
            self.db.commit()
            return rid

    def truth_for_date(self, date):
        return self._rows("SELECT * FROM closing_truth WHERE date = ? "
                          "ORDER BY district, id", (date,))
