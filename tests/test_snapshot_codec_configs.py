"""Codec configuration snapshots: the flattening that makes diffs readable.

The whole value of the snapshot is that `git diff` names a changed setting
exactly. That depends on two properties tested here: a setting's line does
not move when the codec reorders its XML, and item indices stay attached to
the settings they identify. A snapshot that reshuffles on every read is
worse than none -- the real change hides in a hundred lines of noise.
"""

import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sentinel import codec_config as snap


SAMPLE = """<?xml version="1.0"?>
<Configuration product="Cisco Codec" version="ce9.15.3.22" apiVersion="4">
  <Audio>
    <DefaultVolume valueSpaceRef="/Valuespace/INT_0_100">85</DefaultVolume>
    <Input>
      <Microphone item="2" maxOccurrence="8">
        <Level valueSpaceRef="/Valuespace/INT_0_70">20</Level>
      </Microphone>
      <Microphone item="10" maxOccurrence="8">
        <Level valueSpaceRef="/Valuespace/INT_0_70">14</Level>
      </Microphone>
      <Microphone item="1" maxOccurrence="8">
        <Level valueSpaceRef="/Valuespace/INT_0_70">20</Level>
      </Microphone>
    </Input>
  </Audio>
  <SIP>
    <URI valueSpaceRef="/Valuespace/STR_0_255">18100@example.org</URI>
    <Authentication>
      <Password valueSpaceRef="/Valuespace/PASSWORD_0_50">***</Password>
      <UserName valueSpaceRef="/Valuespace/STR_0_128"></UserName>
    </Authentication>
  </SIP>
</Configuration>
"""


class FlattenTest(unittest.TestCase):
    def lines(self, xml=SAMPLE):
        return snap.flatten(ET.fromstring(xml))

    def test_emits_replayable_xconfiguration_syntax(self):
        # The point of this format: a diff line can be pasted back into the
        # codec to undo the change it describes.
        self.assertIn("xConfiguration Audio DefaultVolume: 85", self.lines())

    def test_item_index_is_part_of_the_path(self):
        lines = self.lines()
        self.assertIn("xConfiguration Audio Input Microphone 2 Level: 20", lines)
        self.assertIn("xConfiguration Audio Input Microphone 10 Level: 14", lines)

    def test_item_indices_sort_numerically(self):
        # Lexical sort would put Microphone 10 between 1 and 2, so adding an
        # eleventh microphone would shift unrelated lines in the diff.
        mics = [ln for ln in self.lines() if "Microphone" in ln]
        order = [ln.split()[4] for ln in mics]
        self.assertEqual(order, ["1", "2", "10"])

    def test_ordering_is_independent_of_document_order(self):
        shuffled = SAMPLE.replace(
            '  <SIP>\n', '').replace('  </SIP>\n', '')
        # Reordering whole branches must not reorder the surviving lines.
        full = [ln for ln in self.lines() if ln.startswith("xConfiguration Audio")]
        partial = [ln for ln in snap.flatten(ET.fromstring(
            SAMPLE.replace("<SIP>", "<Zzz>").replace("</SIP>", "</Zzz>")))
            if ln.startswith("xConfiguration Audio")]
        self.assertEqual(full, partial)
        self.assertTrue(shuffled)

    def test_schema_noise_is_dropped(self):
        joined = "\n".join(self.lines())
        self.assertNotIn("valueSpaceRef", joined)
        self.assertNotIn("maxOccurrence", joined)

    def test_empty_values_are_kept_as_empty(self):
        # An empty setting is a fact about the codec -- dropping the line
        # would make "username was cleared" invisible in the diff.
        self.assertIn("xConfiguration SIP Authentication UserName: ", self.lines())

    def test_masked_password_is_recorded_as_the_codec_returned_it(self):
        self.assertIn("xConfiguration SIP Authentication Password: ***", self.lines())

    def test_repeated_flattening_is_stable(self):
        self.assertEqual(self.lines(), self.lines())


class RenderTest(unittest.TestCase):
    class Dev:
        name = "Brookside DL Room"
        ip = "198.51.100.103"

    def test_header_carries_no_timestamp(self):
        # A captured-at header would make all 53 files diff on every run.
        root = ET.fromstring(SAMPLE)
        body = snap.render(self.Dev(), root, snap.flatten(root))
        header = [ln for ln in body.splitlines() if ln.startswith("#")]
        self.assertTrue(any("ce9.15.3.22" in ln for ln in header))
        for ln in header:
            self.assertNotRegex(ln, r"\d{4}-\d{2}-\d{2}")

    def test_render_is_byte_stable_across_calls(self):
        root = ET.fromstring(SAMPLE)
        first = snap.render(self.Dev(), root, snap.flatten(root))
        second = snap.render(self.Dev(), ET.fromstring(SAMPLE),
                             snap.flatten(ET.fromstring(SAMPLE)))
        self.assertEqual(first, second)


class SlugTest(unittest.TestCase):
    def test_room_names_become_stable_filenames(self):
        self.assertEqual(snap.slug("Brookside DL Room"), "brookside_dl_room")
        self.assertEqual(snap.slug("Woodview Room 1"),
                         "woodview_room_1")
        self.assertEqual(snap.slug("MORLEY VTC CART"), "morley_vtc_cart")

    def test_slug_never_empty(self):
        self.assertEqual(snap.slug("!!!"), "unnamed")


class FetchGuardTest(unittest.TestCase):
    class NoIpDev:
        name = "Orchardview DL Cart"
        ip = ""

    def test_device_without_an_ip_is_not_dialled(self):
        # Two real entries in sentinel_config.json are monitor:false with no
        # address; contacting them would only pad the error list.
        def explode():
            raise AssertionError("should not construct a client")

        dev, body, error, serial = snap.fetch_one(self.NoIpDev(), explode)
        self.assertIsNone(body)
        self.assertIn("no ip", error)
        self.assertIsNone(serial, "no device means no serial to report")


class SnapshotServiceTest(unittest.TestCase):
    def setUp(self):
        self.good = SimpleNamespace(
            name="Brookside DL Room", ip="198.51.100.103", school="Brookside")
        self.no_ip = SimpleNamespace(
            name="Orchardview DL Cart", ip="", school="Orchardview")

    @staticmethod
    def client_factory(body=SAMPLE.encode(), serial="FDO1234"):  # noqa: B008 -- bytes are immutable
        class Client:
            def get(self, _device, path):
                if path == snap.CODEC_SERIAL_PATH:
                    serial_xml = (
                        f"<Module><SerialNumber>{serial}</SerialNumber></Module>"
                    ).encode()
                    return serial_xml, "https", 2
                return body, "https", 4
        return Client

    def test_snapshot_run_writes_stable_file_xml_and_manifest(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(snap, "MIN_PLAUSIBLE_SETTINGS", 1):
            out_dir = Path(td)
            stale = out_dir / "orchardview_dl_cart.txt"
            stale.write_text("last good snapshot\n", encoding="utf-8")

            result = snap.snapshot_devices(
                [self.no_ip, self.good], out_dir, self.client_factory(),
                workers=2, keep_xml=True)

            self.assertEqual(result.changed, ["Brookside DL Room"])
            self.assertEqual(result.unchanged, [])
            self.assertEqual(result.kept[0][0], "Orchardview DL Cart")
            self.assertEqual(stale.read_text(encoding="utf-8"),
                             "last good snapshot\n")
            body = (out_dir / "brookside_dl_room.txt").read_text(encoding="utf-8")
            self.assertIn("# serial: FDO1234", body)
            self.assertIn("xConfiguration Audio DefaultVolume: 85", body)
            self.assertTrue((out_dir / "brookside_dl_room.xml").exists())

            manifest = json.loads(result.manifest_path.read_text())
            self.assertTrue(manifest["devices"]["Brookside DL Room"]["reachable"])
            self.assertFalse(manifest["devices"]["Orchardview DL Cart"]["reachable"])
            self.assertEqual(manifest["meta"]["runs"][-1]["changed"], 1)

            second = snap.snapshot_devices(
                [self.good], out_dir, self.client_factory(), workers=1)
            self.assertEqual(second.changed, [])
            self.assertEqual(second.unchanged, ["Brookside DL Room"])

    def test_dry_run_returns_plan_without_writing_files(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(snap, "MIN_PLAUSIBLE_SETTINGS", 1):
            out_dir = Path(td) / "snapshots"
            result = snap.snapshot_devices(
                [self.good], out_dir, self.client_factory(), dry_run=True)

            self.assertEqual(result.changed, ["Brookside DL Room"])
            self.assertTrue(out_dir.exists(), "preserve the CLI's mkdir behavior")
            self.assertFalse((out_dir / "brookside_dl_room.txt").exists())
            self.assertFalse(result.manifest_path.exists())

    def test_unparseable_and_short_documents_never_replace_prior_data(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            target = out_dir / "brookside_dl_room.txt"
            target.write_text("last good snapshot\n", encoding="utf-8")

            malformed = snap.snapshot_devices(
                [self.good], out_dir,
                self.client_factory(body=b"<Configuration>"))
            self.assertEqual(malformed.unparseable[0][0], "Brookside DL Room")
            self.assertEqual(target.read_text(), "last good snapshot\n")

            short = snap.snapshot_devices(
                [self.good], out_dir, self.client_factory())
            self.assertIn("implausibly short", short.kept[0][1])
            self.assertEqual(target.read_text(), "last good snapshot\n")

    def test_probe_returns_structured_results(self):
        results = snap.probe_devices(
            [self.good], self.client_factory(), workers=1)
        self.assertEqual(results[0]["name"], "Brookside DL Room")
        self.assertTrue(results[0]["config"]["ok"])
        self.assertTrue(results[0]["status"]["ok"])

    def test_read_failures_are_structured_and_serial_is_best_effort(self):
        class Refused(RuntimeError):
            code = 400

        class BrokenClient:
            def get(self, _device, _path):
                raise Refused("configuration disabled")

        _device, body, error, serial = snap.fetch_one(self.good, BrokenClient)
        self.assertIsNone(body)
        self.assertEqual(error,
                         "Refused (HTTP 400): configuration disabled")
        self.assertIsNone(serial)
        probe = snap.probe_devices([self.good], BrokenClient, workers=1)[0]
        self.assertFalse(probe["config"]["ok"])
        self.assertEqual(probe["status"]["code"], 400)

        class NoSerialClient:
            def get(self, _device, path):
                if path == snap.CODEC_SERIAL_PATH:
                    raise TimeoutError("serial timed out")
                return SAMPLE.encode(), "https", 4

        _device, body, error, serial = snap.fetch_one(
            self.good, NoSerialClient)
        self.assertEqual(body, SAMPLE.encode())
        self.assertIsNone(error)
        self.assertIsNone(serial)

    def test_parallel_drift_pass_returns_package_results(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(snap, "MIN_PLAUSIBLE_SETTINGS", 1):
            out_dir = Path(td)
            root = ET.fromstring(SAMPLE)
            (out_dir / "brookside_dl_room.txt").write_text(
                snap.render(self.good, root, snap.flatten(root), serial="FDO1234"),
                encoding="utf-8")

            results = snap.check_drift_devices(
                [self.good], out_dir, self.client_factory(), workers=1)

            self.assertEqual(len(results), 1)
            self.assertFalse(results[0].drifted)
            self.assertFalse(results[0].unread)

    def test_fetch_all_reads_the_path_from_every_device_in_order(self):
        asked = []

        class Client:
            def get(self, device, path):
                asked.append((device.name, path))
                return f"{device.name}:{path}".encode(), "https", 1

        devices = [self.good, self.no_ip,
                   SimpleNamespace(name="Cedarwood DL Room", ip="10.0.0.2")]
        fetched = snap.fetch_all(devices, "/getxml?location=/Status", Client,
                                 workers=2)
        self.assertEqual([row[0].name for row in fetched],
                         ["Brookside DL Room", "Orchardview DL Cart", "Cedarwood DL Room"])
        self.assertEqual(fetched[0][1], b"Brookside DL Room:/getxml?location=/Status")
        self.assertEqual(fetched[1][2], snap.NO_IP)
        self.assertNotIn("Orchardview DL Cart", {name for name, _ in asked})

    def test_manifest_keeps_only_twenty_run_records(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "manifest.json"
            manifest = {"meta": {"runs": list(range(25))}}
            snap.save_manifest(path, manifest, 25)
            stored = json.loads(path.read_text())
            self.assertEqual(stored["meta"]["runs"], list(range(6, 26)))


if __name__ == "__main__":
    unittest.main()
