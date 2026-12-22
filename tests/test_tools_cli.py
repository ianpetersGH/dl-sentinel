"""Unit tests for operational CLI tools under tools/."""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"
sys.path.insert(0, str(TOOLS_DIR))

import pexip_dialout_preflight                        # noqa: E402
import pexip_hangup_participant                       # noqa: E402


MINIMAL_CONFIG = {
    "pexip": {
        "address": "10.0.0.1",
        "username": "admin",
        "password": "pwd",
        "sip_domain": "example.org",
        "system_location": "Main Location",
    },
    "devices": [
        {
            "name": "Room A",
            "school": "School 1",
            "ip": "10.0.1.1",
            "sip_uri": "rooma@example.org",
            "type": "codec",
            "auto_answer": True,
        },
        {
            "name": "Room B",
            "school": "School 2",
            "ip": "10.0.1.2",
            "sip_uri": "",
            "type": "codec",
            "auto_answer": False,
        }
    ]
}


class ToolsCLITests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmpdir.name) / "sentinel_config.json"
        self.cfg_path.write_text(json.dumps(MINIMAL_CONFIG), encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_probe_commands_reject_missing_or_blank_conference_before_side_effects(self):
        for tool in (pexip_dialout_preflight,):
            for mode in ([], ["--apply"]):
                for conference in ([], ["--conference", ""], ["--conference", "  "]):
                    with self.subTest(tool=tool.__name__, mode=mode, conference=conference):
                        with patch("sys.argv", [tool.__name__, "--room", "Room A"] + mode + conference), \
                             patch("sentinel.config.load_config") as config, \
                             patch("sentinel.codec.CodecClient") as codec, \
                             patch("sentinel.pexip.PexipClient") as pexip, \
                             patch("sentinel.db.DB") as db, \
                             patch("sys.stderr", new_callable=io.StringIO) as err:
                            with self.assertRaises(SystemExit) as raised:
                                tool.main()
                            self.assertEqual(raised.exception.code, 2)
                            self.assertIn("--conference", err.getvalue())
                            for untouched in (config, codec, pexip, db):
                                untouched.assert_not_called()

    def test_probe_commands_use_the_explicit_trimmed_alias(self):
        for tool in (pexip_dialout_preflight,):
            with self.subTest(tool=tool.__name__):
                with patch("sys.argv", [tool.__name__, "--config", str(self.cfg_path),
                                        "--room", "Room A", "--conference", " test-vmr ",
                                        "--apply", "--no-record"]), \
                     patch("sentinel.codec.CodecClient"), \
                     patch("sentinel.pexip.PexipClient"), \
                     patch("sentinel.dialout_probe.DialoutProbe") as probe, \
                     patch("sys.stdout", new_callable=io.StringIO):
                    probe.return_value.codec_is_idle.return_value = (True, "idle")
                    probe.return_value.run.return_value = {
                        "device_name": "Room A", "outcome": "connected"}
                    self.assertEqual(tool.main(), 0)
                    self.assertEqual(probe.return_value.run.call_count, 1)
                    self.assertEqual(probe.return_value.run.call_args.args[1], "test-vmr")

    def test_pexip_dialout_preflight_dry_run_and_refusal(self):
        # Room with missing sip_uri
        with patch("sys.argv", ["pexip_dialout_preflight.py", "--conference", "test-vmr", "--config", str(self.cfg_path),
                                "--room", "Room B"]), \
             patch("sys.stderr", new_callable=io.StringIO) as fake_err:
            ret = pexip_dialout_preflight.main()
            self.assertEqual(ret, 2)
            self.assertIn("has no sip_uri", fake_err.getvalue())

        # Dry run
        with patch("sys.argv", ["pexip_dialout_preflight.py", "--conference", "test-vmr", "--config", str(self.cfg_path),
                                "--room", "Room A"]), \
             patch("sys.stdout", new_callable=io.StringIO) as fake_out:
            ret = pexip_dialout_preflight.main()
            self.assertEqual(ret, 0)
            self.assertIn("DRY RUN", fake_out.getvalue())

        # Refusal when node is busy
        with patch("sys.argv", ["pexip_dialout_preflight.py", "--conference", "test-vmr", "--config", str(self.cfg_path),
                                "--room", "Room A", "--apply"]), \
             patch("sentinel.dialout_probe.DialoutProbe.node_is_idle", return_value=False), \
             patch("sentinel.pexip.PexipClient.participants_all", return_value=[{"display_name": "Active", "conference": "60001"}]), \
             patch("sys.stderr", new_callable=io.StringIO) as fake_err:
            ret = pexip_dialout_preflight.main()
            self.assertEqual(ret, 1)
            self.assertIn("REFUSING", fake_err.getvalue())

    def test_pexip_hangup_participant_list_and_disconnect(self):
        fake_participants = [
            {
                "id": "part-uuid-1",
                "conference": "60001",
                "call_direction": "in",
                "destination_alias": "60001@example.org",
                "source_alias": "rooma@example.org",
                "connect_time": "2026-08-20T16:00:00",
            }
        ]

        # List live
        with patch("sys.argv", ["pexip_hangup_participant.py", "--config", str(self.cfg_path)]), \
             patch("sentinel.pexip.PexipClient.participants_all", return_value=fake_participants), \
             patch("sys.stdout", new_callable=io.StringIO) as fake_out:
            ret = pexip_hangup_participant.main()
            self.assertEqual(ret, 0)
            self.assertIn("part-uuid-1", fake_out.getvalue())

        # Dry run with valid id
        with patch("sys.argv", ["pexip_hangup_participant.py", "--config", str(self.cfg_path),
                                "--disconnect", "part-uuid-1"]), \
             patch("sentinel.pexip.PexipClient.participants_all", return_value=fake_participants), \
             patch("sys.stdout", new_callable=io.StringIO) as fake_out:
            ret = pexip_hangup_participant.main()
            self.assertEqual(ret, 0)
            self.assertIn("Dry run (no --apply)", fake_out.getvalue())

        # Apply disconnect
        with patch("sys.argv", ["pexip_hangup_participant.py", "--config", str(self.cfg_path),
                                "--disconnect", "part-uuid-1", "--apply"]), \
             patch("sentinel.pexip.PexipClient.participants_all", return_value=fake_participants), \
             patch("sentinel.pexip.PexipClient.disconnect_participant") as mock_disc, \
             patch("sys.stdout", new_callable=io.StringIO) as fake_out:
            ret = pexip_hangup_participant.main()
            self.assertEqual(ret, 0)
            self.assertIn("Disconnected", fake_out.getvalue())
            mock_disc.assert_called_once_with("part-uuid-1")


if __name__ == "__main__":
    unittest.main()
