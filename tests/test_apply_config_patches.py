"""tools/apply_config_patches.py: the by-hand upgrade's config-patch step,
the same ops the agent's updater applies, against a throwaway install."""

import contextlib
import functools
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import apply_config_patches as tool  # noqa: E402
BLOCKS = ("http_feedback", "fleet_policy", "connection_types")


class ApplyConfigPatchesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.install = Path(tmp.name) / "DLSentinel-Windows"
        (self.install / "sentinel").mkdir(parents=True)
        (self.install / "dl_sentinel.py").write_text("")
        self.set_version("2.15.0")
        shipped = json.loads((ROOT / "sentinel_config.example.json").read_text("utf-8"))
        self.package = Path(tmp.name) / "package"
        shutil.copytree(ROOT / "config_patches", self.package / "config_patches")
        (self.package / "sentinel_config.json").write_text(json.dumps(shipped), encoding="utf-8")
        self.live = {k: v for k, v in shipped.items() if k not in BLOCKS}
        self.live["devices"] = shipped["devices"][:2]
        self.write_live(self.live)

    def set_version(self, version):
        (self.install / "sentinel" / "__init__.py").write_text(
            f'__version__ = "{version}"\n')

    def write_live(self, config):
        (self.install / "sentinel_config.json").write_text(
            json.dumps(config, indent=2))

    def read_live(self):
        return json.loads(
            (self.install / "sentinel_config.json").read_text("utf-8"))

    def run_tool(self, *args, running=False):
        out = io.StringIO()
        plan = functools.partial(tool.plan, source=self.package)
        with mock.patch.object(tool, "plan", plan), \
                mock.patch.object(tool, "service_is_running",
                                  return_value=running), \
                contextlib.redirect_stdout(out):
            code = tool.main(["--target", str(self.install), *args])
        return code, out.getvalue()

    def test_dry_run_lists_the_2_17_blocks_and_writes_nothing(self):
        code, out = self.run_tool()
        self.assertEqual(code, 0, out)
        for block in BLOCKS:
            self.assertIn(f"add_if_absent {block}", out)
        self.assertIn("Dry run", out)
        self.assertEqual(self.read_live(), self.live)

    def test_apply_adds_the_blocks_from_the_package_config(self):
        code, out = self.run_tool("--apply")
        self.assertEqual(code, 0, out)
        shipped = json.loads((ROOT / "sentinel_config.example.json").read_text("utf-8"))
        live = self.read_live()
        for block in BLOCKS:
            self.assertEqual(live[block], shipped[block])
        self.assertEqual(live["devices"], self.live["devices"])
        backups = list((self.install / "backups").glob(
            "sentinel_config.json.pre_patches_*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text()), self.live)
        # Idempotent: a second run finds nothing to add.
        code, out = self.run_tool("--apply")
        self.assertEqual(code, 0)
        self.assertIn("No changes", out)

    def test_a_block_the_server_already_has_is_kept(self):
        self.live["fleet_policy"] = {"server": "own"}
        self.write_live(self.live)
        self.run_tool("--apply")
        self.assertEqual(self.read_live()["fleet_policy"], {"server": "own"})

    def test_refuses_while_the_service_runs(self):
        code, out = self.run_tool("--apply", running=True)
        self.assertEqual(code, 1)
        self.assertIn("still running", out)
        self.assertEqual(self.read_live(), self.live)

    def test_after_the_code_swap_the_from_version_must_be_given(self):
        self.set_version(tool.read_version(ROOT))
        code, out = self.run_tool()
        self.assertEqual(code, 1)
        self.assertIn("--from-version", out)
        code, out = self.run_tool("--from-version", "2.15.0")
        self.assertEqual(code, 0, out)
        self.assertIn("add_if_absent connection_types", out)

    def test_from_a_version_past_every_patch_there_is_nothing(self):
        code, out = self.run_tool("--from-version", "99.0.0")
        self.assertEqual(code, 0)
        self.assertIn("none", out)

    def test_not_an_install_is_refused(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tool.main(["--target", str(self.install.parent / "nope")])
        self.assertEqual(code, 1)

    def test_secrets_are_masked_in_the_listing(self):
        todo = [{"version": "9.0.0", "description": "x", "ops": [
            {"op": "add_if_absent", "path": "web.api_token",
             "value": "abcdef0123456789"}]}]
        changes = tool.patch_mod.masked_changes(
            tool.patch_mod.apply({}, todo)[1])
        text = tool.render(todo, changes, [], "2.15.0")
        self.assertNotIn("abcdef0123456789", text)
        self.assertIn("****89", text)


if __name__ == "__main__":
    unittest.main()
