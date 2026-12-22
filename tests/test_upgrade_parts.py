"""The pieces of agent-driven upgrades (#551): request signing, config
patches, the upgrade window and backup pruning."""

import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from sentinel.upgrade import (backups, dblayout, patches, signing, stage,
                              versions, window)

TOKEN = "k" * 40


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.nonces = signing.NonceStore()

    def check(self, header, body=b"{}", path="/api/admin/upgrade/apply",
              now=1_000_000, token=TOKEN, method="POST"):
        return signing.verify(token, header, method, path, body,
                              self.nonces, now=now)

    def header(self, body=b"{}", path="/api/admin/upgrade/apply",
               now=1_000_000, token=TOKEN, method="POST"):
        return signing.make_header(token, method, path, body, now=now)

    def test_a_signed_request_is_accepted_once(self):
        h = self.header()
        self.assertEqual(self.check(h), (True, None))
        ok, why = self.check(h)
        self.assertFalse(ok)
        self.assertIn("replayed", why)

    def test_the_signature_covers_method_path_and_body(self):
        h = self.header()
        self.assertEqual(self.check(h, body=b'{"x":1}')[1], "bad signature")
        h = self.header()
        self.assertEqual(self.check(h, path="/api/admin/upgrade/rollback")[1],
                         "bad signature")
        h = self.header()
        self.assertEqual(self.check(h, method="GET")[1], "bad signature")
        h = self.header(token="x" * 40)
        self.assertEqual(self.check(h)[1], "bad signature")

    def test_stale_and_future_requests_are_refused(self):
        for skew in (-301, 301):
            h = self.header(now=1_000_000 + skew)
            ok, why = self.check(h)
            self.assertFalse(ok)
            self.assertIn("clock", why)

    def test_malformed_or_missing_headers_and_no_token(self):
        for bad in (None, "", "v1 ts=1 nonce=zz sig=00", "Bearer abc"):
            self.assertFalse(self.check(bad)[0], bad)
        self.assertIn("not enabled", self.check(self.header(), token="")[1])

    def test_nonces_survive_a_restart_through_their_file(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "nonces.json"
        h = self.header()
        first = signing.NonceStore(path)
        self.assertTrue(signing.verify(TOKEN, h, "POST",
                                       "/api/admin/upgrade/apply", b"{}",
                                       first, now=1_000_000)[0])
        second = signing.NonceStore(path)
        self.assertFalse(signing.verify(TOKEN, h, "POST",
                                        "/api/admin/upgrade/apply", b"{}",
                                        second, now=1_000_010)[0])


class VersionTests(unittest.TestCase):
    def test_versions_compare_numerically(self):
        self.assertTrue(versions.newer("2.10.0", "2.9.9"))
        self.assertFalse(versions.newer("2.12.0", "2.12.0"))
        self.assertEqual(versions.parse("v2.12.1"), (2, 12, 1))
        with self.assertRaises(ValueError):
            versions.parse("2.12")


class PatchTests(unittest.TestCase):
    BASE = {"web": {"api_token": "old"},
            "devices": [{"name": "Room A", "ip": "10.0.0.1"}]}

    def patch(self, version, *ops):
        return {"version": version, "ops": list(ops)}

    def test_each_op(self):
        p = self.patch("2.13.0",
                       {"op": "add_if_absent", "path": "web.api_token",
                        "value": "ignored"},
                       {"op": "add_if_absent", "path": "upgrade.keep_versions",
                        "value": 2},
                       {"op": "set", "path": "web.users", "value": []},
                       {"op": "rename", "path": "web.api_token",
                        "to": "web.token"},
                       {"op": "upsert_device", "name": "Room A",
                        "fields": {"ip": "10.0.0.9"}},
                       {"op": "upsert_device", "name": "Room B",
                        "fields": {"ip": "10.0.0.2"}},
                       {"op": "remove_device", "name": "Room A"},
                       {"op": "remove", "path": "web.users"})
        new, changes, unresolved = patches.apply(self.BASE, [p])
        self.assertEqual(new["web"], {"token": "old"})
        self.assertEqual(new["upgrade"], {"keep_versions": 2})
        self.assertEqual(new["devices"], [{"name": "Room B", "ip": "10.0.0.2"}])
        self.assertEqual(unresolved, [])
        self.assertEqual(self.BASE["web"], {"api_token": "old"})  # untouched
        self.assertEqual([c["op"] for c in changes],
                         ["add_if_absent", "set", "rename", "upsert_device",
                          "upsert_device", "remove_device", "remove"])

    def test_placeholders_fill_from_the_laptop_or_are_reported(self):
        p = self.patch("2.13.0", {"op": "add_if_absent", "path": "web2",
                                  "value": {"t": "${laptop:web.deploy_token}",
                                            "u": "${laptop:web.users}",
                                            "k": "${generate:hex32}"}})
        laptop = {"web": {"deploy_token": "d" * 40}}
        new, _changes, unresolved = patches.apply(
            {}, [p], laptop, generate=lambda kind: "G")
        self.assertEqual(new["web2"]["t"], "d" * 40)
        self.assertEqual(new["web2"]["k"], "G")
        self.assertEqual(unresolved, ["web.users"])
        self.assertEqual(patches.laptop_paths([p]),
                         ["web.deploy_token", "web.users"])

    def test_pending_runs_every_newer_patch_in_order(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for v in ("2.10.0", "2.12.0", "2.13.0"):
            Path(tmp, f"{v}.json").write_text(json.dumps(
                self.patch(v, {"op": "set", "path": "seen", "value": v})))
        loaded = patches.load(tmp)
        todo = patches.pending(loaded, "2.11.0")
        self.assertEqual([p["version"] for p in todo], ["2.12.0", "2.13.0"])
        new, _c, _u = patches.apply({}, todo)
        self.assertEqual(new["seen"], "2.13.0")

    def test_a_malformed_patch_fails_loudly(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        Path(tmp, "2.13.0.json").write_text(json.dumps(
            self.patch("2.13.0", {"op": "explode", "path": "x"})))
        with self.assertRaises(patches.PatchError):
            patches.load(tmp)

    def test_secrets_are_masked_in_the_diff(self):
        p = self.patch("2.13.0", {"op": "add_if_absent", "path": "web.deploy_token",
                                  "value": "abcdefgh12"},
                       {"op": "set", "path": "web.users", "value": [
                           {"username": "ian", "password_hash": "pbkdf2:xyz"}]})
        _new, changes, _u = patches.apply({"web": {}}, [p])
        masked = patches.masked_changes(changes)
        self.assertEqual(masked[0]["after"], "****12")
        self.assertEqual(masked[0]["before"], "(absent)")
        self.assertEqual(masked[1]["after"][0]["password_hash"], "****yz")
        self.assertEqual(masked[1]["after"][0]["username"], "ian")
        json.dumps(masked)                                 # serialisable

    def test_the_shipped_patches_load(self):
        root = Path(__file__).resolve().parent.parent
        loaded = patches.load(root / "config_patches")
        self.assertIn("2.12.0", [p["version"] for p in loaded])


def cls(name, start, end, status="pending", live=False, paused=False,
        day=datetime(2026, 12, 3)):
    s = datetime.combine(day.date(), datetime.strptime(start, "%H:%M").time())
    e = datetime.combine(day.date(), datetime.strptime(end, "%H:%M").time())
    return {"name": name, "start": s, "end": e, "status": status,
            "live": live, "paused": paused}


class WindowTests(unittest.TestCase):
    DAY = [cls("French 3", "08:00", "08:45", "completed"),
           cls("ASL", "13:58", "14:45", "completed"),
           cls("Psychology PM", "14:00", "14:50", "completed")]

    def at(self, hhmm, classes=None):
        now = datetime(2026, 12, 3, *map(int, hhmm.split(":")))
        return window.evaluate(self.DAY if classes is None else classes, now)

    def test_open_after_the_last_class_until_seven(self):
        self.assertTrue(self.at("14:51")["open"])
        self.assertIn("14:50", self.at("16:00")["reason"])
        early = window.evaluate([], datetime(2026, 12, 4, 6, 30))
        self.assertTrue(early["open"])

    def test_closed_while_classes_remain_today(self):
        result = self.at("14:30")
        self.assertFalse(result["open"])
        self.assertEqual(result["next_open"], "2026-12-03T14:50")
        self.assertFalse(self.at("10:00")["open"])

    def test_a_class_on_air_closes_it_whatever_the_time(self):
        live = [cls("Evening", "18:00", "19:00", "active", live=True)]
        self.assertFalse(self.at("18:30", live)["open"])

    def test_a_class_starting_soon_closes_it(self):
        one_off = self.DAY + [cls("One-off", "16:20", "17:00")]
        result = self.at("16:00", one_off)
        self.assertFalse(result["open"])
        self.assertIn("16:20", result["reason"])
        # ...and so does the first bell tomorrow, seen from 07:40.
        tomorrow = [cls("French 3", "08:00", "08:45",
                        day=datetime(2026, 12, 4))]
        self.assertFalse(window.evaluate(
            tomorrow, datetime(2026, 12, 4, 7, 40))["open"])

    def test_no_classes_today_is_open_all_day(self):
        self.assertTrue(self.at("11:00", [])["open"])
        cancelled = [cls("French 3", "08:00", "17:00", "cancelled"),
                     cls("Ag", "09:00", "17:00", "paused")]
        self.assertTrue(self.at("11:00", cancelled)["open"])

    def test_after_the_morning_cutoff_today_counts(self):
        result = window.evaluate(
            [cls("French 3", "08:00", "08:45", day=datetime(2026, 12, 4))],
            datetime(2026, 12, 4, 7, 5))
        self.assertFalse(result["open"])


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.dir = Path(tmp)

    def make(self, name, version=None, legacy=None):
        d = self.dir / name
        d.mkdir()
        if version:
            (d / "manifest.json").write_text(json.dumps(
                {"from": {"version": version}, "complete": True}))
        if legacy:
            (d / "upgrade_report.txt").write_text(
                f"  install (old):  C:\\DLSentinel-Windows   version {legacy}\n")
        (d / "blob").write_bytes(b"x" * 10)
        return d

    def test_the_last_two_versions_are_kept(self):
        self.make("upgrade_20261001_160000", legacy="2.7.0")
        self.make("upgrade_20261101_160000_2.10.0-to-2.11.0", "2.10.0")
        self.make("upgrade_20261102_160000_2.10.0-to-2.11.0", "2.10.0")
        self.make("upgrade_20261201_160000_2.11.0-to-2.12.0", "2.11.0")
        self.make("upgrade_20261203_160000_2.12.0-to-2.13.0", "2.12.0")
        (self.dir / "sentinel_history-2026-12-03.db").write_bytes(b"db")
        (self.dir / "schedule_apply_20261120_100000").mkdir()
        listed = backups.list_backups(self.dir)
        self.assertEqual(listed[-1]["version"], "2.7.0")
        deleted = backups.prune(self.dir, keep_versions=2)
        self.assertEqual(sorted(d["id"] for d in deleted), [
            "upgrade_20261001_160000",
            "upgrade_20261101_160000_2.10.0-to-2.11.0",
            "upgrade_20261102_160000_2.10.0-to-2.11.0"])
        left = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(left, [
            "schedule_apply_20261120_100000",
            "sentinel_history-2026-12-03.db",
            "upgrade_20261201_160000_2.11.0-to-2.12.0",
            "upgrade_20261203_160000_2.12.0-to-2.13.0"])

    def test_protected_backups_survive(self):
        self.make("upgrade_20261101_160000_a", "2.9.0")
        self.make("upgrade_20261201_160000_b", "2.10.0")
        self.make("upgrade_20261202_160000_c", "2.11.0")
        backups.prune(self.dir, 1, protect={"upgrade_20261101_160000_a"})
        self.assertTrue((self.dir / "upgrade_20261101_160000_a").exists())
        self.assertFalse((self.dir / "upgrade_20261201_160000_b").exists())

    def make_incomplete(self, name, manifest=False):
        """A refused or interrupted updater run (#583 A4)."""
        d = self.dir / name
        d.mkdir()
        (d / "journal.json").write_text("{}")
        (d / "updater_log.txt").write_text("log\n")
        if manifest:
            (d / "manifest.json").write_text(json.dumps(
                {"from": {"version": "2.13.0"}, "complete": False}))
            (d / "code").mkdir()
            (d / "code" / "x.py").write_bytes(b"x" * 100)
            (d / "sentinel_history.db").write_bytes(b"d" * 100)
        return d

    def test_incomplete_backups_take_no_slot_and_lose_their_payload(self):
        self.make("upgrade_20261101_160000_a", "2.11.0")
        self.make("upgrade_20261201_160000_b", "2.12.0")
        half = self.make_incomplete("upgrade_20261202_160000_c", manifest=True)
        bare = self.make_incomplete("upgrade_20261202_170000_d")
        self.make("upgrade_20261203_160000_e", "2.13.0")
        listed = {b["id"]: b for b in backups.list_backups(self.dir)}
        self.assertTrue(listed[half.name]["incomplete"])
        self.assertTrue(listed[bare.name]["incomplete"])
        self.assertFalse(listed["upgrade_20261203_160000_e"]["incomplete"])
        kept = backups.keep_set(list(listed.values()), 2)
        self.assertEqual(kept, {"upgrade_20261203_160000_e",
                                "upgrade_20261201_160000_b"})
        deleted = backups.prune(self.dir, 2,
                                protect={"upgrade_20261203_160000_e"})
        self.assertEqual({d["id"]: d["payload_only"] for d in deleted}, {
            "upgrade_20261101_160000_a": False, half.name: True})
        # The journals stay, so the history still reads.
        self.assertEqual(sorted(p.name for p in half.iterdir()),
                         ["journal.json", "updater_log.txt"])
        self.assertTrue(bare.is_dir())
        self.assertTrue((self.dir / "upgrade_20261201_160000_b").is_dir())

    def test_an_incomplete_backup_newer_than_the_current_run_is_left(self):
        self.make("upgrade_20261201_160000_a", "2.12.0")
        newer = self.make_incomplete("upgrade_20261203_160000_b", True)
        backups.prune(self.dir, 2, protect={"upgrade_20261201_160000_a"})
        self.assertTrue((newer / "manifest.json").exists())

    def test_a_by_hand_backup_is_not_incomplete(self):
        self.make("upgrade_20261001_160000", legacy="2.7.0")
        b = backups.list_backups(self.dir)[0]
        self.assertFalse(b["incomplete"])
        self.assertEqual(backups.keep_set([b]), {b["id"]})


class DbLayoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.dir = Path(tmp)

    def db(self, name, *sql):
        path = self.dir / name
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=WAL")
        for statement in sql:
            conn.execute(statement)
        conn.commit()
        conn.close()
        return dblayout.db_layout(path)

    BASE = ("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT NOT NULL, "
            "b integer DEFAULT 0)",
            "CREATE INDEX t_a ON t(a, b)",
            "CREATE VIEW v AS SELECT a FROM t")

    def test_column_order_and_rows_do_not_count(self):
        one = self.db("one.db", *self.BASE, "INSERT INTO t (a) VALUES ('x')")
        # As a migration leaves it: the column appended by ALTER TABLE.
        two = self.db("two.db",
                      "CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT NOT NULL)",
                      "ALTER TABLE t ADD COLUMN b INTEGER DEFAULT 0",
                      *self.BASE[1:])
        self.assertEqual(one, two)
        self.assertEqual(len(one), 64)

    def test_columns_types_defaults_and_indexes_count(self):
        base = self.db("base.db", *self.BASE)
        changes = [
            ("ALTER TABLE t ADD COLUMN c TEXT",),
            ("CREATE TABLE u (x)",),
            ("CREATE INDEX t_b ON t(b)",),
            ("CREATE TRIGGER tr AFTER INSERT ON t BEGIN SELECT 1; END",),
        ]
        for i, extra in enumerate(changes):
            self.assertNotEqual(self.db(f"c{i}.db", *self.BASE, *extra),
                                base, extra)
        swapped = self.db("swap.db", self.BASE[0],
                          "CREATE INDEX t_a ON t(b, a)", self.BASE[2])
        self.assertNotEqual(swapped, base)
        unique = self.db("uniq.db", self.BASE[0],
                         "CREATE UNIQUE INDEX t_a ON t(a, b)", self.BASE[2])
        self.assertNotEqual(unique, base)
        default = self.db("dflt.db", self.BASE[0].replace("DEFAULT 0",
                                                          "DEFAULT 1"),
                          *self.BASE[1:])
        self.assertNotEqual(default, base)

    def test_a_missing_or_broken_file_raises(self):
        with self.assertRaises(OSError):
            dblayout.db_layout(self.dir / "nope.db")
        junk = self.dir / "junk.db"
        junk.write_bytes(b"not a database" * 100)
        with self.assertRaises(sqlite3.Error):
            dblayout.db_layout(junk)

    def test_the_build_fingerprint_covers_every_registered_schema(self):
        self.assertEqual(dblayout.fresh_layout(), dblayout.fresh_layout())
        root = Path(__file__).resolve().parent.parent / "sentinel"
        callers = sorted(
            p.relative_to(root).with_suffix("").as_posix().replace("/", ".")
            for p in root.rglob("*.py")
            if "register_schema(" in p.read_text("utf-8")
            and p.name != "db.py")
        listed = sorted(cls.__module__.replace("sentinel.", "", 1)
                        for cls in dblayout.store_classes())
        self.assertEqual(callers, listed)

    def test_the_advice_compares_the_two_builds(self):
        same = stage.db_layout_advice({"db_layout": "a"}, {"db_layout": "a"})
        self.assertEqual(same, {"running": "a", "package": "a",
                                "changed": False})
        self.assertTrue(stage.db_layout_advice(
            {"db_layout": "a"}, {"db_layout": "b"})["changed"])
        for running, package in ((None, {"db_layout": "a"}),
                                 ({}, {"db_layout": "a"}),
                                 ({"db_layout": "a"}, {})):
            self.assertIsNone(stage.db_layout_advice(running,
                                                     package)["changed"])


if __name__ == "__main__":
    unittest.main()



class WindowsSystemTests(unittest.TestCase):
    """The parts of WindowsSystem that can be checked off Windows."""

    def run_with(self, stdout, returncode=0):
        from unittest import mock

        from sentinel.upgrade import system
        result = mock.Mock(stdout=stdout, stderr="", returncode=returncode)
        return mock.patch.object(system, "_run", return_value=result)

    def test_the_listener_is_found_in_netstat_output(self):
        from sentinel.upgrade.system import WindowsSystem
        out = ("  Proto  Local Address          Foreign Address        State           PID\n"
               "  TCP    0.0.0.0:80             0.0.0.0:0              LISTENING       4\n"
               "  TCP    0.0.0.0:8090           0.0.0.0:0              LISTENING       5124\n"
               "  TCP    10.0.0.5:8090          10.0.0.9:51000         ESTABLISHED     5124\n")
        with self.run_with(out):
            self.assertEqual(WindowsSystem().listener_pid(8090), 5124)
        with self.run_with(out.replace("8090 ", "8091 ")):
            self.assertIsNone(WindowsSystem().listener_pid(8090))

    def test_task_commands_and_their_failures(self):
        from sentinel.upgrade.system import WindowsSystem
        with self.run_with("", 0) as run:
            self.assertTrue(WindowsSystem().task_exists("DL Sentinel"))
            WindowsSystem().kill(42)
        self.assertEqual(run.call_args[0][0], ["taskkill", "/F", "/PID", "42"])
        with self.run_with("ERROR", 1), self.assertRaises(RuntimeError):
            WindowsSystem().run_task("DL Sentinel Updater")

    def test_numeric_task_state_is_fail_closed(self):
        from sentinel.upgrade.system import WindowsSystem
        for raw, code, expected in (("3\n", 0, 3), ("4", 0, 4), ("2", 0, 2),
                                    ("1", 0, 1), ("0", 0, 0), ("", 1, None),
                                    ("3", 1, None), ("Ready", 0, None), ("99", 0, None)):
            with self.subTest(raw=raw, code=code), self.run_with(raw, code) as run:
                self.assertEqual(WindowsSystem().task_state("DL Sentinel Updater"), expected)
            self.assertIn("Schedule.Service", run.call_args[0][0][-1])
            self.assertIn(".State", run.call_args[0][0][-1])

    def test_cmd_files_refuse_characters_cmd_would_expand(self):
        from sentinel.upgrade.system import cmd_quote
        self.assertEqual(cmd_quote(r"C:\DLSentinel-Windows\x.py"),
                         r"C:\DLSentinel-Windows\x.py")
        for bad in ('C:\\a"b', "C:\\%PATH%", "C:\\a&b", "C:\\a|b"):
            with self.assertRaises(ValueError):
                cmd_quote(bad)
