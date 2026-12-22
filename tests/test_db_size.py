"""Database size (#583 C4): the per-table size report, its route and MCP
tool, the closings body de-duplication and the closings retention."""

import hashlib
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fixtures import WebTestCase
from helpers import TEST_API_TOKEN
from sentinel import db_stats
from sentinel.closings.store import (BODY_RETENTION_DAYS,
                                     FETCH_RETENTION_DAYS, ClosingsStore,
                                     stable_body)
from sentinel.db import DB
from sentinel.maintenance import MaintenanceThread

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "closings"


def ago(days, minutes=0):
    return (datetime.now(timezone.utc)
            - timedelta(days=days, minutes=minutes)).isoformat()


class FileDBCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = DB(Path(tmp.name) / "sentinel_history.db")
        self.addCleanup(self.db.close)


class StatsTests(FileDBCase):
    def by_name(self, report):
        return {t["name"]: t for t in report["tables"]}

    def test_estimate_reports_rows_bytes_and_file_figures(self):
        for i in range(200):
            self.db.fleet.record_poll("Room A", f"2026-12-01T09:{i % 60:02d}",
                                      "OK", 20)
        ClosingsStore(self.db)
        with self.db.locked() as conn:
            conn.execute("INSERT INTO closing_bodies VALUES (?, ?, ?)",
                         ("a" * 64, b"x" * 50000, ago(1)))
            conn.commit()

        report = db_stats.collect(self.db)
        self.assertEqual(report["method"], "estimate"
                         if not _has_dbstat() else "dbstat")
        tables = self.by_name(report)
        self.assertEqual(tables["polls"]["rows"], 200)
        self.assertEqual(tables["closing_bodies"]["rows"], 1)
        # The body is the biggest thing in it, and the list is sorted.
        self.assertEqual(report["tables"][0]["name"], "closing_bodies")
        self.assertGreaterEqual(tables["closing_bodies"]["bytes"], 50000)
        self.assertGreater(tables["polls"]["index_bytes"], 0)
        self.assertEqual(report["file_bytes"],
                         report["page_size"] * report["page_count"])
        self.assertGreater(report["wal_bytes"], 0)
        self.assertIn("elapsed_ms", report)
        self.assertNotIn("sqlite_sequence", tables)

    def test_empty_tables_are_listed(self):
        report = db_stats.collect(self.db)
        series = self.by_name(report)["series"]
        self.assertEqual(series["rows"], 0)
        # dbstat counts an empty table's root pages; the estimate has no
        # rows to multiply.
        if report["method"] == "estimate":
            self.assertEqual(series["bytes"], 0)
        else:
            self.assertEqual(series["bytes"] % report["page_size"], 0)

    def test_runs_while_the_service_holds_its_lock(self):
        held, release = threading.Event(), threading.Event()

        def hold():
            with self.db.locked():
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        held.wait(5)
        out = []
        reader = threading.Thread(target=lambda: out.append(
            db_stats.collect(self.db)))
        reader.start()
        reader.join(10)
        self.assertEqual(len(out), 1, "the size read waited on the lock")

    def test_the_connection_is_read_only(self):
        conn = db_stats._open_read_only(self.db.path)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE nope (x)")

    def test_dbstat_sizes_are_summed_per_table_with_its_indexes(self):
        real = sqlite3.connect(str(self.db.path))
        self.addCleanup(real.close)
        sizes = [("polls", 8192), ("idx_polls_ts", 4096),
                 ("idx_polls_device_ts", 4096), ("series", 4096)]

        class WithDbstat:
            def execute(self, sql, *args):
                if "dbstat" in sql:
                    return real.execute("SELECT ?, ? " + " UNION ALL SELECT ?, ?"
                                        * (len(sizes) - 1),
                                        [v for row in sizes for v in row])
                return real.execute(sql, *args)

        report = db_stats._report(WithDbstat())
        self.assertEqual(report["method"], "dbstat")
        tables = self.by_name(report)
        self.assertEqual((tables["polls"]["table_bytes"],
                          tables["polls"]["index_bytes"],
                          tables["polls"]["bytes"]), (8192, 8192, 16384))
        self.assertEqual(tables["events"]["bytes"], 0)
        self.assertNotIn("note", report)

    def test_an_in_memory_database_is_read_through_its_own_connection(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        report = db_stats.collect(db)
        self.assertEqual(report["wal_bytes"], 0)
        self.assertNotIn("path", report)
        self.assertIn("polls", self.by_name(report))


def _has_dbstat():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("SELECT 1 FROM dbstat LIMIT 1")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


class RouteTests(WebTestCase):
    logged_in = False

    def test_bearer_read(self):
        response = self.client.get(
            "/api/db-stats",
            headers={"Authorization": f"Bearer {TEST_API_TOKEN}"})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertIn("polls", {t["name"] for t in body["tables"]})
        self.assertIn("freelist_count", body)

    def test_login_required(self):
        self.assertEqual(self.client.get("/api/db-stats").status_code, 401)


class StableBodyTests(unittest.TestCase):
    def test_tv_listing_page_clock_is_replaced(self):
        page = (FIXTURES / "tv_central_county_quiet.html").read_bytes()
        later = page.replace(b"11/12/2026 11:43:44 AM", b"12/3/2026 7:19:46 PM")
        self.assertNotEqual(page, later)
        self.assertEqual(stable_body(page), stable_body(later))
        self.assertIn(b"This page created [time]", stable_body(page))
        # Nothing else moves.
        self.assertEqual(len(stable_body(page).splitlines()),
                         len(page.splitlines()))

    def test_nws_collection_updated_is_replaced_but_alert_times_are_not(self):
        feed = (FIXTURES / "nws_active_2026-11-12.json").read_bytes()
        later = feed.replace(b'"updated": "2026-11-12T16:45:28+00:00"',
                             b'"updated": "2026-11-12T16:50:00+00:00"')
        self.assertNotEqual(feed, later)
        self.assertEqual(stable_body(feed), stable_body(later))
        # An alert's own (deeper) "updated" is content and stays.
        inner = feed.count(b'"updated"') - 1
        self.assertEqual(stable_body(feed).count(b'"updated": "[time]"'), 1)
        self.assertEqual(stable_body(feed).count(b'"updated"'), inner + 1)

    def test_other_bodies_pass_through(self):
        self.assertEqual(stable_body(b"[\n]"), b"[\n]")


class ClosingsRetentionTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.store = ClosingsStore(self.db)

    def fetch(self, source, body, when):
        self.store.record_pass([{
            "source": source, "url": f"https://example.invalid/{source}",
            "fetched_at_utc": when, "body": body, "headers": {},
            "parse_state": "ok_empty", "entries": []}],
            when, lambda *a: {})

    def count(self, table):
        return self.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_a_restamped_tv_listing_page_is_stored_once_and_not_changed(self):
        page = (FIXTURES / "tv_central_county_quiet.html").read_bytes()
        self.fetch("tv_central_county", page, ago(0, 10))
        self.fetch("tv_central_county",
                   page.replace(b"11:43:44 AM", b"11:48:44 AM"), ago(0, 5))
        self.assertEqual(self.count("closing_bodies"), 1)
        rows = self.store.recent_fetches("tv_central_county")
        self.assertEqual([r["changed"] for r in rows], [0, 1])
        sha = rows[0]["body_sha256"]
        self.assertEqual(sha, hashlib.sha256(stable_body(page)).hexdigest())
        self.assertEqual(self.store.latest_body("tv_central_county"),
                         stable_body(page))

    def test_old_fetches_go_but_each_sources_newest_stays(self):
        old = FETCH_RETENTION_DAYS + 1
        self.fetch("nws", b"a", ago(old, 30))
        self.fetch("nws", b"b", ago(0))
        self.fetch("ps_hilltop", b"c", ago(old, 20))
        self.fetch("ps_hilltop", b"d", ago(old, 10))
        self.assertEqual(self.store.prune_old_fetches(), 2)
        left = self.db.conn.execute(
            "SELECT source, body_sha256 FROM closing_fetches ORDER BY id")
        self.assertEqual([r[0] for r in left],
                         ["nws", "ps_hilltop"])
        self.assertEqual(self.store.prune_old_fetches(), 0)

    def test_bodies_only_old_fetches_used_go_in_batches(self):
        old = BODY_RETENTION_DAYS + 1
        for i in range(5):
            self.fetch("tv_north_county", b"old %d" % i, ago(old, 60 - i))
        # Seen long ago and again today: stays.
        self.fetch("tv_south_county", b"again", ago(old, 50))
        self.fetch("tv_south_county", b"between", ago(old, 40))
        self.fetch("tv_south_county", b"again", ago(0, 5))
        # A source that has not answered since: its newest body stays.
        self.fetch("nws", b"last nws", ago(old, 30))
        self.fetch("tv_north_county", b"today", ago(0))
        self.assertEqual(self.count("closing_bodies"), 9)

        self.assertEqual(self.store.prune_old_bodies(batch=2), 6)
        kept = {r[0] for r in self.db.conn.execute(
            "SELECT body FROM closing_bodies")}
        self.assertEqual(kept, {b"again", b"last nws", b"today"})
        # Fetch rows are untouched; their body reads back as missing.
        self.assertEqual(self.count("closing_fetches"), 10)
        first = self.db.conn.execute(
            "SELECT MIN(id) FROM closing_fetches").fetchone()[0]
        self.assertIsNone(self.store.get_fetch(first)["body"])
        self.assertEqual(self.store.prune_old_bodies(), 0)


class MaintenancePruneTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.backup_dir = Path(tmp.name)
        self.log = []

    def tick(self, store):
        MaintenanceThread(self.db, self.log.append, None,
                          backup_dir=self.backup_dir,
                          now_fn=lambda: datetime(2026, 12, 4, 3, 30),
                          closings_store=store).tick()

    def test_the_nightly_pass_prunes_closings(self):
        store = ClosingsStore(self.db)
        for i, when in enumerate((ago(FETCH_RETENTION_DAYS + 1),
                                  ago(BODY_RETENTION_DAYS + 1), ago(0))):
            store.record_pass([{
                "source": "nws", "url": "u", "fetched_at_utc": when,
                "body": b"%d" % i, "headers": {}, "parse_state": "ok_empty",
                "entries": []}], when, lambda *a: {})
        self.tick(store)
        self.assertEqual(self.db.conn.execute(
            "SELECT COUNT(*) FROM closing_fetches").fetchone()[0], 2)
        self.assertEqual(self.db.conn.execute(
            "SELECT body FROM closing_bodies").fetchall(), [(b"2",)])
        self.assertTrue(any("pruned 1 closings fetch row(s)" in line
                            and "2 raw page(s)" in line for line in self.log))

    def test_a_failed_prune_is_logged_and_the_pass_goes_on(self):
        class Broken:
            def prune_old_fetches(self):
                raise sqlite3.OperationalError("disk I/O error")

        self.tick(Broken())
        self.assertTrue(any("closings prune failed" in line
                            for line in self.log))

    def test_without_a_store_nothing_is_pruned(self):
        self.tick(None)
        self.assertFalse(any("closings" in line for line in self.log))


if __name__ == "__main__":
    unittest.main()
