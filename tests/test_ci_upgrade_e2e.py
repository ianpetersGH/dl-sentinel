"""tools/ci_upgrade_e2e.py (#583 C3): the parts that keep the CI upgrade
test away from anything real, and its reading of the shipped installers
and the journal. The run itself only happens on a Windows runner."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import ci_upgrade_e2e as e2e                           # noqa: E402

from sentinel.config import load_config                # noqa: E402
from sentinel.upgrade.updater import UPGRADE_STEPS     # noqa: E402

TOKEN = "d" * 64


class GuardTests(unittest.TestCase):
    def test_only_a_github_hosted_windows_runner(self):
        ci = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}
        e2e.refuse_unless_ci(ci, os_name="nt")
        for env, os_name in ((ci, "posix"), ({}, "nt"),
                             ({**ci, "RUNNER_ENVIRONMENT": "self-hosted"},
                              "nt")):
            with self.assertRaises(e2e.E2EFailure):
                e2e.refuse_unless_ci(env, os_name=os_name)


class SandboxConfigTests(unittest.TestCase):
    def test_the_sandbox_config_loads_clean_and_passes(self):
        cfg = e2e.sandbox_config(TOKEN)
        e2e.assert_sandbox(cfg)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sentinel_config.json"
            path.write_text(json.dumps(cfg))
            loaded = load_config(path)
        self.assertEqual(loaded.warnings, [])
        self.assertFalse(loaded.scheduling_enabled)
        self.assertIsNone(loaded.pexip)
        self.assertEqual(loaded.web.deploy_token, TOKEN)
        self.assertEqual(loaded.web.deploy_from, ["127.0.0.1"])
        credentials = [loaded.web.api_token, loaded.web.deploy_token,
                       loaded.web.api_tokens[0].token]
        self.assertEqual([len(value) for value in credentials], [64, 64, 64])
        self.assertEqual(len(set(credentials)), 3)

    def test_each_secret_is_new(self):
        a, b = e2e.sandbox_config(TOKEN), e2e.sandbox_config(TOKEN)
        self.assertNotEqual(a["web"]["api_token"], b["web"]["api_token"])
        self.assertNotEqual(a["web"]["secret_key"], b["web"]["secret_key"])

    def test_the_fleet_config_is_refused(self):
        fleet = ROOT / "sentinel_config.json"
        for path in (fleet, ROOT / "sentinel_config.example.json"):
            if not path.exists():
                continue
            with self.subTest(path.name), self.assertRaises(e2e.E2EFailure):
                e2e.assert_sandbox(json.loads(path.read_text("utf-8")))

    def test_each_way_out_is_refused(self):
        changes = {
            "pexip": lambda c: c.update(pexip={"address": "https://x"}),
            "zoom": lambda c: c["zoom"].update(client_id="real"),
            "tutoring": lambda c: c.update(tutoring={"enabled": True}),
            "far_end": lambda c: c.pop("far_end"),
            "closings": lambda c: c.update(closings={"mode": "shadow"}),
            "device": lambda c: c["devices"][0].update(ip="198.51.100.103"),
            "bad ip": lambda c: c["devices"][0].update(ip="codec.local"),
            "no devices": lambda c: c.update(devices=[]),
            "prod node": lambda c: c["web"].update(
                deploy_from=["198.51.100.243"]),
        }
        markers = (*e2e.PROD_MARKERS, "198.51.100.243")
        for name, change in changes.items():
            cfg = e2e.sandbox_config(TOKEN)
            change(cfg)
            with self.subTest(name), self.assertRaises(e2e.E2EFailure):
                e2e.assert_sandbox(cfg, markers)

    def test_laptop_config_adds_the_blocks_patches_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed = Path(tmp) / "installed.json"
            installed.write_text(json.dumps(e2e.sandbox_config(TOKEN)))
            laptop = json.loads(e2e.laptop_config(installed, tmp).read_text())
        for key, value in e2e.LAPTOP_ONLY_BLOCKS.items():
            self.assertNotIn(key, e2e.sandbox_config(TOKEN))
            self.assertEqual(laptop[key], value)
        # Every ${laptop:...} path the shipped patches use resolves from it.
        from sentinel.upgrade import patches
        needed = patches.laptop_paths(patches.load(ROOT / "config_patches"))
        for path in needed:
            node = laptop
            for part in path.split("."):
                self.assertIn(part, node, path)
                node = node[part]

    def test_fleet_markers_come_from_the_fleet_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fleet.json"
            path.write_text(json.dumps({
                "pexip": {"address": "https://Mgmt.Coop.Example"},
                "devices": [{"ip": "198.51.100.7", "sip_uri": "101@coop.example"},
                            {"ip": "", "sip_uri": "102@example.org"}],
                "web": {"deploy_from": ["198.51.100.243"]}}))
            self.assertEqual(e2e.fleet_markers(path),
                             {"mgmt.coop.example", "198.51.100.7", "coop.example",
                              "198.51.100.243"})
            self.assertEqual(e2e.fleet_markers(Path(tmp) / "missing.json"), set())
            cfg = e2e.sandbox_config(TOKEN)
            cfg["web"]["deploy_from"] = ["198.51.100.243"]
            with self.assertRaises(e2e.E2EFailure) as caught:
                e2e.assert_sandbox(cfg, e2e.fleet_markers(path))
            self.assertNotIn("198.51.100.243", str(caught.exception))


class InstallerTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / "tools" / name).read_text("utf-8")

    def test_the_boot_installer_is_pointed_and_stops_before_the_reboot(self):
        ps = e2e.installer_powershell(self.read("INSTALL_BOOT_TASK.bat"),
                                      "boot", r"C:\DLS-ci\DLSentinel-Windows",
                                      51234)
        self.assertTrue(ps.startswith("#PSSTART"))
        self.assertIn(r"$Install   = 'C:\DLS-ci\DLSentinel-Windows'", ps)
        self.assertIn("--port 51234", ps)
        self.assertNotIn("8090", ps)
        self.assertLess(ps.index("exit 0   # CI"), ps.index("Restart-Computer"))
        self.assertLess(ps.index("Register-ScheduledTask"),
                        ps.index("exit 0   # CI"))

    def test_the_updater_installer_is_pointed(self):
        ps = e2e.installer_powershell(self.read("INSTALL_UPDATER_TASK.bat"),
                                      "updater", r"C:\DLS-ci\x", 51234)
        self.assertIn(r"$Install   = 'C:\DLS-ci\x'", ps)
        self.assertNotIn("C:\\DLSentinel-Windows'", ps)

    def test_crlf_as_packaged(self):
        bat = self.read("INSTALL_BOOT_TASK.bat").replace("\n", "\r\n")
        ps = e2e.installer_powershell(bat, "boot", r"C:\x", 1)
        self.assertIn("--port 1", ps)

    def test_a_changed_installer_fails_loudly(self):
        bat = self.read("INSTALL_BOOT_TASK.bat").replace("$Port      = 8090",
                                                         "$Port = 8090")
        with self.assertRaises(e2e.E2EFailure) as ctx:
            e2e.installer_powershell(bat, "boot", r"C:\x", 1)
        self.assertIn("update tools/ci_upgrade_e2e.py", str(ctx.exception))


class VersionTests(unittest.TestCase):
    def test_bump(self):
        text = '"""doc"""\n\n__version__ = "2.14.0"\n'
        self.assertEqual(e2e.bump_version(text, 2),
                         ('"""doc"""\n\n__version__ = "2.14.2"\n', "2.14.2"))
        with self.assertRaises(e2e.E2EFailure):
            e2e.bump_version("nothing", 1)

    def test_unpinned_legacy_package_is_refused_before_reading_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "not-the-release.zip"
            path.write_bytes(b"not a release")
            with self.assertRaisesRegex(e2e.E2EFailure, "pinned v2.15.0"):
                e2e.baseline_package(path)

    def test_pause_is_only_added_to_disposable_candidate_after_swap(self):
        import ast
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sentinel" / "upgrade").mkdir(parents=True)
            (root / "config_patches").mkdir()
            (root / "sentinel" / "__init__.py").write_text('__version__ = "2.15.3"')
            original = (ROOT / "sentinel" / "upgrade" / "updater.py").read_text("utf-8")
            target = root / "sentinel" / "upgrade" / "updater.py"
            target.write_text(original, "utf-8")
            e2e.instrument_interruption(root)
            changed = target.read_text("utf-8")
            ast.parse(changed)
            self.assertLess(changed.index("self.installer.perform_upgrade"),
                            changed.index('"ci_after_swap.json"'))
            self.assertNotIn("ci_after_swap.json", original)
            patch = json.loads((root / "config_patches" / "2.15.3.json").read_text())
            self.assertEqual(patch["ops"][0]["value"], "${laptop:web.secret_key}")


class TemporarySecretTests(unittest.TestCase):
    def test_request_and_validation_copy_must_be_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            staging.mkdir()
            request = staging / "current_request.json"
            request.write_text('{"mode":"upgrade"}')
            e2e.check_temporary_secrets(root, "synthetic-canary")
            request.write_text('{"config_values":{"key":"synthetic-canary"}}')
            with self.assertRaises(e2e.E2EFailure):
                e2e.check_temporary_secrets(root, "synthetic-canary")
            request.write_text('{"mode":"upgrade"}')
            candidate = staging / "candidate"
            candidate.mkdir()
            (candidate / "config_preview.json").write_text("{}")
            with self.assertRaises(e2e.E2EFailure):
                e2e.check_temporary_secrets(root, "synthetic-canary")


def _journal(state, steps):
    return {"state": state, "reason": None, "backup_id": "upgrade_x",
            "steps": [{"name": n, "status": s, "detail": d}
                      for n, s, d in steps]}


class JournalCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.install = Path(tmp.name)
        bdir = self.install / "backups" / "upgrade_x"
        bdir.mkdir(parents=True)
        self.manifest = {"complete": True, "hot": True, "db": {"bytes": 1},
                         "seconds": {"code_copy": 0.1, "db_copy": 0.0,
                                     "integrity": 0.0, "hash": 0.0,
                                     "config_copy": 0.0}}
        (bdir / "manifest.json").write_text(json.dumps(self.manifest))

    def good(self):
        return _journal("succeeded", [
            (n, "done", "stopped (pid 9)" if n == "stop" else None)
            for n in UPGRADE_STEPS])

    def test_a_good_upgrade(self):
        self.assertEqual(e2e.check_upgrade(self.good(), self.install), [])

    def test_a_stop_that_saw_nothing_fails(self):
        journal = self.good()
        journal["steps"][2]["detail"] = "was not running"
        problems = e2e.check_upgrade(journal, self.install)
        self.assertTrue(any("#581" in p for p in problems), problems)

    def test_missing_timings_and_wrong_order_fail(self):
        journal = self.good()
        journal["steps"].reverse()
        del self.manifest["seconds"]["integrity"]
        (self.install / "backups" / "upgrade_x" / "manifest.json").write_text(
            json.dumps(self.manifest))
        problems = e2e.check_upgrade(journal, self.install)
        self.assertTrue(any(p.startswith("steps [") for p in problems))
        self.assertTrue(any("integrity" in p for p in problems))

    def test_the_drill(self):
        steps = [("preflight", "done", None), ("backup", "done", None),
                 ("stop", "done", "stopped (pid 9)"),
                 ("backup config", "done", None), ("swap", "done", None),
                 ("config", "done", None), ("start", "done", None),
                 ("health", "failed", "simulated health failure (drill)"),
                 ("prune", "skipped", None),
                 ("restore", "done",
                  "restored upgrade_x; database kept: layout unchanged"),
                 ("start (restored)", "done", None),
                 ("health (restored)", "done", None)]
        self.assertEqual(e2e.check_drill(_journal("rolled_back", steps)), [])
        steps[9] = ("restore", "done", "restored upgrade_x")
        problems = e2e.check_drill(_journal("rolled_back", steps))
        self.assertEqual(len(problems), 1)
        self.assertIn("database kept", problems[0])
        self.assertTrue(e2e.check_drill(_journal("succeeded", [])))


class ArtifactTests(unittest.TestCase):
    def test_logs_and_journals_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            install, dest = Path(tmp) / "i", Path(tmp) / "out"
            bdir = install / "backups" / "upgrade_x"
            (bdir / "code").mkdir(parents=True)
            for name in ("journal.json", "updater_log.txt", "manifest.json",
                         "sentinel_history.db", "sentinel_config.json"):
                (bdir / name).write_text("x")
            (install / "sentinel_config.json").write_text("{}")
            (install / "sentinel_log.txt").write_text("log")
            self.assertEqual(e2e.collect_artifacts(install, dest), 4)
            self.assertFalse((dest / "sentinel_config.json").exists())
            self.assertFalse(
                (dest / "backups" / "upgrade_x" / "sentinel_history.db")
                .exists())


if __name__ == "__main__":
    unittest.main()
