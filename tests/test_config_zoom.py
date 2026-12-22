"""The top-level `zoom` block: Zoom S2S credentials, and the old
`tutoring.zoom` location still read with a deprecation warning."""

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from sentinel.config import ConfigError, ZoomConfig, load_config
from sentinel.db import DB
from sentinel.service import SentinelService
from helpers import make_test_web_config

DEVICES = [{"name": "Room A", "school": "Brookside", "ip": "10.0.0.1"}]
CREDS = {"account_id": " acct ", "client_id": "cid", "client_secret": "sec"}


class ZoomBlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sentinel_config.json"

    def load(self, **top):
        self.path.write_text(json.dumps({"devices": DEVICES, **top}),
                             encoding="utf-8")
        return load_config(self.path)

    def test_absent_is_no_credentials_and_no_warning(self):
        cfg = self.load()
        self.assertEqual(cfg.zoom, ZoomConfig())
        self.assertFalse(cfg.zoom.configured())
        self.assertEqual(cfg.warnings, [])

    def test_the_block_is_read_and_trimmed(self):
        cfg = self.load(zoom=CREDS)
        self.assertEqual(cfg.zoom, ZoomConfig("acct", "cid", "sec"))
        self.assertTrue(cfg.zoom.configured())
        self.assertEqual(cfg.warnings, [])

    def test_empty_credentials_are_not_configured_and_do_not_warn(self):
        cfg = self.load(zoom={"account_id": "", "client_id": "",
                              "client_secret": ""})
        self.assertFalse(cfg.zoom.configured())
        self.assertEqual(cfg.warnings, [])

    def test_half_a_credential_set_warns(self):
        cfg = self.load(zoom={"account_id": "acct", "client_id": "cid"})
        self.assertFalse(cfg.zoom.configured())
        self.assertTrue(any("zoom is incomplete" in w and "client_secret" in w
                            for w in cfg.warnings))

    def test_bad_values_are_fatal_and_name_the_location(self):
        for top, needle in (
                ({"zoom": "creds"}, "zoom must be an object"),
                ({"zoom": {"client_id": 7}}, "zoom.client_id"),
                ({"tutoring": {"zoom": "creds"}},
                 "tutoring.zoom must be an object"),
                ({"tutoring": {"zoom": {"client_id": 7}}},
                 "tutoring.zoom.client_id")):
            with self.subTest(top=top):
                with self.assertRaises(ConfigError) as ctx:
                    self.load(**top)
                self.assertIn(needle, str(ctx.exception))

    def test_unknown_keys_warn(self):
        cfg = self.load(zoom={"secret": "x"})
        self.assertTrue(any("zoom block: secret" in w for w in cfg.warnings))

    def test_zoom_is_a_known_top_level_key(self):
        cfg = self.load(zoom={})
        self.assertFalse(any("Unrecognised top-level" in w
                             for w in cfg.warnings))

    def test_the_old_tutoring_location_still_loads_with_a_warning(self):
        cfg = self.load(tutoring={"zoom": CREDS})
        self.assertEqual(cfg.zoom, ZoomConfig("acct", "cid", "sec"))
        self.assertTrue(any("tutoring.zoom is deprecated" in w
                            for w in cfg.warnings))
        self.assertFalse(any("Unrecognised key(s) in tutoring block" in w
                             for w in cfg.warnings))

    def test_the_top_level_block_wins_over_the_old_location(self):
        cfg = self.load(zoom=CREDS, tutoring={"zoom": {
            "account_id": "old", "client_id": "old", "client_secret": "old"}})
        self.assertEqual(cfg.zoom, ZoomConfig("acct", "cid", "sec"))
        self.assertTrue(any("tutoring.zoom is ignored" in w
                            for w in cfg.warnings))

    def test_the_secret_is_redacted_in_the_effective_config(self):
        cfg = self.load(zoom={"account_id": "acct", "client_id": "cid",
                              "client_secret": "sec-ret"})
        shown = cfg.effective_dict()
        self.assertEqual(shown["zoom"], {"account_id": "acct",
                                         "client_id": "cid",
                                         "client_secret": "***"})
        self.assertNotIn("zoom", shown["tutoring"])
        self.assertNotIn("sec-ret", cfg.format_effective())
        self.assertEqual(
            self.load().effective_dict()["zoom"]["client_secret"], "")


class ZoomReloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sentinel_config.json"
        self.write()
        self.service = SentinelService(config=load_config(self.path),
                                       db=DB(Path(":memory:")))

    def tearDown(self):
        self.service.tutoring_monitor.stop()
        self.service.db.close()
        self.tmp.cleanup()

    def write(self, **top):
        self.path.write_text(json.dumps({"devices": DEVICES,
                                         "web": asdict(make_test_web_config()),
                                         **top}),
                             encoding="utf-8")

    def test_new_credentials_reach_the_monitor_without_a_restart(self):
        self.assertFalse(self.service.tutoring_monitor.zoom_configured())
        self.write(zoom={"account_id": "a", "client_id": "b",
                         "client_secret": "c"})
        summary = self.service.reload_config()
        self.assertIn("zoom", summary["settings_changed"])
        self.assertNotIn("tutoring", summary["settings_changed"])
        self.assertTrue(self.service.tutoring_monitor.zoom_configured())
        self.assertNotIn("\"c\"", json.dumps(summary))

    def test_an_unchanged_block_is_not_reported(self):
        self.write(zoom={"account_id": "a", "client_id": "b",
                         "client_secret": "c"})
        self.service.reload_config()
        summary = self.service.reload_config()
        self.assertNotIn("zoom", summary["settings_changed"])


if __name__ == "__main__":
    unittest.main()
