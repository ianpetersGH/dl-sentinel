"""The http_feedback, fleet_policy and connection_types config blocks (#473): fleet data that
used to be hardcoded. Absent blocks are inert; bad ones warn, never stop
the service; the tracked fleet config plus the 2.17.0 patch keep today's
behaviour."""

import json
import tempfile
import unittest
from pathlib import Path

from fixtures import FLEET_POLICY
from sentinel import drift
from sentinel.codec_fixes import plan_for
from sentinel.config import FleetPolicyConfig, HttpFeedbackConfig, load_config
from sentinel.upgrade import patches
from sentinel.upgrade.client import laptop_values

ROOT = Path(__file__).resolve().parent.parent
DEVICE = {"name": "Room A", "ip": "192.0.2.1", "username": "u", "password": "p"}


def load(**blocks):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "c.json"
        path.write_text(json.dumps({"devices": [DEVICE], **blocks}))
        return load_config(path)


class BlockLoading(unittest.TestCase):
    def test_absent_blocks_are_the_neutral_defaults(self):
        cfg = load()
        self.assertEqual(cfg.http_feedback, HttpFeedbackConfig())
        self.assertEqual(cfg.http_feedback.retired_hosts(), {})
        self.assertEqual(cfg.fleet_policy, FleetPolicyConfig())
        self.assertFalse([w for w in cfg.warnings if "fleet_policy" in w or "http_feedback" in w])

    def test_full_blocks_load(self):
        cfg = load(
            http_feedback={"retired_servers": [
                {"hosts": ["TMS.Example.org", "192.0.2.228"], "reason": "retired"}]},
            fleet_policy={"suppressed_diagnostics": ["SomeType"],
                          "volatile_settings": ["^Audio .* Mode$"],
                          "listenport_warning": " note ",
                          "closure_excluded_schools": ["Network Core"]})
        self.assertEqual(cfg.http_feedback.retired_hosts(),
                         {"tms.example.org": "retired", "192.0.2.228": "retired"})
        policy = cfg.fleet_policy
        self.assertEqual(policy.suppressed_diagnostics, ("SomeType",))
        self.assertTrue(policy.is_volatile("Audio Input HDMI 2 Mode"))
        self.assertFalse(policy.is_volatile("SIP ListenPort"))
        self.assertEqual(policy.listenport_warning, "note")
        self.assertEqual(policy.closure_excluded_schools, ("Network Core",))

    def test_bad_blocks_warn_and_fall_back(self):
        cfg = load(http_feedback=["nope"], fleet_policy="nope")
        self.assertEqual(cfg.http_feedback, HttpFeedbackConfig())
        self.assertEqual(cfg.fleet_policy, FleetPolicyConfig())
        self.assertEqual(2, len([w for w in cfg.warnings
                                 if "fleet_policy" in w or "http_feedback" in w]))

    def test_bad_entries_are_dropped_with_a_warning(self):
        cfg = load(
            http_feedback={"retired_servers": [{"hosts": [], "reason": "x"},
                                               {"hosts": ["a.example"]},
                                               {"hosts": ["b.example"], "reason": "ok"}]},
            fleet_policy={"volatile_settings": ["(", "^ok$"], "suppressed_diagnostics": "x",
                          "listenport_warning": 5})
        self.assertEqual(cfg.http_feedback.retired_hosts(), {"b.example": "ok"})
        self.assertEqual(len(cfg.fleet_policy.volatile_settings), 1)
        self.assertEqual(cfg.fleet_policy.suppressed_diagnostics, ())
        self.assertEqual(cfg.fleet_policy.listenport_warning, "")
        self.assertGreaterEqual(len(cfg.warnings), 4)


class ConnectionTypeLoading(unittest.TestCase):
    def test_absent_is_none(self):
        self.assertEqual(load().connection_types, ())

    def test_entries_load_in_order(self):
        cfg = load(connection_types=[
            {"key": "partner", "label": "Partner", "domains": ["VC.Partner.Example."]},
            {"key": "college", "label": "College", "name_pattern": "\\bcollege\\b",
             "title": "t"}])
        partner, college = cfg.connection_types
        self.assertEqual(partner.domains, ("vc.partner.example",))
        self.assertTrue(college.name_pattern.search("A COLLEGE room"))
        self.assertEqual(college.title, "t")

    def test_bad_entries_are_dropped_with_a_warning(self):
        cfg = load(connection_types=[
            {"key": "zoom", "label": "Z", "domains": ["a.example"]},       # built-in key
            {"key": "Bad Key", "label": "B", "domains": ["a.example"]},
            {"key": "nolabel", "domains": ["a.example"]},
            {"key": "nothing", "label": "N"},                              # no match rule
            {"key": "badre", "label": "R", "name_pattern": "("},
            {"key": "ok", "label": "OK", "domains": ["a.example"]},
            {"key": "ok", "label": "Again", "domains": ["b.example"]},     # duplicate
            "nope"])
        self.assertEqual([t.key for t in cfg.connection_types], ["ok"])
        self.assertEqual(7, len([w for w in cfg.warnings if "connection_types" in w]))
        self.assertEqual(load(connection_types={"a": 1}).connection_types, ())


class NeutralBehaviour(unittest.TestCase):
    BASELINE = ("# Room A\n# version: ce9.15.3.22\n#\n\n"
                "xConfiguration SIP ListenPort: Off\n"
                "xConfiguration Audio Input HDMI 2 Mode: On\n")
    LIVE = ["xConfiguration SIP ListenPort: On", "xConfiguration Audio Input HDMI 2 Mode: Off"]

    def test_without_policy_every_change_counts_and_no_note_is_added(self):
        result = drift.compare("Room A", self.LIVE, self.BASELINE)
        self.assertEqual(len(result.changed), 2)
        self.assertNotIn("WARNING", result.message())

    def test_with_policy_the_volatile_setting_is_ignored_and_noted(self):
        result = drift.compare("Room A", self.LIVE, self.BASELINE, FLEET_POLICY)
        self.assertEqual([c[0] for c in result.changed], ["SIP ListenPort"])
        self.assertIn(FLEET_POLICY.listenport_warning, result.message())

    def test_without_retired_servers_the_repair_deregisters_nothing_for_that(self):
        slots = [("1", "https://tms.example.org/feedback", "OK", [])]
        self.assertEqual(plan_for(slots), ([], []))


class ExampleFleetTests(unittest.TestCase):
    """The public example supports the same patch and configuration paths."""

    def test_patch_fills_both_blocks_from_the_fleet_config(self):
        fleet = json.loads((ROOT / "sentinel_config.example.json").read_text(encoding="utf-8"))
        todo = [p for p in patches.pending(patches.load(ROOT / "config_patches"), "2.16.0")
                if p["version"] == "2.17.0"]
        self.assertEqual(len(todo), 1)
        values = laptop_values(todo, ROOT / "sentinel_config.example.json")
        blocks = ("http_feedback", "fleet_policy", "connection_types")
        live = {k: v for k, v in fleet.items() if k not in blocks}
        new, changes, unresolved = patches.apply(live, todo, values)
        self.assertEqual(unresolved, [])
        for block in blocks:
            self.assertEqual(new[block], fleet[block])
        # A server that already has a block keeps it.
        again, changes, _ = patches.apply(new, todo, values)
        self.assertEqual(changes, [])

    def test_fleet_config_prints_for_check_config(self):
        """What the upgrader's --check-config does with the patched config:
        it must print, with every pattern as the file spells it."""
        fleet = json.loads((ROOT / "sentinel_config.example.json").read_text(encoding="utf-8"))
        cfg = load_config(ROOT / "sentinel_config.example.json")
        effective = json.loads(cfg.format_effective())
        self.assertEqual(effective["fleet_policy"]["volatile_settings"],
                         fleet["fleet_policy"]["volatile_settings"])
        self.assertEqual([t["name_pattern"] for t in effective["connection_types"]],
                         [t.get("name_pattern") for t in fleet["connection_types"]])

    def test_example_policy_and_retired_hosts(self):
        cfg = load_config(ROOT / "sentinel_config.example.json")
        self.assertEqual(cfg.fleet_policy, FLEET_POLICY)
        self.assertEqual(len(cfg.http_feedback.retired_servers), 2)
        self.assertEqual(len(cfg.http_feedback.retired_hosts()), 5)

    def test_example_connection_types(self):
        """Today's two partners: a domain-matched one shown first and a
        name-matched one that wins over it, as the hardcoded order did."""
        cfg = load_config(ROOT / "sentinel_config.example.json")
        self.assertFalse([w for w in cfg.warnings if "connection_types" in w])
        first, second = cfg.connection_types
        self.assertTrue(first.domains)
        self.assertIsNone(first.name_pattern)
        self.assertFalse(second.domains)
        self.assertIsNotNone(second.name_pattern)
        for conn in (first, second):
            self.assertEqual(conn.label, conn.key.upper())
            self.assertTrue(conn.title)


if __name__ == "__main__":
    unittest.main()
