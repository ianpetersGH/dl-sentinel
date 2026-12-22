"""Tests for the build identity shown on the dashboard (sentinel/build.py).

The chip exists to answer one operational question — "did the upgrade take?"
— so what these guard is that a packaged build and a source checkout can
never be read for one another, and that the value which actually changes
between two packages of the same version is the one on screen.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sentinel import build as build_module
from sentinel import __version__


class BuildInfoTests(unittest.TestCase):
    def setUp(self):
        build_module._cache = None

    def tearDown(self):
        build_module._cache = None

    def _with_stamp(self, stamp):
        """Point the module at a temporary stamp file holding `stamp`."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "build_info.json"
        if stamp is not None:
            path.write_text(stamp if isinstance(stamp, str)
                            else json.dumps(stamp), encoding="utf-8")
        return patch.object(build_module, "STAMP_PATH", path)

    def test_a_stamped_package_reports_its_commit_and_build_instant(self):
        with self._with_stamp({"version": "2.3.0", "commit": "abc1234",
                               "dirty": False,
                               "built_at": "2026-08-24T10:46:19Z"}):
            info = build_module.build_info(refresh=True)
        self.assertEqual(info["source"], build_module.SOURCE_PACKAGE)
        self.assertEqual(info["version"], "2.3.0")
        self.assertEqual(info["commit"], "abc1234")
        self.assertEqual(info["label"], "v2.3.0 · abc1234 · built 2026-08-24 10:46")

    def test_the_build_instant_survives_when_the_version_does_not_change(self):
        """The whole point: two packages of one version must not look alike."""
        labels = []
        for built_at in ("2026-08-20T10:52:40Z", "2026-08-24T10:46:19Z"):
            with self._with_stamp({"version": __version__, "commit": "abc1234",
                                   "dirty": False, "built_at": built_at}):
                labels.append(build_module.build_info(refresh=True)["label"])
        self.assertNotEqual(labels[0], labels[1])

    def test_a_package_built_from_a_dirty_tree_says_so(self):
        with self._with_stamp({"version": "2.3.0", "commit": "abc1234",
                               "dirty": True,
                               "built_at": "2026-08-24T10:46:19Z"}):
            info = build_module.build_info(refresh=True)
        self.assertTrue(info["dirty"])
        self.assertIn("abc1234+", info["label"])

    def test_a_checkout_is_labelled_as_one_rather_than_as_a_build(self):
        with self._with_stamp(None), \
             patch.object(build_module, "_git_head",
                          return_value=("f961895", False)):
            info = build_module.build_info(refresh=True)
        self.assertEqual(info["source"], build_module.SOURCE_CHECKOUT)
        self.assertIsNone(info["built_at"])
        self.assertEqual(info["label"], f"v{__version__} · f961895 · source checkout")

    def test_no_stamp_and_no_git_is_reported_rather_than_guessed(self):
        with self._with_stamp(None), \
             patch.object(build_module, "_git_head", return_value=(None, False)):
            info = build_module.build_info(refresh=True)
        self.assertEqual(info["source"], build_module.SOURCE_UNKNOWN)
        self.assertIn("unstamped", info["label"])

    def test_a_corrupt_stamp_falls_back_instead_of_raising(self):
        # A half-written stamp must not take the dashboard down with it.
        for bad in ("{not json", json.dumps(["not", "a", "dict"])):
            with self.subTest(bad=bad):
                with self._with_stamp(bad), \
                     patch.object(build_module, "_git_head",
                                  return_value=("f961895", False)):
                    info = build_module.build_info(refresh=True)
                self.assertEqual(info["source"], build_module.SOURCE_CHECKOUT)

    def test_the_result_is_cached_because_it_cannot_change_while_running(self):
        with self._with_stamp({"version": "2.3.0", "commit": "abc1234",
                               "dirty": False, "built_at": "2026-08-24T10:46:19Z"}):
            first = build_module.build_info(refresh=True)
        # Stamp is gone now; the cached answer must still stand.
        with patch.object(build_module, "STAMP_PATH", Path("/nonexistent")):
            self.assertIs(build_module.build_info(), first)

    def test_git_head_never_raises_when_git_is_missing(self):
        with patch.object(build_module.subprocess, "run",
                          side_effect=OSError("no git here")):
            self.assertEqual(build_module._git_head(), (None, False))

    def test_the_running_checkout_reports_a_real_commit(self):
        # Not mocked: proves the fallback works in the environment the
        # developer actually runs in.
        build_module._cache = None
        info = build_module.build_info(refresh=True)
        self.assertEqual(info["version"], __version__)
        if (Path(__file__).resolve().parents[1] / ".git").exists():
            self.assertEqual(info["source"], build_module.SOURCE_CHECKOUT)
        else:
            self.assertIn(info["source"], (build_module.SOURCE_UNKNOWN, build_module.SOURCE_PACKAGE))
        self.assertTrue(info["label"])


class BuildStampWriterTests(unittest.TestCase):
    """tools/package_windows.py must produce what sentinel/build.py reads."""

    def test_the_writer_and_the_reader_agree(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import package_windows

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            (target / "sentinel").mkdir()
            package_windows.write_build_stamp(target)
            stamp_path = target / "sentinel" / "build_info.json"
            self.assertTrue(stamp_path.is_file())

            stamp = json.loads(stamp_path.read_text())
            self.assertEqual(stamp["version"], __version__)
            self.assertTrue(stamp["built_at"].endswith("Z"))
            # The layout of a fresh database from this code (#583).
            from sentinel.upgrade.dblayout import fresh_layout
            self.assertEqual(stamp["db_layout"], fresh_layout())

            build_module._cache = None
            try:
                with patch.object(build_module, "STAMP_PATH", stamp_path):
                    info = build_module.build_info(refresh=True)
            finally:
                build_module._cache = None
            self.assertEqual(info["source"], build_module.SOURCE_PACKAGE)
            self.assertEqual(info["version"], __version__)
            self.assertIn("built ", info["label"])


if __name__ == "__main__":
    unittest.main()
