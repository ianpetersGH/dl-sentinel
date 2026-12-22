"""Authenticated candidate code never imports into the live web process."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from sentinel.upgrade import launch, stage, validation
from sentinel.upgrade.integrity import tree_hash, verify_release, verify_tree
from upgrade_fixtures import make_install, package_zip


class CandidateValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.install = make_install(self.root / "install", config={
            "web": {"deploy_token": "secret-credential" * 3,
                    "users": [{"username": "teacher", "password_hash": "scrypt:32768:8:1$salt$digest"}]},
            "zoom": {"client_secret": "another-secret"}})

    def stage(self, runner=None, installer=None, **kwargs):
        package = package_zip(**kwargs)
        if installer is not None:
            output = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(output, "w") as dest:
                for info in source.infolist():
                    body = (installer if info.filename.endswith("tools/upgrade_install.py")
                            else source.read(info))
                    dest.writestr(info, body)
            package = output.getvalue()
        return stage.stage(package, {
            "version": "2.13.0", "commit": "bbb2222", "size": len(package),
            "sha256": hashlib.sha256(package).hexdigest()},
            install_dir=self.install, staging_root=self.install / "staging",
            running_build={"version": "2.12.0"}, runner=runner)

    def test_planner_is_installed_and_candidate_process_gets_synthetic_secrets(self):
        def inspect(args, **kwargs):
            text = Path(args[-1]).read_text()
            self.assertNotIn("secret-credential", text)
            self.assertNotIn("another-secret", text)
            self.assertNotIn("$salt$digest", text)
            self.assertIn("teacher", text)
            self.assertEqual(kwargs["cwd"], str(Path(args[-1]).parent))
            self.assertEqual(args[0], sys.executable)
            self.assertNotIn("TEST_SECRET", kwargs["env"])
            return subprocess.CompletedProcess(args, 0, "Effective configuration\n{}", "")

        with mock.patch.dict(os.environ, {"TEST_SECRET": "must-not-leak"}), \
                mock.patch.object(stage, "load_installer", wraps=stage.load_installer) as planner:
            result = self.stage(runner=inspect)
        planner.assert_called_once_with()
        self.assertEqual(result["validation"]["planner"], "installed")
        self.assertFalse(result["validation"]["sandbox"])
        self.assertFalse(list(Path(result["staging_dir"]).glob("*config*.json")))
        self.assertFalse(list(Path(result["staging_dir"]).glob(".validate-*")))

    def test_candidate_installer_is_not_imported(self):
        result = self.stage(installer="raise RuntimeError('candidate installer imported')")
        self.assertTrue(result["check_config"]["ok"])

    def test_validation_failure_removes_all_temporary_config_files(self):
        for fail_on in (1, 2):
            calls = 0

            def fail(args, fail_on=fail_on, **kwargs):
                nonlocal calls
                calls += 1
                if calls == fail_on:
                    raise subprocess.TimeoutExpired(args, 0.01)
                return subprocess.CompletedProcess(args, 0, "", "")

            with self.subTest(fail_on=fail_on), self.assertRaises(stage.StageError):
                self.stage(runner=fail)
            self.assertFalse(list((self.install / "staging").rglob("config*.json")))
            self.assertFalse(list((self.install / "staging").rglob(".validate-*")))

    def test_candidate_cannot_silently_modify_extracted_tree_or_archive(self):
        for target in ("tree", "archive"):
            def modify(args, target=target, **kwargs):
                package = Path(args[8])
                if target == "tree":
                    (package / "added.py").write_text("changed")
                else:
                    (package.parent / "package.zip").write_bytes(b"changed")
                return subprocess.CompletedProcess(args, 0, "", "")

            with self.subTest(target=target), self.assertRaises(stage.StageError):
                self.stage(runner=modify)

    def test_repeated_staging_preserves_prior_candidate(self):
        first, second = self.stage(), self.stage()
        self.assertNotEqual(first["staging_dir"], second["staging_dir"])
        verify_tree(Path(first["staging_dir"]) / "package", first["tree_sha256"])

    def test_bootstrap_runs_verified_candidate_and_scrubs_request(self):
        result = self.stage()
        staged = Path(result["staging_dir"])
        req = {"mode": "upgrade", "staging_dir": str(staged),
               "manifest": json.loads((staged / "manifest.json").read_text()),
               "tree_sha256": result["tree_sha256"],
               "config_values": {"secret": "temporary-secret"}}
        path = self.root / "request.json"
        path.write_text(json.dumps(req))
        python, script = launch.prepare(self.install, "bootstrap-test")
        self.assertTrue(script.is_relative_to(self.install / "updater"))
        completed = subprocess.run([str(python), str(script), "--request", str(path)],
                                   capture_output=True, timeout=15, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("config_values", json.loads(path.read_text()))
        # Changed extracted code is refused by installed bootstrap before
        # the candidate can run, even though the uploaded archive is intact.
        marker = self.root / "must-not-exist"
        (staged / "package" / "tools" / "remote_upgrade.py").write_text(
            f"from pathlib import Path; Path({str(marker)!r}).touch()")
        path.write_text(json.dumps(req))
        completed = subprocess.run([str(python), str(script), "--request", str(path)],
                                   capture_output=True, timeout=15, check=False)
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(marker.exists())
        self.assertNotIn("config_values", json.loads(path.read_text()))

    def test_legacy_archive_inventory_does_not_trust_existing_extracted_tree(self):
        result = self.stage()
        root = Path(result["staging_dir"])
        manifest = json.loads((root / "manifest.json").read_text())
        self.assertEqual(verify_release(root, manifest), result["tree_sha256"])
        (root / "package" / "tools" / "remote_upgrade.py").write_text("changed")
        with self.assertRaisesRegex(ValueError, "tree changed"):
            verify_release(root, manifest)

    def test_legacy_import_cache_is_removed_then_the_full_tree_is_verified(self):
        result = self.stage()
        root = Path(result["staging_dir"])
        manifest = json.loads((root / "manifest.json").read_text())
        installer = root / "package" / "tools" / "upgrade_install.py"
        code = ("import importlib.util; s=importlib.util.spec_from_file_location('old_stage', "
                + repr(str(installer)) + "); m=importlib.util.module_from_spec(s); s.loader.exec_module(m)")
        # A legacy import writes its cache beside the source, whatever the
        # developer's shell says about bytecode.
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
        subprocess.run([sys.executable, "-c", code], check=True, capture_output=True,
                       timeout=10, env=env)
        cache = installer.parent / "__pycache__"
        self.assertTrue(list(cache.glob("*.pyc")))
        with self.assertRaisesRegex(ValueError, "tree changed"):
            verify_release(root, manifest)
        with self.assertRaisesRegex(ValueError, "only for a legacy"):
            verify_release(root, manifest, result["tree_sha256"], discard_legacy_caches=True)
        self.assertEqual(verify_release(root, manifest, discard_legacy_caches=True), result["tree_sha256"])
        self.assertFalse(cache.exists())
        cache.mkdir()
        (cache / "unarchived.cpython-311.pyc").write_bytes(b"never execute this")
        with self.assertRaisesRegex(ValueError, "tree changed"):
            verify_release(root, manifest, discard_legacy_caches=True)
        (cache / "unarchived.cpython-311.pyc").unlink()
        (cache / "upgrade_install.cpython-311.pyc").write_bytes(b"never execute this either")
        installer.write_text("raise RuntimeError('changed source')")
        with self.assertRaisesRegex(ValueError, "tree changed"):
            verify_release(root, manifest, discard_legacy_caches=True)

    def test_legacy_validation_entrypoint_creates_no_import_caches(self):
        source = Path(__file__).resolve().parents[1]
        app = self.root / "sentinel"
        app.mkdir()
        (app / "__init__.py").write_text("")
        (app / "app.py").write_text("def main():\n    return 0\n")
        entry = self.root / "dl_sentinel.py"
        entry.write_text((source / "dl_sentinel.py").read_text())
        subprocess.run([sys.executable, str(entry), "--check-config"],
                       check=True, capture_output=True, timeout=10)
        self.assertFalse(list(self.root.rglob("*.pyc")))

    def test_legacy_cache_cleanup_refuses_a_linked_root_before_deleting(self):
        result = self.stage()
        root = Path(result["staging_dir"])
        manifest = json.loads((root / "manifest.json").read_text())
        outside = self.root / "outside-package"
        (root / "package").rename(outside)
        cache = outside / "tools" / "__pycache__"
        cache.mkdir()
        evidence = cache / "upgrade_install.cpython-311.pyc"
        evidence.write_bytes(b"outside evidence")
        try:
            (root / "package").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlink unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "root.*symlink"):
            verify_release(root, manifest, discard_legacy_caches=True)
        self.assertEqual(evidence.read_bytes(), b"outside evidence")

    def test_candidate_installer_import_failure_scrubs_request_secrets(self):
        from tools import remote_upgrade
        result = self.stage()
        root = Path(result["staging_dir"])
        request = self.root / "request.json"
        request.write_text(json.dumps({"mode": "upgrade", "staging_dir": str(root),
            "manifest": json.loads((root / "manifest.json").read_text()),
            "tree_sha256": result["tree_sha256"], "config_values": {"token": "temporary-secret"}}))
        with mock.patch.object(remote_upgrade, "_installer", side_effect=RuntimeError("import failed")), \
                self.assertRaisesRegex(RuntimeError, "import failed"):
            remote_upgrade.main(["--request", str(request)])
        self.assertNotIn("config_values", json.loads(request.read_text()))

    def test_tree_inventory_detects_added_removed_and_changed_files(self):
        root = self.root / "tree"
        root.mkdir()
        path = root / "data"
        path.write_text("first")
        digest = tree_hash(root)
        path.write_text("other")
        with self.assertRaises(ValueError):
            verify_tree(root, digest)
        path.unlink()
        with self.assertRaises(ValueError):
            verify_tree(root, digest)

    def test_invalid_request_is_removed_instead_of_leaving_secret_bytes(self):
        from tools import remote_upgrade
        request = self.root / "request.json"
        request.write_text('{"config_values": "secret"')
        with self.assertRaises(json.JSONDecodeError):
            remote_upgrade.main(["--request", str(request)])
        self.assertFalse(request.exists())

    def test_real_child_timeout_output_limit_and_utf8(self):
        kwargs = {"cwd": str(self.root), "env": validation.environment(self.root)}
        result = validation.bounded_run([sys.executable, "-X", "utf8", "-c", "print('café')"], **kwargs)
        self.assertEqual(result.stdout.splitlines(), ["café"])
        with self.assertRaises(subprocess.TimeoutExpired):
            validation.bounded_run([sys.executable, "-c", "import time; time.sleep(10)"],
                                   timeout=0.1, **kwargs)
        with self.assertRaises(subprocess.SubprocessError):
            validation.bounded_run([sys.executable, "-c", "print('x' * 200000)"], **kwargs)

    def test_linux_loader_path_is_derived_not_inherited(self):
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(sys, "base_prefix", "/trusted/interpreter"), \
                mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": "/untrusted", "API_TOKEN": "secret"}):
            env = validation.environment(self.root)
        self.assertEqual(Path(env["LD_LIBRARY_PATH"]), Path("/trusted/interpreter/lib"))
        self.assertNotIn("API_TOKEN", env)

    def test_connection_type_keys_are_identifiers_not_secrets(self):
        from sentinel.config import load_config
        original = {"devices": [{"name": "synthetic", "school": "test", "ip": "192.0.2.10",
                                 "type": "codec", "monitor": False}],
                    "web": {"secret_key": "s" * 64},
                    "connection_types": [
                        {"key": "lark", "label": "Lark", "domains": ["vc.lark.example"]},
                        {"key": "wren", "label": "Wren", "domains": ["vc.wren.example"]}]}
        synthetic = validation.validation_config(original)
        self.assertEqual([t["key"] for t in synthetic["connection_types"]], ["lark", "wren"])
        self.assertNotIn("s" * 64, json.dumps(synthetic))
        path = self.root / "validation.json"
        path.write_text(json.dumps(synthetic), "utf-8")
        config = load_config(path)
        self.assertEqual([t.key for t in config.connection_types], ["lark", "wren"])
        self.assertEqual([w for w in config.warnings if "connection_types" in w], [])

    def test_equal_length_named_credentials_validate_without_disclosing_them(self):
        from sentinel.config import ConfigError, require_web_config, load_config
        original = {"devices": [{"name": "synthetic", "school": "test", "ip": "192.0.2.10",
                                 "type": "codec", "monitor": False}],
            "web": {"secret_key": "s" * 64, "api_token": "A" * 64,
            "deploy_token": "d" * 64, "users": [{"username": "admin",
            "password_hash": "pbkdf2:sha256:600000$salt$" + "f" * 64, "role": "admin"}],
            "api_tokens": [{"name": "one", "token": "1" * 64, "scopes": ["fleet.read"]},
                           {"name": "two", "token": "  " + "2" * 64 + " ", "scopes": ["fleet.read"]}]}}
        path = self.root / "validation.json"
        def validate(raw):
            path.write_text(json.dumps(raw), "utf-8")
            config = load_config(path)
            require_web_config(config.web)
        validate(original)
        synthetic = validation.validation_config(original)
        validate(synthetic)
        for secret in ("s" * 64, "A" * 64, "d" * 64, "1" * 64, "2" * 64):
            self.assertNotIn(secret, json.dumps(synthetic))
        self.assertEqual(len(synthetic["web"]["api_tokens"][1]["token"]), 67)
        self.assertTrue(synthetic["web"]["api_tokens"][1]["token"].startswith("  "))
        original["web"]["api_tokens"][1]["token"] = " " + "1" * 64 + " "
        with self.assertRaises(ConfigError):
            validate(validation.validation_config(original))
        original["web"]["api_tokens"] = []
        original["web"]["deploy_token"] = original["web"]["api_token"]
        with self.assertRaises(ConfigError):
            validate(validation.validation_config(original))
        self.assertEqual(validation.validation_config({"api_token": " \t "})["api_token"], " \t ")
