"""Exercise the examples offline using the same parsers as an installation."""
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from sentinel import codec_config, schedule_apply, schedule_export, schedule_files
from sentinel.config import ConfigError, load_config, require_web_config
from sentinel.db import DB
from sentinel.tutoring.schedule_csv import parse_schedule
from sentinel.upgrade.github import GitHubReleases, ReleaseUnavailable

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
SCHEDULE = EXAMPLES / "schedule"


class PublicExamples(unittest.TestCase):
    def setUp(self):
        self.config = load_config(ROOT / "sentinel_config.example.json")

    def test_example_cannot_start_or_reload(self):
        self.assertFalse(self.config.scheduling_enabled)
        self.assertFalse(any(room.monitor for room in self.config.devices))
        self.assertEqual(self.config.closings.mode, "off")
        self.assertFalse(self.config.zoom.configured())
        web = self.config.web
        for action in ("start", "reload"):
            with self.assertRaisesRegex(ConfigError, "example"):
                require_web_config(web, action)
        web.api_token = "a" * 40
        web.secret_key = "b" * 64
        with self.assertRaisesRegex(ConfigError, "example"):
            require_web_config(web)

    def test_no_implicit_github_target(self):
        transport, runner = Mock(), Mock()
        source = GitHubReleases(repo="", transport=transport, run=runner)
        with self.assertRaises(ReleaseUnavailable):
            source.fetch("2.17.3")
        transport.assert_not_called()
        runner.assert_not_called()

    def test_schedule_import_round_trip(self):
        files = {f: (SCHEDULE / f).read_text(encoding="utf-8") for f in schedule_files.CSV_FILES}
        meta = json.loads((SCHEDULE / schedule_files.METADATA_FILE).read_text(encoding="utf-8"))
        self.assertEqual(meta["fingerprint"], schedule_files.schedule_fingerprint(files))
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        plan = schedule_apply.plan_apply(db, self.config, files, "2026-09-01")
        self.assertEqual(plan.errors, [])
        schedule_apply.apply_plan(db, plan, "2026-09-01")
        self.assertEqual(schedule_export.export_files(db), files)

    def test_codec_examples_match_config(self):
        folder = EXAMPLES / "codec_configs"
        manifest = codec_config.load_manifest(folder / "_manifest.json")
        for device in self.config.devices:
            row = manifest["devices"][device.name]
            self.assertEqual((row["school"], row["ip"]), (device.school, device.ip))
            self.assertEqual(row["file"], codec_config.slug(device.name) + ".txt")
            self.assertEqual(codec_config.read_snapshot_sip(device.name, folder), device.sip_uri)

    def test_tutoring_week(self):
        data = (SCHEDULE / "tutoring" / "week.example.csv").read_text(encoding="utf-8")
        result = parse_schedule(data)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(len(result.sessions), 2)
