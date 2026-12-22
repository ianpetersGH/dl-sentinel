"""Attended, offline compaction on disposable databases only."""

from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import compact_database as compact


class CompactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.database = self.root / "scratch.db"
        self.backup = self.root / "before-compaction.db"
        with closing(sqlite3.connect(self.database)) as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA user_version=7;
                PRAGMA application_id=123;
                CREATE TABLE evidence(id INTEGER PRIMARY KEY, body TEXT);
                CREATE INDEX evidence_body ON evidence(body);
            """)
            conn.executemany("INSERT INTO evidence(body) VALUES (?)",
                             [("synthetic-secret-" + "x" * 1024,)] * 600)
            conn.commit()
            conn.execute("DELETE FROM evidence WHERE id > 3")
            conn.commit()

    def apply(self):
        return compact.compact(self.database, self.backup,
                               apply=True, service_stopped=True)

    def test_preview_changes_nothing_and_prints_no_row_values(self):
        before = self.database.read_bytes()
        output = io.StringIO()
        with redirect_stdout(output):
            code = compact.main(["--db", str(self.database),
                                 "--backup", str(self.backup)])
        self.assertEqual(code, 0)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.backup.exists())
        report = json.loads(output.getvalue())
        self.assertEqual(report["mode"], "preview")
        self.assertEqual(report["before"]["rows"], {"evidence": 3})
        self.assertNotIn("synthetic-secret", output.getvalue())

    def test_compaction_keeps_schema_counts_and_header_and_shrinks(self):
        result = self.apply()
        self.assertTrue(result["backup_verified"])
        self.assertGreater(result["bytes_reclaimed"], 100000)
        self.assertEqual(result["after"]["free_bytes"], 0)
        for key in ("layout", "rows", "user_version", "application_id"):
            self.assertEqual(result["before"][key], result["after"][key])
        self.assertEqual(result["after"]["user_version"], 7)
        self.assertEqual(result["after"]["application_id"], 123)
        self.assertEqual(self.database.stat().st_size, result["after"]["database_bytes"])
        with closing(sqlite3.connect(self.database)) as source:
            with closing(sqlite3.connect(self.backup)) as backup:
                self.assertEqual(source.execute("SELECT * FROM evidence").fetchall(),
                                 backup.execute("SELECT * FROM evidence").fetchall())
                self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(backup.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(source.execute("PRAGMA journal_mode").fetchone(), ("wal",))

    def test_backup_includes_committed_wal_data(self):
        # A process exiting without closing its connection leaves committed
        # frames in WAL. A raw copy of just scratch.db would miss this row.
        script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("INSERT INTO evidence(body) VALUES ('only-in-wal')")
db.commit()
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(self.database)], check=True)
        self.assertGreater(Path(str(self.database) + "-wal").stat().st_size, 0)
        result = self.apply()
        self.assertEqual(result["after"]["rows"], {"evidence": 4})
        with closing(sqlite3.connect(self.backup)) as backup:
            self.assertEqual(backup.execute(
                "SELECT COUNT(*) FROM evidence WHERE body='only-in-wal'").fetchone(), (1,))

    def test_apply_requires_explicit_stopped_attestation(self):
        with self.assertRaisesRegex(ValueError, "service-stopped"):
            compact.compact(self.database, self.backup, apply=True)
        self.assertFalse(self.backup.exists())

    def test_cli_runs_from_another_directory_and_refuses_without_attestation(self):
        result = subprocess.run(
            [sys.executable, str(Path(compact.__file__).resolve()),
             "--db", str(self.database), "--backup", str(self.backup), "--apply"],
            cwd=self.root, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("--service-stopped", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.backup.exists())

    def test_missing_database_is_not_created(self):
        missing = self.root / "missing.db"
        with self.assertRaisesRegex(ValueError, "does not exist"):
            compact.compact(missing, self.backup)
        self.assertFalse(missing.exists())

    def test_checkout_database_is_refused(self):
        (self.root / ".git").write_text("gitdir: elsewhere")
        protected = self.root / "sentinel_history.db"
        shutil.copy2(self.database, protected)
        with self.assertRaisesRegex(ValueError, "source checkout"):
            compact.compact(protected, self.backup)

    def test_existing_backup_and_same_source_are_refused(self):
        self.backup.write_text("keep this evidence")
        for target in (self.backup, self.database):
            with self.subTest(target=target):
                with self.assertRaisesRegex(ValueError, "new file"):
                    compact.compact(self.database, target, apply=True, service_stopped=True)
        self.assertEqual(self.backup.read_text(), "keep this evidence")

    def test_insufficient_space_changes_nothing(self):
        before = self.database.read_bytes()
        usage = shutil.disk_usage(self.root)._replace(free=0)
        with patch.object(compact.shutil, "disk_usage", return_value=usage):
            with self.assertRaisesRegex(ValueError, "free disk space"):
                self.apply()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.backup.exists())

    def test_active_reader_or_writer_refuses_before_backup(self):
        for mode in ("WAL", "DELETE"):
            for transaction in ("BEGIN", "BEGIN IMMEDIATE"):
                with self.subTest(mode=mode, transaction=transaction):
                    with closing(sqlite3.connect(self.database)) as other:
                        other.execute(f"PRAGMA journal_mode={mode}")
                        other.execute(transaction)
                        other.execute("SELECT * FROM evidence").fetchall()
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            self.apply()
                        self.assertFalse(self.backup.exists())

    def test_lock_remains_held_during_backup_and_final_verification(self):
        original = compact._snapshot
        checked = []

        def snapshot(conn):
            with closing(sqlite3.connect(self.database, timeout=0)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("SELECT COUNT(*) FROM evidence").fetchone()
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("INSERT INTO evidence(body) VALUES ('intruder')")
            checked.append(1)
            return original(conn)

        with patch.object(compact, "_snapshot", side_effect=snapshot):
            result = self.apply()
        self.assertGreaterEqual(len(checked), 3)
        self.assertEqual(result["after"]["rows"], {"evidence": 3})

    def test_invalid_source_is_not_compacted_or_backed_up(self):
        self.database.write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.DatabaseError):
            self.apply()
        self.assertEqual(self.database.read_bytes(), b"not a sqlite database")
        self.assertFalse(self.backup.exists())

    def test_backup_verification_failure_preserves_source_and_evidence(self):
        before = self.database.read_bytes()
        original = compact._snapshot
        calls = []

        def snapshot(conn):
            result = original(conn)
            calls.append(1)
            if len(calls) == 2:
                result["rows"] = {"evidence": 0}
            return result

        with patch.object(compact, "_snapshot", side_effect=snapshot):
            with self.assertRaisesRegex(RuntimeError, "source was not compacted"):
                self.apply()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertTrue(self.backup.exists())

    def test_vacuum_failure_retains_verified_backup(self):
        connect = sqlite3.connect

        def deny_vacuum(*args, **kwargs):
            conn = connect(*args, **kwargs)
            if "mode=rw" in str(args[0]):
                conn.set_authorizer(lambda action, *rest:
                                    sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ATTACH
                                    else sqlite3.SQLITE_OK)
            return conn

        with patch.object(compact.sqlite3, "connect", side_effect=deny_vacuum):
            with self.assertRaisesRegex(RuntimeError, "Verified backup retained"):
                self.apply()
        with closing(connect(self.backup)) as backup:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM evidence").fetchone(), (3,))
        with closing(connect(self.database)) as source:
            self.assertEqual(source.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(source.execute("SELECT COUNT(*) FROM evidence").fetchone(), (3,))


if __name__ == "__main__":
    unittest.main()
