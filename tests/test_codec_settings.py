"""prepare/apply_codec_config and read_codec against a fake codec that keeps
a real Configuration tree (CE and TC7 layouts) and applies /putxml to it."""

import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sentinel.codec_config import capture_configurations
from sentinel.codec_fixes import StalePlanError
from sentinel.codec_settings import (CHANGE, NEEDS_INDEX, NOT_A_SETTING,
                                     NOT_SUPPORTED, RISKY_PATHS, UNCHANGED,
                                     PathError, RiskyPathError,
                                     apply_codec_config,
                                     build_configuration_xml,
                                     normalize_request, normalize_settings,
                                     parse_location, parse_path,
                                     prepare_codec_config, read_codec)
from sentinel.config import DeviceConfig
from sentinel.mcp_adapter import TOOL_SPECS, MCPServer

from fixtures import WebTestCase, room
from helpers import TEST_API_TOKEN

CE_XML = """<Configuration product="Cisco Codec" version="ce9.15.3.22">
<Conference><AutoAnswer><Mode>Off</Mode><Delay>0</Delay></AutoAnswer></Conference>
<HttpFeedback><TlsVerify>On</TlsVerify><UseHttpProxy>On</UseHttpProxy></HttpFeedback>
<Network item="1"><IPv4><Address>10.0.0.1</Address></IPv4></Network>
<SIP><ListenPort>Off</ListenPort></SIP>
<SystemUnit><Name>Room</Name></SystemUnit>
<Video><Output>
<Connector item="1"><MonitorRole>First</MonitorRole></Connector>
<Connector item="2"><MonitorRole>Second</MonitorRole></Connector>
</Output></Video>
</Configuration>"""

TC7_XML = """<Configuration product="Cisco Codec" version="TC7.3.16.4943927">
<Conference item="1"><AutoAnswer item="1"><Mode item="1">Off</Mode></AutoAnswer></Conference>
<SIP item="1"><ListenPort item="1">Off</ListenPort></SIP>
<Video item="1"><Output item="1">
<Connector item="1"><MonitorRole item="1">First</MonitorRole></Connector>
<Connector item="2"><MonitorRole item="1">Second</MonitorRole></Connector>
</Output></Video>
</Configuration>"""


def _tag(node):
    return node.tag.split("}")[-1]


class ConfigCodec:
    """Codecs keyed by device name, each a live Configuration tree.

    getxml answers a Configuration location with the whole tree when the
    section exists and an error document when it does not (how a codec
    without the section might say so); /putxml merges the posted document
    into the tree the way a codec does, matching item="1" to an untagged
    node on a single-instance section."""

    def __init__(self, docs, backup_dir=None):
        self.trees = {name: ET.fromstring(xml) for name, xml in docs.items()}
        self.backup_dir = backup_dir
        self.in_call = set()
        self.unreachable = set()
        self.reject = set()      # rooms whose /putxml answers status=Error
        self.ignore = set()      # rooms that accept a write and keep nothing
        self.posts = []
        self.backup_seen = []
        self.reads = []

    def get(self, device, path):
        if device.name in self.unreachable:
            raise OSError("connection refused")
        location = path.split("location=", 1)[1]
        self.reads.append((device.name, location))
        if location.startswith("/Status"):
            return b"<Status><SystemUnit><Name>x</Name></SystemUnit></Status>", "https", 1
        node = self.trees[device.name]
        for name in location.split("/")[2:]:
            node = next((c for c in node if _tag(c) == name), None)
            if node is None:
                return b"<XPathError><Reason>No match</Reason></XPathError>", "https", 1
        return ET.tostring(self.trees[device.name]), "https", 1

    def fetch_status_xml(self, device):
        if device.name in self.unreachable:
            raise OSError("connection refused")
        call = ('<Call item="3"><RemoteNumber>60001@x</RemoteNumber>'
                '<Status>Connected</Status></Call>'
                if device.name in self.in_call else "")
        return f"<Status>{call}</Status>".encode(), "https", 1

    def post_command(self, device, xml):
        if self.backup_dir is not None:
            self.backup_seen.append(
                any(Path(self.backup_dir).glob("codec_config_*.json")))
        self.posts.append((device.name, xml))
        if device.name in self.reject:
            return (b'<Configuration><Result status="Error">'
                    b'<Reason>Bad value</Reason></Result></Configuration>')
        if device.name not in self.ignore:
            self._merge(self.trees[device.name], ET.fromstring(xml))
        return b'<Configuration><Success/></Configuration>'

    def _merge(self, live, posted):
        for child in posted:
            item = child.get("item")
            same = [c for c in live if _tag(c) == child.tag]
            match = [c for c in same if c.get("item") == item]
            if not match and item is None and len(same) == 1:
                match = same
            if not match:
                raise AssertionError(f"codec has no {child.tag} {item}")
            if len(child):
                self._merge(match[0], child)
            else:
                match[0].text = child.text

    def value(self, name, *tags):
        node = self.trees[name]
        for tag in tags:
            node = next(c for c in node if _tag(c) == tag
                        or f"{_tag(c)}#{c.get('item')}" == tag)
        return node.text


def device(name, ip="10.0.0.1"):
    return DeviceConfig(name=name, school="School", ip=ip)


def no_settle():
    return patch("sentinel.codec_settings.time",
                 SimpleNamespace(sleep=lambda _s: None))


class PathTests(unittest.TestCase):
    def test_paths_parse_in_the_baseline_form(self):
        self.assertEqual(parse_path("HttpFeedback TlsVerify"),
                         ("HttpFeedback TlsVerify",
                          [("HttpFeedback", None), ("TlsVerify", None)]))
        self.assertEqual(
            parse_path("xConfiguration  Video Output Connector 02 MonitorRole")[1],
            [("Video", None), ("Output", None), ("Connector", "2"),
             ("MonitorRole", None)])
        # A TC7 baseline line indexes every node and pastes straight in.
        self.assertEqual(parse_path("SIP 1 ListenPort 1")[0],
                         "SIP 1 ListenPort 1")

    def test_bad_paths_are_refused(self):
        for bad in ("", "   ", "1 SIP", "SIP 1 2 ListenPort", "SIP<x>",
                    "SIP/ListenPort", "Sip ListenPort&", 'a"b', None, 7,
                    "x" + " y" * 30):
            with self.subTest(bad=bad), self.assertRaises(PathError):
                parse_path(bad)

    def test_values_must_be_single_line_strings(self):
        for bad in (True, None, 1.5, ["Off"], "a\nb", "x" * 1025):
            with self.subTest(bad=bad), self.assertRaises(PathError):
                normalize_settings({"HttpFeedback TlsVerify": bad})
        self.assertEqual(normalize_settings({"Audio DefaultVolume": 50}),
                         {"Audio DefaultVolume": "50"})

    def test_the_same_setting_twice_is_refused(self):
        with self.assertRaises(PathError):
            normalize_settings({"HttpFeedback TlsVerify": "Off",
                                "xConfiguration HttpFeedback  TlsVerify": "On"})

    def test_password_settings_are_refused_even_when_risky_is_allowed(self):
        with self.assertRaises(PathError) as ctx:
            normalize_settings({"SIP Authentication Password": "x"},
                               allow_risky=True)
        self.assertIn("***", str(ctx.exception))

    def test_xml_merges_sections_keeps_items_and_escapes_values(self):
        xml = build_configuration_xml([
            ([("Video", None), ("Output", None), ("Connector", "2"),
              ("MonitorRole", None)], "Third"),
            ([("Video", None), ("Output", None), ("Connector", "1"),
              ("MonitorRole", None)], "First"),
            ([("SystemUnit", None), ("Name", None)], 'A&B <"room">'),
        ])
        root = ET.fromstring(xml)
        self.assertEqual(root.tag, "Configuration")
        connectors = root.findall("./Video/Output/Connector")
        self.assertEqual(len(root.findall("./Video")), 1)
        self.assertEqual([(c.get("item"), c.find("MonitorRole").text)
                          for c in connectors], [("2", "Third"), ("1", "First")])
        self.assertEqual(root.find("./SystemUnit/Name").text, 'A&B <"room">')
        self.assertNotIn("<room>", xml)

    def test_an_emptied_value_is_written_as_empty_text(self):
        # A rollback may restore an empty URL; never as a self-closed tag.
        self.assertEqual(
            build_configuration_xml([([("Phonebook", None), ("Server", "1"),
                                       ("URL", None)], "")]),
            '<Configuration><Phonebook><Server item="1"><URL></URL>'
            '</Server></Phonebook></Configuration>')
        self.assertEqual(normalize_settings({"SystemUnit Name": "  Room "}),
                         {"SystemUnit Name": "Room"})

    def test_xml_refuses_a_bad_segment(self):
        for path in ([("Bad<", None)], [("SIP", "1x")]):
            with self.subTest(path=path), self.assertRaises(PathError):
                build_configuration_xml([(path, "On")])

    def test_room_settings_override_and_validate(self):
        wanted = normalize_request(
            ["A", "B"], {"HttpFeedback TlsVerify": "Off"},
            {"B": {"HttpFeedback TlsVerify": "On", "SystemUnit Name": "B"}})
        self.assertEqual(wanted["A"], {"HttpFeedback TlsVerify": "Off"})
        self.assertEqual(wanted["B"], {"HttpFeedback TlsVerify": "On",
                                       "SystemUnit Name": "B"})
        for args in (([], {"a b": "c"}, None), (["A"], None, None),
                     (["A"], None, {"C": {"a b": "c"}}),
                     (["A"], None, ["x"])):
            with self.subTest(args=args), self.assertRaises(PathError):
                normalize_request(*args)


class RiskyPathTests(unittest.TestCase):
    RISKY = ("SIP ListenPort", "sip 1 listenport 1",
             "NetworkServices HTTP Mode",
             "NetworkServices HTTPS Server MinimumTLSVersion",
             "NetworkServices XMLAPI Mode",
             "Network 1 IPv4 Address", "Network IPv6 Assignment",
             "Network 1 VLAN Voice Mode", "Network 1 DNS Server 1 Address",
             "Network IPStack", "Network 1 IEEE8021X Mode",
             "UserManagement LDAP Mode", "Security Session InactivityTimeout",
             "Provisioning Mode", "Provisioning ExternalManager Address")
    SAFE = ("HttpFeedback TlsVerify", "NetworkServices SSH Mode",
            "Network 1 MTU", "Provisioning TlsVerify", "SIP TlsVerify",
            "Conference AutoAnswer Mode")

    def test_risky_paths_are_refused_without_allow_risky(self):
        for path in self.RISKY:
            with self.subTest(path=path):
                with self.assertRaises(RiskyPathError):
                    normalize_settings({path: "x"})
                self.assertTrue(normalize_settings({path: "x"},
                                                   allow_risky=True))

    def test_ordinary_paths_need_no_flag(self):
        for path in self.SAFE:
            with self.subTest(path=path):
                self.assertTrue(normalize_settings({path: "x"}))

    def test_the_refusal_names_the_safer_tool_for_listenport(self):
        with self.assertRaises(RiskyPathError) as ctx:
            normalize_settings({"SIP ListenPort": "On"})
        self.assertIn("prepare_listenport", str(ctx.exception))
        self.assertTrue(all(reason for _pattern, reason in RISKY_PATHS))


class PrepareApplyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backups = Path(self.temp.name)
        self.codec = ConfigCodec({"CE": CE_XML, "TC": TC7_XML, "CE2": CE_XML},
                                 backup_dir=self.backups)
        self.devices = [device("CE"), device("TC", "10.0.0.2"),
                        device("CE2", "10.0.0.3")]
        settle = no_settle()
        settle.start()
        self.addCleanup(settle.stop)

    def prepare(self, settings, devices=None, room_settings=None,
                allow_risky=False):
        devices = devices or self.devices
        wanted = normalize_request([d.name for d in devices], settings,
                                   room_settings, allow_risky)
        # Through JSON, as the plan travels to the agent and back.
        return json.loads(json.dumps(prepare_codec_config(
            self.codec, devices, wanted, allow_risky=allow_risky)))

    def apply(self, plan, **kwargs):
        kwargs.setdefault("device_resolver", lambda name: next(
            (d for d in self.devices if d.name == name), None))
        return apply_codec_config(plan, self.codec, backup_dir=self.backups,
                                  **kwargs)

    @staticmethod
    def by_path(row):
        return {s["path"]: s for s in row["settings"]}

    def test_prepare_reports_current_desired_and_not_supported(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off",
                             "Conference AutoAnswer Mode": "On"})
        rows = {row["device_name"]: row for row in plan["rows"]}
        ce = self.by_path(rows["CE"])
        self.assertEqual((ce["HttpFeedback TlsVerify"]["current"],
                          ce["HttpFeedback TlsVerify"]["status"]), ("On", CHANGE))
        tc = self.by_path(rows["TC"])
        # TC7 has no HttpFeedback configuration at all.
        self.assertEqual(tc["HttpFeedback TlsVerify"]["status"], NOT_SUPPORTED)
        self.assertIsNone(tc["HttpFeedback TlsVerify"]["current"])
        self.assertEqual(tc["Conference AutoAnswer Mode"]["status"], CHANGE)
        self.assertEqual(rows["TC"]["action"], "write")
        self.assertEqual(rows["TC"]["version"], "TC7.3.16.4943927")
        self.assertEqual(plan["summary"]["by_path"]["HttpFeedback TlsVerify"],
                         {CHANGE: 2, NOT_SUPPORTED: 1})
        self.assertEqual(self.codec.posts, [])

    def test_prepare_reads_once_narrowly_and_falls_back_for_a_missing_section(self):
        self.prepare({"HttpFeedback TlsVerify": "Off"}, devices=self.devices[:2])
        self.assertEqual(self.codec.reads, [
            ("CE", "/Configuration/HttpFeedback"),
            ("TC", "/Configuration/HttpFeedback"),
            ("TC", "/Configuration")])

    def test_unreachable_room_is_an_error_entry_not_a_failed_job(self):
        self.codec.unreachable.add("CE2")
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"})
        self.assertEqual([r["device_name"] for r in plan["rows"]], ["CE", "TC"])
        self.assertEqual(plan["errors"][0]["device_name"], "CE2")
        self.assertEqual(plan["summary"]["rooms_unreachable"], 1)

    def test_prepare_flags_index_needed_sections_and_typos(self):
        plan = self.prepare({"Video Output Connector MonitorRole": "First",
                             "HttpFeedback": "x",
                             "HttpFeedbak TlsVerify": "Off"},
                            devices=self.devices[:1])
        settings = self.by_path(plan["rows"][0])
        self.assertEqual(settings["Video Output Connector MonitorRole"]["status"],
                         NEEDS_INDEX)
        self.assertIn("1, 2", settings["Video Output Connector MonitorRole"]["detail"])
        self.assertEqual(settings["HttpFeedback"]["status"], NOT_A_SETTING)
        self.assertEqual(plan["rows"][0]["action"], "none")
        self.assertEqual(plan["summary"]["not_found_anywhere"],
                         ["HttpFeedbak TlsVerify"])

    def test_case_only_difference_is_unchanged(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "on"},
                            devices=self.devices[:1])
        self.assertEqual(plan["rows"][0]["settings"][0]["status"], UNCHANGED)

    def test_apply_backs_up_first_writes_verifies_and_offers_rollback(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off",
                             "Conference AutoAnswer Mode": "On"})
        result = self.apply(plan)
        self.assertTrue(result["ok"])
        self.assertEqual(result["counts"], {"verified": 3})
        self.assertTrue(all(self.codec.backup_seen))
        self.assertTrue(Path(result["backup"]).exists())
        self.assertEqual(self.codec.value("CE", "HttpFeedback", "TlsVerify"), "Off")
        self.assertEqual(self.codec.value("TC", "Conference", "AutoAnswer", "Mode"), "On")
        # One document per room; TC7 gets no item="1" on single sections,
        # and nothing for the setting it does not have.
        posts = dict(self.codec.posts)
        self.assertEqual(posts["TC"], "<Configuration><Conference><AutoAnswer>"
                                      "<Mode>On</Mode></AutoAnswer></Conference>"
                                      "</Configuration>")
        self.assertIn("<HttpFeedback><TlsVerify>Off</TlsVerify>", posts["CE"])
        tc = {s["path"]: s for s in next(
            r for r in result["results"] if r["device_name"] == "TC")["settings"]}
        self.assertEqual(tc["HttpFeedback TlsVerify"]["status"], NOT_SUPPORTED)
        self.assertTrue(tc["Conference AutoAnswer Mode"]["verified"])

        self.assertEqual(result["rollback"]["rooms"], ["CE", "TC", "CE2"])
        self.assertEqual(result["rollback"]["room_settings"]["TC"],
                         {"Conference AutoAnswer Mode": "Off"})
        self.assertNotIn("allow_risky", result["rollback"])
        self.assertEqual(result["baseline"]["files"][1], "codec_configs/tc.txt")
        self.assertIn("re-snapshotting the baseline", result["baseline"]["note"])

        # Rollback is the same prepare/apply with the returned arguments.
        rollback = result["rollback"]
        back = self.prepare(None, devices=self.devices,
                            room_settings=rollback["room_settings"])
        self.assertTrue(self.apply(back)["ok"])
        self.assertEqual(self.codec.value("CE", "HttpFeedback", "TlsVerify"), "On")
        self.assertEqual(self.codec.value("TC", "Conference", "AutoAnswer", "Mode"), "Off")

    def test_indexed_nodes_are_written_with_their_item(self):
        plan = self.prepare({"Video Output Connector 2 MonitorRole": "Third"},
                            devices=self.devices[:2])
        result = self.apply(plan)
        self.assertTrue(result["ok"], result)
        posts = dict(self.codec.posts)
        self.assertIn('<Connector item="2"><MonitorRole>Third', posts["CE"])
        self.assertIn('<Connector item="2"><MonitorRole>Third', posts["TC"])
        self.assertEqual(self.codec.value("TC", "Video", "Output", "Connector#2",
                                          "MonitorRole"), "Third")
        self.assertEqual(self.codec.value("TC", "Video", "Output", "Connector#1",
                                          "MonitorRole"), "First")

    def test_a_room_with_nothing_to_change_is_not_written(self):
        plan = self.prepare({"SystemUnit Name": "Room"},
                            devices=self.devices[:1])
        result = self.apply(plan)
        self.assertEqual(self.codec.posts, [])
        self.assertEqual(result["results"][0]["status"], UNCHANGED)
        self.assertIsNone(result["rollback"])
        self.assertNotIn("baseline", result)

    def test_a_stale_room_refuses_the_whole_job_before_any_write(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"})
        self.codec.trees["CE2"].find("./HttpFeedback/TlsVerify").text = "Off"
        with self.assertRaises(StalePlanError) as ctx:
            self.apply(plan)
        self.assertIn("CE2", str(ctx.exception))
        self.assertEqual(self.codec.posts, [])
        self.assertEqual(list(self.backups.glob("*.json")), [])

    def test_an_altered_plan_is_stale(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"},
                            devices=self.devices[:1])
        plan["room_settings"]["CE"]["HttpFeedback TlsVerify"] = "Maybe"
        with self.assertRaises(StalePlanError):
            self.apply(plan)
        self.assertEqual(self.codec.posts, [])

    def test_a_room_unreachable_at_apply_is_stale(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"})
        self.codec.unreachable.add("CE")
        with self.assertRaises(StalePlanError) as ctx:
            self.apply(plan)
        self.assertIn("could not re-read", str(ctx.exception))
        self.assertEqual(self.codec.posts, [])

    def test_risky_paths_need_allow_risky_at_apply_too(self):
        plan = self.prepare({"Network IPv4 Address": "10.0.0.9"},
                            devices=self.devices[:1], allow_risky=True)
        with self.assertRaises(RiskyPathError):
            self.apply(plan)
        self.assertEqual(self.codec.posts, [])
        result = self.apply(plan, allow_risky=True)
        self.assertTrue(result["ok"])
        self.assertIn('<Network item="1"><IPv4><Address>10.0.0.9',
                      self.codec.posts[0][1])
        self.assertTrue(result["rollback"]["allow_risky"])

    def test_read_back_mismatch_fails_that_room_only(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"})
        self.codec.ignore.add("CE")
        result = self.apply(plan)
        self.assertFalse(result["ok"])
        rows = {r["device_name"]: r for r in result["results"]}
        self.assertEqual(rows["CE"]["status"], "failed")
        self.assertIn("read-back mismatch", rows["CE"]["error"])
        self.assertIs(rows["CE"]["settings"][0]["verified"], False)
        self.assertEqual(rows["CE2"]["status"], "verified")
        self.assertEqual(result["counts"],
                         {"failed": 1, "verified": 1, UNCHANGED: 1})
        # Only CE2 moved, so only CE2's baseline needs refreshing; both
        # attempted rooms are in the rollback.
        self.assertEqual(result["baseline"]["rooms"], ["CE2"])
        self.assertEqual(result["rollback"]["rooms"], ["CE", "CE2"])

    def test_a_rejected_write_fails_that_room_and_the_job_carries_on(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"})
        self.codec.reject.add("CE")
        result = self.apply(plan)
        rows = {r["device_name"]: r for r in result["results"]}
        self.assertEqual(rows["CE"]["status"], "failed")
        self.assertIn("Bad value", rows["CE"]["error"])
        self.assertEqual(rows["CE2"]["status"], "verified")
        self.assertFalse(result["ok"])

    def test_in_call_rooms_are_written_and_reported_unless_skipped(self):
        plan = self.prepare({"HttpFeedback TlsVerify": "Off"},
                            devices=[self.devices[0], self.devices[2]])
        self.codec.in_call.add("CE")
        self.assertEqual(plan["summary"]["rooms_in_call"], [])
        skipped = self.apply(plan, skip_in_call=True)
        rows = {r["device_name"]: r for r in skipped["results"]}
        self.assertEqual(rows["CE"]["status"], "skipped_in_call")
        self.assertEqual([name for name, _xml in self.codec.posts], ["CE2"])

        plan = self.prepare({"HttpFeedback TlsVerify": "Off"},
                            devices=self.devices[:1])
        self.assertEqual(plan["summary"]["rooms_in_call"], ["CE"])
        result = self.apply(plan)
        self.assertEqual(result["results"][0]["status"], "verified")
        self.assertIs(result["results"][0]["in_call"], True)

    def test_a_plan_of_another_kind_is_refused(self):
        with self.assertRaises(ValueError):
            self.apply({"kind": "http_feedback", "rows": []})


class BaselineNoteTests(PrepareApplyTests):
    """What an apply result says about the committed baseline (found on
    the first live write, 2026-12-01: a restore to the baseline's value
    still said to re-snapshot)."""

    PATH = "Conference AutoAnswer Mode"

    def change(self, value, baseline, devices=None):
        plan = self.prepare({self.PATH: value}, devices=devices)
        return self.apply(plan, baseline_lookup=baseline)

    def test_a_write_away_from_the_baseline_says_to_re_snapshot(self):
        result = self.change("On", lambda room: {self.PATH: "Off"},
                             devices=[self.devices[0]])
        self.assertEqual(result["baseline"]["rooms"], ["CE"])
        self.assertEqual(result["baseline"]["files"], ["codec_configs/ce.txt"])
        self.assertIn("re-snapshotting", result["baseline"]["note"])
        self.assertNotIn("matches_again", result["baseline"])

    def test_a_write_back_to_the_baseline_says_nothing_is_left_to_accept(self):
        result = self.change("On", lambda room: {self.PATH: "ON"},
                             devices=[self.devices[0]])
        self.assertEqual(result["baseline"]["rooms"], [])
        self.assertEqual(result["baseline"]["files"], [])
        self.assertEqual(result["baseline"]["matches_again"], ["CE"])
        self.assertIn("nothing to re-snapshot", result["baseline"]["note"])
        self.assertNotIn("re-snapshotting", result["baseline"]["note"])

    def test_rooms_are_sorted_into_each_group(self):
        baselines = {"CE": {self.PATH: "On"}, "CE2": {self.PATH: "Off"}}
        result = self.change("On", baselines.get,
                             devices=[self.devices[0], self.devices[2]])
        self.assertEqual(result["baseline"]["rooms"], ["CE2"])
        self.assertEqual(result["baseline"]["matches_again"], ["CE"])
        self.assertIn("re-snapshotting", result["baseline"]["note"])
        self.assertIn("nothing to re-snapshot",
                      result["baseline"]["matches_note"])

    def test_a_tc7_baseline_line_matches_the_plain_path(self):
        # TC7 files index every node: `Conference 1 AutoAnswer Mode`.
        result = self.change(
            "On", lambda room: {"Conference 1 AutoAnswer Mode": "On"},
            devices=[self.devices[1]])
        self.assertEqual(result["baseline"]["matches_again"], ["TC"])

    def test_no_baseline_or_a_failing_lookup_keeps_the_careful_answer(self):
        def broken(room):
            raise RuntimeError("history unavailable")
        for lookup in (None, lambda room: None, lambda room: {}, broken):
            with self.subTest(lookup=lookup):
                self.setUp()
                result = self.change("On", lookup, devices=[self.devices[0]])
                self.assertEqual(result["baseline"]["rooms"], ["CE"])
                self.assertIn("re-snapshotting", result["baseline"]["note"])


class BaselineLookupTests(unittest.TestCase):
    def test_the_route_reads_a_rooms_committed_baseline(self):
        from sentinel.web.agent import _baseline_lookup

        class History:
            def resolve(self, ref):
                if ref != "baseline:Oakview CSD Room 1":
                    raise LookupError(ref)
                return {"text": "# version: ce9\n"
                                "xConfiguration Audio DefaultVolume: 75\n"}
        lookup = _baseline_lookup(SimpleNamespace(codec_history=History()))
        self.assertEqual(lookup("Oakview CSD Room 1"),
                         {"Audio DefaultVolume": "75"})
        self.assertIsNone(lookup("No Baseline Room"))


class ReadCodecTests(unittest.TestCase):
    def test_locations_are_limited_to_status_and_configuration(self):
        self.assertEqual(parse_location("/status/HttpFeedback/1"),
                         "/Status/HttpFeedback/1")
        self.assertEqual(parse_location("Configuration"), "/Configuration")
        for bad in ("", None, "/Command/SystemUnit/Boot", "/web/logs",
                    "/Status/../Command", "/Status?x=1", "/Status/Http Feedback",
                    "/Status/a&b", "/putxml", "/Status/" + "/A" * 20):
            with self.subTest(bad=bad), self.assertRaises(PathError):
                parse_location(bad)

    def test_read_flattens_to_the_codecs_own_lines(self):
        class Codec:
            def get(self, device, path):
                self.path = path
                return (b'<Status product="Cisco Codec" version="ce9">'
                        b'<HttpFeedback item="1"><URL>https://tms/x</URL>'
                        b'<Status>Failed</Status></HttpFeedback></Status>',
                        "https", 12)
        codec = Codec()
        result = read_codec(codec, device("CE"), "/Status/HttpFeedback")
        self.assertEqual(codec.path, "/getxml?location=/Status/HttpFeedback")
        self.assertEqual(result["lines"], [
            "xStatus HttpFeedback 1 Status: Failed",
            "xStatus HttpFeedback 1 URL: https://tms/x"])
        self.assertNotIn("xml", result)
        raw = read_codec(codec, device("CE"), "/Status/HttpFeedback", raw=True)
        self.assertIn("<URL>", raw["xml"])
        self.assertFalse(raw["xml_truncated"])

        config = read_codec(SimpleNamespace(get=lambda d, p: (
            CE_XML.encode(), "http", 3)), device("CE"), "/Configuration")
        self.assertIn("xConfiguration HttpFeedback TlsVerify: On",
                      config["lines"])

    def test_an_empty_answer_is_not_called_a_missing_location(self):
        # An idle codec has nothing under /Status/Call. Either empty
        # document reads as "nothing there", with no nameless line.
        for body in (b'<Status product="Cisco Codec" version="ce9"/>',
                     b'<EmptyResult product="Cisco Codec" version="ce9"/>'):
            with self.subTest(body=body):
                result = read_codec(SimpleNamespace(get=lambda d, p, b=body: (
                    b, "https", 1)), device("CE"), "/Status/Call")
                self.assertEqual(result["lines"], [])
                self.assertIn("nothing is there right now", result["note"])
                self.assertNotIn("may not exist", result["note"])

    def test_a_document_with_content_carries_no_note(self):
        result = read_codec(SimpleNamespace(get=lambda d, p: (
            b'<Status><Call item="3"><Status>Connected</Status></Call>'
            b'</Status>', "https", 1)), device("CE"), "/Status/Call")
        self.assertEqual(result["lines"], ["xStatus Call 3 Status: Connected"])
        self.assertNotIn("note", result)

    def test_an_error_document_is_noted_and_garbage_returned_raw(self):
        result = read_codec(SimpleNamespace(get=lambda d, p: (
            b"<XPathError><Reason>No match</Reason></XPathError>", "https", 1)),
            device("CE"), "/Status/Nope")
        self.assertIn("may not exist", result["note"])
        result = read_codec(SimpleNamespace(get=lambda d, p: (
            b"not xml", "https", 1)), device("CE"), "/Status")
        self.assertIsNone(result["lines"])
        self.assertEqual(result["xml"], "not xml")


class SnapshotFileTests(unittest.TestCase):
    def test_a_capture_row_carries_its_baseline_file(self):
        settings = "".join(f"<S{i}>v</S{i}>" for i in range(220))
        body = (f'<Configuration product="Codec" version="1">{settings}'
                f'</Configuration>').encode()

        class Codec:
            def get(self, device, path):
                return body, "https", 1

        row = capture_configurations([device("Pinecrest DL Room 1")], Codec,
                                     workers=1)[0]
        snap = row["snapshot_file"]
        self.assertEqual(snap["path"], "codec_configs/pinecrest_dl_room_1.txt")
        self.assertTrue(snap["text"].startswith("# Pinecrest DL Room 1\n"))
        self.assertIn("xConfiguration S0: v\n", snap["text"])


class CodecConfigWebTests(WebTestCase):
    logged_in = False

    def devices(self):
        return [room("CE", "10.0.0.1"), room("TC", "10.0.0.2")]

    def setUp(self):
        super().setUp()
        self.headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}

    def post(self, path, body):
        return self.client.post(path, json=body, headers=self.headers)

    def test_prepare_validates_before_starting_a_job(self):
        cases = (
            ({"settings": {"HttpFeedback TlsVerify": "Off"}}, "rooms is required"),
            ({"rooms": [], "settings": {"HttpFeedback TlsVerify": "Off"}},
             "rooms is required"),
            ({"rooms": ["Nope"], "settings": {"HttpFeedback TlsVerify": "Off"}},
             "Unknown codec room"),
            ({"rooms": ["CE"]}, "no settings"),
            ({"rooms": ["CE"], "settings": {"SIP ListenPort": "On"}},
             "allow_risky"),
            ({"rooms": ["CE"], "settings": {"Bad<": "x"}}, "not a setting name"),
            ({"rooms": ["CE"], "settings": {"HttpFeedback TlsVerify": "Off"},
              "allow_risky": "yes"}, "true or false"),
        )
        for body, message in cases:
            with self.subTest(body=body):
                with patch.object(self.service.agent_jobs, "start") as start:
                    response = self.post("/api/agent/codec/config/prepare", body)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.get_json()["description"])
                start.assert_not_called()

    def test_prepare_and_apply_start_jobs(self):
        with patch.object(self.service.agent_jobs, "start",
                          return_value={"id": "job"}) as start, \
             patch("sentinel.codec_settings.prepare_codec_config",
                   return_value={"kind": "codec_config"}) as prepare:
            response = self.post("/api/agent/codec/config/prepare", {
                "rooms": ["TC", "CE"],
                "settings": {"Conference AutoAnswer Mode": "On"},
                "room_settings": {"CE": {"HttpFeedback TlsVerify": "Off"}}})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(start.call_args.args[0], "codec_config_prepare")
            start.call_args.args[1]()
        _client, devices, wanted = prepare.call_args.args
        self.assertEqual([d.name for d in devices], ["TC", "CE"])
        self.assertEqual(wanted["CE"], {"Conference AutoAnswer Mode": "On",
                                        "HttpFeedback TlsVerify": "Off"})

        plan = {"kind": "codec_config", "rows": [],
                "room_settings": {"CE": {"SIP ListenPort": "On"}}}
        with patch.object(self.service.agent_jobs, "start") as start:
            refused = self.post("/api/agent/codec/config/apply", {"plan": plan})
            self.assertEqual(refused.status_code, 400)
            self.assertIn("allow_risky", refused.get_json()["description"])
            for bad in ({}, {"plan": []}, {"plan": {"kind": "reboot"}}):
                self.assertEqual(self.post("/api/agent/codec/config/apply",
                                           bad).status_code, 400)
            start.assert_not_called()
        with patch.object(self.service.agent_jobs, "start",
                          return_value={"id": "job"}) as start, \
             patch("sentinel.codec_settings.apply_codec_config") as apply:
            response = self.post("/api/agent/codec/config/apply", {
                "plan": plan, "allow_risky": True, "skip_in_call": True})
            self.assertEqual(response.status_code, 202)
            start.call_args.args[1]()
        self.assertEqual(apply.call_args.kwargs["allow_risky"], True)
        self.assertEqual(apply.call_args.kwargs["skip_in_call"], True)

    def test_read_codec_is_a_bearer_read_limited_to_status_and_configuration(self):
        def get(device, path):
            return (b"<Status><SIP><Registration item=\"1\"><Status>Registered"
                    b"</Status></Registration></SIP></Status>", "https", 4)
        with patch.object(self.service.client, "get", side_effect=get) as call:
            ok = self.client.get("/api/agent/codec/read", headers=self.headers,
                                 query_string={"room": "CE",
                                               "location": "/Status/SIP"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.get_json()["lines"],
                             ["xStatus SIP Registration 1 Status: Registered"])
            self.assertEqual(call.call_args.args[1],
                             "/getxml?location=/Status/SIP")
            refused = self.client.get(
                "/api/agent/codec/read", headers=self.headers,
                query_string={"room": "CE", "location": "/Command/Dial"})
            self.assertEqual(refused.status_code, 400)
            missing = self.client.get(
                "/api/agent/codec/read", headers=self.headers,
                query_string={"room": "Nope", "location": "/Status"})
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(call.call_count, 1)
        with patch.object(self.service.client, "get",
                          side_effect=OSError("timed out")):
            down = self.client.get("/api/agent/codec/read", headers=self.headers,
                                   query_string={"room": "CE",
                                                 "location": "/Status"})
        self.assertEqual(down.status_code, 502)
        self.assertIn("timed out", down.get_json()["description"])


class MCPRegistrationTests(unittest.TestCase):
    def test_tools_are_registered_and_dispatch(self):
        for name in ("prepare_codec_config", "apply_codec_config", "read_codec"):
            self.assertIn(name, TOOL_SPECS)
        self.assertEqual(TOOL_SPECS["prepare_codec_config"]["required"], ["rooms"])
        self.assertEqual(TOOL_SPECS["apply_codec_config"]["required"], ["plan"])
        self.assertEqual(TOOL_SPECS["read_codec"]["required"],
                         ["room", "location"])
        calls = []

        class API:
            def request(self, method, path, body=None, query=None, **_kw):
                calls.append((method, path, body, query))
                return {}

        server = MCPServer(API())
        server.call_tool("prepare_codec_config", {
            "rooms": ["CE"], "settings": {"HttpFeedback TlsVerify": "Off"}})
        server.call_tool("apply_codec_config", {"plan": {"kind": "codec_config"},
                                                "skip_in_call": True})
        server.call_tool("read_codec", {"room": "Pinecrest DL Room 1",
                                        "location": "/Status/HttpFeedback"})
        self.assertEqual([c[:2] for c in calls], [
            ("POST", "/api/agent/codec/config/prepare"),
            ("POST", "/api/agent/codec/config/apply"),
            ("GET", "/api/agent/codec/read")])
        self.assertEqual(calls[1][2]["skip_in_call"], True)
        self.assertEqual(calls[2][3], {"room": "Pinecrest DL Room 1",
                                       "location": "/Status/HttpFeedback",
                                       "raw": None})
