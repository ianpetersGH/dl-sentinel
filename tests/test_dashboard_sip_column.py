"""Tests for Issue #306: Dashboard codec SIP address column between IP and Status.

Covers:
- Presence and position of 'SIP Address' column in dashboard table between IP and Status
- Sourcing from codec configuration (live /Status parse, snapshot fallback)
- Surfacing drift where codec SIP address differs from Sentinel's stored/configured sip_uri
- Graceful handling of unreachable/offline devices and non-codec devices (no crash, blank/None)
"""

import os
import re
import tempfile
import unittest
from pathlib import Path

from sentinel.codec import CodecClient
from sentinel.codec_config import read_snapshot_sip
from sentinel.config import DeviceConfig
from sentinel.constants import STATUS_DOWN
from sentinel.db import DB
from sentinel.status import PollResult

from fixtures import make_config, make_service


STATUS_XML_WITH_SIP = b"""<?xml version="1.0"?>
<Status product="Cisco Codec">
  <SystemUnit>
    <ProductId>Cisco Webex Room Kit Plus</ProductId>
    <Software><Version>ce9.15.3</Version></Software>
    <Uptime>123456</Uptime>
  </SystemUnit>
  <SIP>
    <Proxy item="1"><Status>Active</Status></Proxy>
    <Registration item="1">
      <Status>Registered</Status>
      <URI>codec_real_sip@example.org</URI>
    </Registration>
  </SIP>
</Status>
"""

STATUS_XML_UNREGISTERED = b"""<?xml version="1.0"?>
<Status product="Cisco Codec">
  <SystemUnit>
    <ProductId>Cisco Webex Room Kit Plus</ProductId>
    <Software><Version>ce9.15.3</Version></Software>
  </SystemUnit>
  <SIP>
    <Registration item="1"><Status>Failed</Status></Registration>
  </SIP>
</Status>
"""


class DashboardMarkupTests(unittest.TestCase):
    """Verify the dashboard HTML table structure and JS sorting/rendering."""

    def setUp(self):
        # The markup and the page module that renders into it.
        sentinel = Path(__file__).resolve().parent.parent / "sentinel"
        self.html = ((sentinel / "templates" / "dashboard.html").read_text(encoding="utf-8")
                     + (sentinel / "static" / "js" / "pages" / "dashboard.js")
                     .read_text(encoding="utf-8"))

    def test_sip_address_header_positioned_between_ip_and_status(self):
        # Header must have IP, then SIP Address, then Status in order
        ip_pos = self.html.find('data-sort="ip"')
        sip_pos = self.html.find('data-sort="sip"')
        status_pos = self.html.find('data-sort="status"')

        self.assertNotEqual(ip_pos, -1, "IP header missing")
        self.assertNotEqual(sip_pos, -1, "SIP header missing")
        self.assertNotEqual(status_pos, -1, "Status header missing")

        self.assertLess(ip_pos, sip_pos, "IP header must precede SIP Address header")
        self.assertLess(sip_pos, status_pos, "SIP Address header must precede Status header")

        # Verify the header text
        th_match = re.search(r'<th\s+data-sort="sip">([^<]+)<', self.html)
        self.assertIsNotNone(th_match)
        self.assertEqual(th_match.group(1).strip(), "SIP Address")

    def test_sort_getter_includes_sip(self):
        self.assertIn("sip: d => d.sip_address", self.html)

    def test_render_generates_seven_cells_with_sip_at_index_four(self):
        # 7 cells created per row
        self.assertIn("for (let i = 0; i < 7; i++)", self.html)
        # Cell 4 has class 'sip'
        self.assertIn('if (i === 4) {\n          td.className = "sip";\n        }', self.html)
        # cells array includes d.sip_address between IP and statusText
        self.assertIn("d.ip, d.sip_address || \"\", statusText(d)", self.html)

    def test_filter_needle_searches_sip_address(self):
        self.assertIn("d.sip_address && d.sip_address.toLowerCase().includes(needle)", self.html)


def write_snapshot(test, name, sip_uri):
    """A codec_configs directory, in a temporary directory the test removes,
    holding one snapshot for `name` that records `sip_uri`."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    configs = Path(tmp.name) / "codec_configs"
    configs.mkdir()
    (configs / f"{name.lower().replace(' ', '_')}.txt").write_text(
        f"# {name}\nxConfiguration SIP URI: {sip_uri}\n", encoding="utf-8")
    return str(configs)


class CodecParsingAndReadTests(unittest.TestCase):
    """Verify live codec parsing and reading of SIP address."""

    def test_parse_status_extracts_sip_uri(self):
        parsed = CodecClient.parse_status(STATUS_XML_WITH_SIP)
        self.assertEqual(parsed["sip_uri"], "codec_real_sip@example.org")

    def test_parse_status_without_uri_returns_none(self):
        parsed = CodecClient.parse_status(STATUS_XML_UNREGISTERED)
        self.assertIsNone(parsed["sip_uri"])

    def test_read_snapshot_sip(self):
        configs = write_snapshot(self, "Brookside DL Room", "18100@example.org")
        sip = read_snapshot_sip("Brookside DL Room", configs)
        self.assertEqual(sip, "18100@example.org")

        # Unknown device returns None
        self.assertIsNone(read_snapshot_sip("Unknown Nonexistent Room",
                                            configs))


class ServiceSipAddressDriftAndOfflineTests(unittest.TestCase):
    """Verify SentinelService properly surfaces codec SIP address, handles drift and offline gracefully."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_base_row_loads_snapshot_when_available(self):
        configs = write_snapshot(self, "Brookside DL Room", "18100@example.org")
        cwd = os.getcwd()
        os.chdir(Path(configs).parent)
        self.addCleanup(os.chdir, cwd)
        config = make_config(devices=[
            DeviceConfig(name="Brookside DL Room", school="Brookside", ip="198.51.100.101",
                         sip_uri="stored_different_sip@example.org"),
        ])
        service = make_service(config, self.db)
        snap = service.snapshot()
        device_row = snap["devices"][0]

        # sip_address is read from snapshot (18100@example.org), NOT Sentinel's stored sip_uri
        self.assertEqual(device_row["sip_address"], "18100@example.org")
        self.assertEqual(device_row["sip_uri"], "stored_different_sip@example.org")

    def test_base_row_unreachable_and_no_snapshot_is_none(self):
        config = make_config(devices=[
            DeviceConfig(name="Nonexistent Codec Room", school="Nowhere", ip="10.0.0.99"),
        ])
        service = make_service(config, self.db)
        snap = service.snapshot()
        device_row = snap["devices"][0]

        # No snapshot and not yet polled -> None (graceful, no crash)
        self.assertIsNone(device_row["sip_address"])

    def test_generic_device_has_no_sip_address(self):
        config = make_config(devices=[
            DeviceConfig(name="Ping Check Switch", school="District", ip="10.0.0.254", type="generic"),
        ])
        service = make_service(config, self.db)
        snap = service.snapshot()
        device_row = snap["devices"][0]
        self.assertIsNone(device_row["sip_address"])

    def test_live_poll_updates_sip_address_and_reveals_drift(self):
        dev = DeviceConfig(name="Drifted Room", school="Test", ip="10.0.0.50",
                           sip_uri="sentinel_thinks_1000@example.org")
        config = make_config(devices=[dev])
        service = make_service(config, self.db)

        # Before poll: sip_address is None
        row_before = service.snapshot()["devices"][0]
        self.assertIsNone(row_before["sip_address"])
        self.assertEqual(row_before["sip_uri"], "sentinel_thinks_1000@example.org")

        # Live poll reports different real address from codec
        parsed = CodecClient.parse_status(STATUS_XML_WITH_SIP)
        result = PollResult(device=dev, reachable=True, latency_ms=25, parsed=parsed)
        service.process_result(result)

        # After poll: sip_address reflects real codec value, revealing drift
        row_after = service.snapshot()["devices"][0]
        self.assertEqual(row_after["sip_address"], "codec_real_sip@example.org")
        self.assertEqual(row_after["sip_uri"], "sentinel_thinks_1000@example.org")

    def test_offline_device_poll_handles_gracefully(self):
        dev = DeviceConfig(name="Offline Room", school="Test", ip="10.0.0.51",
                           sip_uri="offline@example.org")
        config = make_config(devices=[dev])
        service = make_service(config, self.db)

        # Poll fails (offline / unreachable)
        result = PollResult(device=dev, reachable=False, error="TimeoutError: timed out")
        service.process_result(result)

        snap = service.snapshot()
        row = snap["devices"][0]
        self.assertEqual(row["status"], STATUS_DOWN)
        self.assertIsNone(row["sip_address"])  # graceful, not a crash

    def test_offline_poll_preserves_previously_seen_sip_address(self):
        dev = DeviceConfig(name="Intermittent Room", school="Test", ip="10.0.0.52")
        config = make_config(devices=[dev])
        service = make_service(config, self.db)

        # 1st cycle: successful poll
        parsed = CodecClient.parse_status(STATUS_XML_WITH_SIP)
        service.process_result(PollResult(device=dev, reachable=True, parsed=parsed))
        self.assertEqual(service.snapshot()["devices"][0]["sip_address"], "codec_real_sip@example.org")

        # 2nd cycle: offline
        service.process_result(PollResult(device=dev, reachable=False, error="Timeout"))
        # Preserves last known live reading rather than crashing
        self.assertEqual(service.snapshot()["devices"][0]["sip_address"], "codec_real_sip@example.org")


if __name__ == "__main__":
    unittest.main()
