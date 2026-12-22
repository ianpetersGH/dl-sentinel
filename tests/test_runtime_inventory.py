"""The built runtime is an exact locked artifact set, not a cache snapshot."""

import json
import py_compile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools import package_windows as packager
from tools import runtime_inventory as inventory


class RuntimeInventoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.package = self.root / "package"
        self.embed = self.package / "python_embed"
        self.embed.mkdir(parents=True)
        (self.embed / "python.exe").write_bytes(b"synthetic interpreter")
        self.wheel = self.root / "demo-1.0-py3-none-any.whl"
        with zipfile.ZipFile(self.wheel, "w") as wheel:
            wheel.writestr("demo/__init__.py", "VALUE = 1\n")
            wheel.writestr("demo-1.0.dist-info/METADATA", "Name: demo\nVersion: 1.0\n")
        self.lock = self.root / "requirements.lock"
        self.lock.write_text("demo==1.0 \\\n    --hash=sha256:" + inventory.digest(self.wheel) + "\n", encoding="utf-8")

    def download(self, cmd, **kwargs):
        import shutil
        shutil.copy2(self.wheel, Path(cmd[cmd.index("--dest") + 1]))
        return packager.subprocess.CompletedProcess(cmd, 0)

    def build(self):
        with patch.object(packager, "ROOT_DIR", self.root), \
                patch.object(packager.subprocess, "run", side_effect=self.download):
            wheels = packager.install_wheels_to_embedded_python(self.embed)
        (self.package / "requirements.lock").write_bytes(self.lock.read_bytes())
        return packager.write_runtime_inventory(self.package, wheels)

    def test_complete_inventory_verifies_and_records_archive_and_wheels(self):
        built = self.build()
        self.assertEqual(inventory.verify(self.package), built)
        self.assertEqual(built["python_archive"]["sha256"], packager.PYTHON_ZIP_SHA256)
        self.assertEqual(built["wheels"][0]["sha256"], inventory.digest(self.wheel))
        self.assertIn("site-packages/demo/__init__.py", built["files"])

    def test_runtime_tamper_and_extra_distribution_are_refused(self):
        self.build()
        (self.embed / "python.exe").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "runtime changed"):
            inventory.verify(self.package)
        (self.embed / "python.exe").write_bytes(b"synthetic interpreter")
        extra = self.embed / "site-packages" / "other-1.0.dist-info"
        extra.mkdir()
        (extra / "METADATA").write_text("Name: other\nVersion: 1.0\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "runtime changed"):
            inventory.verify(self.package)

    def test_hash_mismatch_refuses_before_extracting(self):
        self.lock.write_text("demo==1.0 \\\n    --hash=sha256:" + "0" * 64 + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "reviewed lock"):
            self.build()
        self.assertEqual(list((self.embed / "site-packages").iterdir()), [])

    def test_sourceless_bytecode_is_not_an_ignored_cache(self):
        self.build()
        source = self.root / "injected.py"
        source.write_text("VALUE = 'unexpected executable'\n", encoding="utf-8")
        target = self.embed / "site-packages" / "injected.pyc"
        py_compile.compile(str(source), cfile=str(target), doraise=True)
        with self.assertRaisesRegex(ValueError, "injected.pyc"):
            inventory.verify(self.package)

    def test_only_recognized_caches_with_present_source_are_exempt(self):
        self.build()
        source = self.embed / "site-packages" / "demo" / "__init__.py"
        cache = Path(py_compile.compile(str(source), doraise=True))
        inventory.verify(self.package)
        unexpected = cache.parent / "injected.py"
        unexpected.write_text("VALUE = 1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "injected.py"):
            inventory.verify(self.package)
        unexpected.unlink()
        source.unlink()
        with self.assertRaisesRegex(ValueError, "__pycache__"):
            inventory.verify(self.package)

    def test_incomplete_resolution_refuses(self):
        self.lock.write_text(self.lock.read_text() + "missing==1.0 \\\n    --hash=sha256:" + "0" * 64 + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "wheel set differs"):
            self.build()

    def test_inventory_cannot_silently_change_locked_versions(self):
        built = self.build()
        built["wheels"][0]["version"] = "2.0"
        (self.package / "runtime_inventory.json").write_text(json.dumps(built), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unlocked wheel"):
            inventory.verify(self.package)

    def test_lock_rejects_unhashed_floating_or_duplicate_entries(self):
        for bad in ("demo>=1.0\n", "demo==1.0\n", "demo==1.0\ndemo==1.0\n"):
            self.lock.write_text(bad, encoding="utf-8")
            with self.subTest(lock=bad), self.assertRaises(ValueError):
                inventory.locked_requirements(self.lock)
