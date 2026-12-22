"""The `tutoring` config block (#375): defaults, validation, redaction, and
what a live reload does with it. Its Zoom credentials are the top-level
`zoom` block now: tests/test_config_zoom.py."""

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from sentinel.config import (KNOWN_TUTORING_KEYS, ConfigError, TutoringConfig,
                             load_config)
from sentinel.db import DB
from sentinel.service import SentinelService
from helpers import make_test_web_config

DEVICES = [{"name": "Room A", "school": "Brookside", "ip": "10.0.0.1"}]


class TutoringConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sentinel_config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, tutoring=None, **top):
        raw = {"devices": DEVICES, **top}
        if tutoring is not None:
            raw["tutoring"] = tutoring
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        return load_config(self.path)

    def test_absent_block_is_the_defaults_with_no_credentials(self):
        cfg = self.load()
        self.assertEqual(cfg.tutoring, TutoringConfig())
        self.assertTrue(cfg.tutoring.enabled)
        self.assertEqual(cfg.tutoring.lead_minutes, 10)
        self.assertEqual(cfg.tutoring.poll_interval_sec, 90)
        self.assertEqual(cfg.tutoring.late_start_grace_min, 5)
        self.assertEqual(cfg.tutoring.report_delay_min, 15)
        self.assertEqual(cfg.tutoring.report_retry_min, 10)
        self.assertEqual(cfg.tutoring.report_cutoff_min, 180)
        self.assertEqual(cfg.tutoring.early_end_grace_min, 5)
        self.assertEqual(cfg.tutoring.min_together_pct, 75)
        self.assertFalse(cfg.zoom.configured())
        self.assertEqual(cfg.warnings, [])

    def test_null_block_is_the_defaults(self):
        self.assertEqual(self.load(tutoring=None).tutoring, TutoringConfig())
        raw = {"devices": DEVICES, "tutoring": None}
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(load_config(self.path).tutoring, TutoringConfig())

    def test_a_full_block_is_read(self):
        cfg = self.load({
            "enabled": False, "lead_minutes": 5, "poll_interval_sec": 120,
            "late_start_grace_min": 3, "report_delay_min": 30,
            "report_retry_min": 15, "report_cutoff_min": 240,
            "early_end_grace_min": 2, "min_together_pct": 60})
        t = cfg.tutoring
        self.assertEqual((t.enabled, t.lead_minutes, t.poll_interval_sec,
                          t.late_start_grace_min, t.report_delay_min,
                          t.report_retry_min, t.report_cutoff_min,
                          t.early_end_grace_min, t.min_together_pct),
                         (False, 5, 120, 3, 30, 15, 240, 2, 60))
        self.assertEqual(cfg.warnings, [])

    def test_bad_values_are_fatal_at_load(self):
        for block, needle in (
                ([], "must be an object"),
                ({"poll_interval_sec": 10}, "poll_interval_sec must be >= 30"),
                ({"poll_interval_sec": "90"}, "whole number"),
                ({"lead_minutes": True}, "whole number"),
                ({"lead_minutes": -1}, "lead_minutes must be >= 0"),
                ({"report_retry_min": 0}, "report_retry_min must be >= 1"),
                ({"report_cutoff_min": 10, "report_delay_min": 15},
                 "report_cutoff_min must be later"),
                ({"early_end_grace_min": -1}, "early_end_grace_min must be >= 0"),
                ({"early_end_grace_min": 2.5}, "whole number"),
                ({"min_together_pct": -1}, "min_together_pct must be >= 0"),
                ({"min_together_pct": 101}, "min_together_pct must be <= 100"),
                ({"min_together_pct": "75"}, "whole number"),
                ({"enabled": "yes"}, "tutoring.enabled")):
            with self.subTest(block=block):
                with self.assertRaises(ConfigError) as ctx:
                    self.load(block)
                self.assertIn(needle, str(ctx.exception))

    def test_the_together_percentage_bounds_are_inclusive(self):
        # 0 turns the check off; 100 asks for the whole session.
        self.assertEqual(self.load({"min_together_pct": 0})
                         .tutoring.min_together_pct, 0)
        self.assertEqual(self.load({"min_together_pct": 100})
                         .tutoring.min_together_pct, 100)
        self.assertEqual(self.load({"early_end_grace_min": 0})
                         .tutoring.early_end_grace_min, 0)

    def test_unknown_keys_warn(self):
        cfg = self.load({"poll_interval": 90})
        self.assertTrue(any("tutoring block: poll_interval" in w
                            for w in cfg.warnings))

    def test_tutoring_is_a_known_top_level_key(self):
        cfg = self.load({})
        self.assertFalse(any("Unrecognised top-level" in w
                             for w in cfg.warnings))

    def test_the_effective_config_shows_the_block(self):
        shown = self.load().effective_dict()["tutoring"]
        self.assertEqual(shown["poll_interval_sec"], 90)
        self.assertEqual((shown["early_end_grace_min"],
                          shown["min_together_pct"]), (5, 75))

    def test_the_example_config_loads_with_empty_credentials(self):
        example = Path(__file__).resolve().parent.parent / \
            "sentinel_config.example.json"
        cfg = load_config(example)
        self.assertFalse(cfg.zoom.configured())
        self.assertFalse(any("tutoring" in w for w in cfg.warnings))
        # The example spells out every setting, at its default.
        self.assertEqual(cfg.tutoring, TutoringConfig())
        raw = json.loads(example.read_text(encoding="utf-8"))["tutoring"]
        self.assertEqual(set(raw), KNOWN_TUTORING_KEYS)


class TutoringReloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sentinel_config.json"
        self.write({})
        self.service = SentinelService(config=load_config(self.path),
                                       db=DB(Path(":memory:")))

    def tearDown(self):
        self.service.tutoring_monitor.stop()
        self.service.db.close()
        self.tmp.cleanup()

    def write(self, tutoring):
        self.path.write_text(json.dumps({"devices": DEVICES,
                                         "web": asdict(make_test_web_config()),
                                         "tutoring": tutoring}),
                             encoding="utf-8")

    def test_an_unchanged_block_is_not_reported(self):
        summary = self.service.reload_config()
        self.assertNotIn("tutoring", summary["settings_changed"])

    def test_new_variance_thresholds_reach_the_monitor(self):
        for block in ({"min_together_pct": 50}, {"early_end_grace_min": 9}):
            with self.subTest(block=block):
                self.write(block)
                summary = self.service.reload_config()
                self.assertIn("tutoring", summary["settings_changed"])
                status = self.service.tutoring_monitor.status()
                key, value = next(iter(block.items()))
                self.assertEqual(status[key], value)

    def test_enabled_starts_and_stops_the_thread_only_in_a_running_service(self):
        self.write({"enabled": False})
        self.service.reload_config()
        self.write({"enabled": True})
        self.service.reload_config()
        # Never start()ed: a reload must not start a thread on its own.
        self.assertFalse(self.service.tutoring_monitor.is_alive())
        self.service._started = True
        self.write({"enabled": False, "lead_minutes": 3})
        self.service.reload_config()
        self.assertFalse(self.service.tutoring_monitor.is_alive())
        self.write({"enabled": True})
        self.service.reload_config()
        self.assertTrue(self.service.tutoring_monitor.is_alive())


if __name__ == "__main__":
    unittest.main()
