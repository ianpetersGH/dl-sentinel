"""The source-filtered fetch history stays indexed on fresh and existing DBs."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sentinel.closings.store import ClosingsStore
from sentinel.db import DB


class RecentFetchIndexTests(unittest.TestCase):
    def _seed(self, conn):
        # Equal and out-of-order timestamps must not change insertion order.
        conn.executemany(
            "INSERT INTO closing_fetches "
            "(id, source, url, fetched_at_utc, changed, parse_state) "
            "VALUES (?, ?, 'https://example.invalid/feed', ?, 0, 'ok_empty')",
            [(1, "source_a", "2026-12-03T12:00:00+00:00"),
             (2, "source_b", "2026-12-03T12:00:00+00:00"),
             (3, "source_a", "2026-12-03T12:00:00+00:00"),
             (4, "source_a", "2026-12-03T11:00:00+00:00"),
             (5, "source_b", "2026-12-03T13:00:00+00:00")])
        conn.commit()

    def _assert_history_and_plan(self, db, store):
        # Explain the query actually sent by recent_fetches, including its
        # selected columns, rather than a simplified covering-index query.
        with mock.patch.object(store, "_rows", wraps=store._rows) as rows:
            recent = store.recent_fetches("source_a", limit=2)
        self.assertEqual([row["id"] for row in recent], [4, 3])
        self.assertEqual([row["id"] for row in
                          store.recent_fetches("source_b")], [5, 2])
        self.assertEqual(store.recent_fetches("missing"), [])
        sql, params = rows.call_args.args
        plan = [row[3] for row in db.conn.execute(
            "EXPLAIN QUERY PLAN " + sql, params)]
        self.assertTrue(any("idx_closing_fetches_source_id" in step
                            for step in plan), plan)
        self.assertFalse(any("TEMP B-TREE" in step for step in plan), plan)

    def test_fresh_database_reads_latest_ids_without_a_sort(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        store = ClosingsStore(db)
        self._seed(db.conn)
        self._assert_history_and_plan(db, store)

    def test_existing_database_gains_the_index_without_changing_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            # The fetch table and index shipped before this change.
            with sqlite3.connect(path) as conn:
                conn.executescript("""
                    CREATE TABLE closing_fetches (
                        id INTEGER PRIMARY KEY, source TEXT NOT NULL,
                        url TEXT NOT NULL, fetched_at_utc TEXT NOT NULL,
                        elapsed_ms INTEGER, http_status INTEGER,
                        error_class TEXT, error TEXT, body_sha256 TEXT,
                        changed INTEGER NOT NULL, headers_json TEXT,
                        parse_state TEXT NOT NULL, entry_count INTEGER);
                    CREATE INDEX idx_closing_fetches_source
                        ON closing_fetches(source, fetched_at_utc);
                """)
                self._seed(conn)
                before = conn.execute(
                    "SELECT * FROM closing_fetches ORDER BY id").fetchall()
            conn.close()

            for _ in range(2):  # A second startup must be harmless too.
                db = DB(path)
                try:
                    store = ClosingsStore(db)
                    self.assertEqual(db.conn.execute(
                        "SELECT * FROM closing_fetches ORDER BY id").fetchall(),
                        before)
                    self._assert_history_and_plan(db, store)
                    self.assertEqual(db.conn.execute(
                        "PRAGMA integrity_check").fetchone(), ("ok",))
                finally:
                    db.close()
