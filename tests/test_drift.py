"""Config drift detection (#131): live codec settings versus the committed
snapshot, and the one-alert-per-room bookkeeping over the top of it.

The three acceptance criteria from the issue are the three things that must
not regress: a hand-changed setting alerts and names the exact lines, an
unreachable codec does not, and committing a new snapshot silences it.
"""

import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from sentinel import drift
from sentinel.alerter import Alerter
from sentinel.codec_config import read_settings, slug
from sentinel.config import DeviceConfig
from sentinel.db import DB

from fixtures import FLEET_POLICY, make_config

ROOT = Path(__file__).resolve().parent.parent


def compare(name, live, committed, policy=FLEET_POLICY):
    return drift.compare(name, live, committed, policy)

BASELINE = """\
# Brookside DL Room
# ip: 198.51.100.103
# product: Cisco Codec
# version: ce9.15.3.22
#
# Captured read-only from /getxml?location=/Configuration by
# tools/snapshot_codec_configs.py.

xConfiguration Audio DefaultVolume: 85
xConfiguration Conference AutoAnswer Mode: On
xConfiguration SIP URI: 18100@example.org
xConfiguration SystemUnit Software Version: ce9.15.3.22
"""

BASELINE_TC7 = """\
# Midland DL Room
# ip: 198.51.100.112
# product: Cisco Codec
# version: TC7.3.16.4943927
#

xConfiguration Audio 1 Input 1 HDMI 1 Mode 1: On
xConfiguration SystemUnit 1 Name 1: MIDLAND DL ROOM
"""

LIVE = [
    "xConfiguration Audio DefaultVolume: 85",
    "xConfiguration Conference AutoAnswer Mode: On",
    "xConfiguration SIP URI: 18100@example.org",
    "xConfiguration SystemUnit Software Version: ce9.15.3.22",
]


def live_with(**changes):
    """The baseline settings with some values replaced by hand — a
    technician at the codec's own web UI, which is the whole scenario."""
    out = []
    for line in LIVE:
        path = line.split(": ", 1)[0][len("xConfiguration "):]
        out.append(f"xConfiguration {path}: {changes[path]}"
                   if path in changes else line)
    return out


class CompareTests(unittest.TestCase):
    def test_identical_settings_are_not_drift(self):
        result = compare("Brookside DL Room", LIVE, BASELINE)
        self.assertFalse(result.drifted)
        self.assertIsNone(result.unread)
        self.assertEqual(result.changed, [])

    def test_a_changed_value_names_the_setting_and_both_values(self):
        result = compare("Brookside DL Room",
                               live_with(**{"Conference AutoAnswer Mode": "Off"}),
                               BASELINE)
        self.assertTrue(result.drifted)
        self.assertEqual(result.changed,
                         [("Conference AutoAnswer Mode", "On", "Off")])
        self.assertIn("Conference AutoAnswer Mode: On -> Off", result.message())

    def test_an_hdmi_audio_input_mode_that_moves_on_its_own_is_not_drift(self):
        """#232: these track call activity, not configuration intent. One room
        can read On, then Off, then On again in a day with nothing done to
        it, and two rooms' committed snapshots can hold opposite values
        purely by capture timing. A tripwire
        that fires on its own stops being read."""
        for path in ("Audio 1 Input 1 HDMI 1 Mode 1",   # TC7 shape
                     "Audio Input HDMI 2 Mode"):        # CE shape
            with self.subTest(path=path):
                baseline = BASELINE + f"xConfiguration {path}: On\n"
                live = LIVE + [f"xConfiguration {path}: Off"]
                result = compare("Brookside DL Room", live, baseline)
                self.assertFalse(result.drifted)
                self.assertEqual(result.changed, [])

    def test_a_volatile_setting_appearing_or_vanishing_is_also_ignored(self):
        # Firmware families name it differently, so an upgrade can add or drop
        # the path entirely. That is not drift either.
        baseline = BASELINE + "xConfiguration Audio Input HDMI 1 Mode: On\n"
        result = compare("Brookside DL Room", LIVE, baseline)
        self.assertFalse(result.drifted)
        self.assertEqual(result.removed, [])

        live = LIVE + ["xConfiguration Audio Input HDMI 1 Mode: On"]
        result = compare("Brookside DL Room", live, BASELINE)
        self.assertFalse(result.drifted)
        self.assertEqual(result.added, [])

    def test_the_exclusion_does_not_swallow_neighbouring_settings(self):
        """The blast radius has to stay tiny — every entry is a setting drift
        can no longer catch. A disabled room microphone (#232, Willowview Valley
        High School) and a camera-control mode must still report."""
        for path in ("Audio Input Microphone 1 Mode",
                     "Audio Output HDMI 1 Mode",
                     "Audio 1 Input 1 HDMI 1 Level 1",
                     "Video 1 Input 1 Connector 1 CameraControl 1 Mode 1"):
            with self.subTest(path=path):
                baseline = BASELINE + f"xConfiguration {path}: On\n"
                live = LIVE + [f"xConfiguration {path}: Off"]
                result = compare("Brookside DL Room", live, baseline)
                self.assertTrue(result.drifted, f"{path} must still be drift")
                self.assertEqual(result.changed, [(path, "On", "Off")])

    def test_no_committed_snapshot_is_unread_not_drift(self):
        """A room whose baseline was never captured has nothing to have
        drifted from."""
        result = compare("Brookside DL Room", LIVE, None)
        self.assertFalse(result.drifted)
        self.assertIn("no committed snapshot", result.unread)

    def test_settings_appearing_and_vanishing_are_not_drift(self):
        """What a firmware upgrade does. Alerting on it would make every
        upgrade a fleet-wide siren for something nobody did."""
        result = compare(
            "Brookside DL Room",
            [line for line in LIVE if "Audio DefaultVolume" not in line]
            + ["xConfiguration Video Output Connector 3 Resolution: Auto"],
            BASELINE)
        self.assertFalse(result.drifted)
        self.assertEqual(len(result.added), 1)
        self.assertEqual(len(result.removed), 1)

    def test_a_firmware_change_is_reported_alongside_real_drift(self):
        # The live version arrives in the `# version:` header read_settings
        # prepends, not as a setting — the old `SystemUnit Software Version`
        # path exists on neither firmware family, so this never fired (#244).
        result = compare(
            "Brookside DL Room",
            ["# version: ce11.5.1.8"] + live_with(**{"Audio DefaultVolume": "30"}),
            BASELINE)
        self.assertTrue(result.drifted)
        self.assertEqual(result.firmware_change, "ce9.15.3.22 -> ce11.5.1.8")
        self.assertIn("firmware changed", result.message())
        self.assertIsNone(result.device_change,
                          "an upgrade within a family is not a swap")

    def test_a_swapped_codec_is_reported_not_called_clean(self):
        """#244: Midland's codec was physically replaced — TC7 C-40 out, CE9
        Codec Plus in — and drift reported `ok` throughout. A swap replaces
        the whole setting tree, so it registers as added/removed with zero
        *changed* values, and `drifted` counts only changed values."""
        live = ["# version: ce9.15.3.22.8ebef840687",
                "xConfiguration Audio Input HDMI 1 Mode: On",
                "xConfiguration SystemUnit Name: Midland DL Room"]
        result = compare("Midland DL Room", live, BASELINE_TC7)
        self.assertEqual(result.changed, [], "nothing was edited")
        self.assertFalse(result.drifted, "a swap is not drift")
        self.assertEqual(result.device_change,
                         "TC7.3.16.4943927 -> ce9.15.3.22.8ebef840687")
        self.assertTrue(result.reportable, "but it must still be reported")

    def test_a_swapped_codec_message_does_not_read_as_hand_edits(self):
        live = ["# version: ce9.15.3.22", "xConfiguration Audio Input HDMI 1 Mode: On"]
        message = compare("Midland DL Room", live, BASELINE_TC7).message()
        self.assertIn("not the codec the snapshot came from", message)
        self.assertIn("Nothing here was edited", message)

    def test_an_upgrade_within_a_family_is_not_a_swap(self):
        # ce9 -> ce11 legitimately rewrites the setting tree. Calling that a
        # replaced codec would put the fleet-wide siren back.
        live = ["# version: ce11.5.1.8"] + live_with()
        result = compare("Brookside DL Room", live, BASELINE)
        self.assertIsNone(result.device_change)
        self.assertEqual(result.firmware_change, "ce9.15.3.22 -> ce11.5.1.8")
        self.assertFalse(result.reportable, "an upgrade alone is not an alert")

    def test_a_swap_is_still_reported_when_the_version_is_unreadable(self):
        # No `# version:` header (an injected read_fn in a caller's test, or
        # a codec that reported nothing) must not silently claim a swap.
        result = compare("Brookside DL Room", live_with(), BASELINE)
        self.assertIsNone(result.device_change)

    def test_a_same_family_swap_is_caught_by_serial(self):
        """The case the firmware-family check cannot see at all: one ce9 box
        replaced by another ce9 box. Only the serial distinguishes them."""
        committed = BASELINE.replace("# version: ce9.15.3.22",
                                     "# version: ce9.15.3.22\n# serial: FOC111AAAAA")
        live = ["# version: ce9.15.3.22", "# serial: FOC222BBBBB"] + live_with()
        result = compare("Brookside DL Room", live, committed)
        self.assertEqual(result.device_change,
                         "serial FOC111AAAAA -> FOC222BBBBB")
        self.assertTrue(result.reportable)

    def test_a_matching_serial_makes_a_family_jump_an_upgrade(self):
        # Serial outranks the heuristic: the same box cannot be a swap, so
        # even TC -> ce is an upgrade here, not a replacement.
        committed = BASELINE.replace("# version: ce9.15.3.22",
                                     "# version: TC7.3.16\n# serial: FOC111AAAAA")
        live = ["# version: ce9.15.3.22", "# serial: FOC111AAAAA"] + live_with()
        result = compare("Brookside DL Room", live, committed)
        self.assertIsNone(result.device_change)
        self.assertEqual(result.firmware_change, "TC7.3.16 -> ce9.15.3.22")

    def test_a_missing_serial_falls_back_to_firmware_family(self):
        # Snapshots committed before the serial field must keep working.
        live = ["# version: ce9.15.3.22.8ebef840687"] + live_with()
        result = compare("Midland DL Room", live, BASELINE_TC7)
        self.assertEqual(result.device_change,
                         "TC7.3.16.4943927 -> ce9.15.3.22.8ebef840687")

    def test_a_serial_only_on_one_side_never_claims_a_swap(self):
        # Half the evidence is not evidence — a re-snapshot adds the field
        # and that must not read as the codec having been replaced.
        committed = BASELINE.replace("# version: ce9.15.3.22",
                                     "# version: ce9.15.3.22\n# serial: FOC111AAAAA")
        result = compare("Brookside DL Room", live_with(), committed)
        self.assertIsNone(result.device_change)

    def test_a_wholesale_change_is_summarized_not_dumped(self):
        many = [f"xConfiguration Audio Input Microphone {i} Level: 20"
                for i in range(1, 40)]
        baseline = BASELINE + "\n".join(
            line.replace(": 20", ": 14") for line in many) + "\n"
        result = compare("Brookside DL Room", LIVE + many, baseline)
        body = result.message()
        self.assertEqual(len(result.changed), 39)
        self.assertIn("and 27 more changed settings", body)
        self.assertLessEqual(len([line for line in body.splitlines()
                                  if " -> " in line]), drift.MAX_ALERT_LINES)

    def test_message_says_how_to_accept_the_change(self):
        """Last line, and short: the dashboard panel renders a message on
        one line, so boilerplate ahead of the settings would hide them."""
        result = compare("Brookside DL Room",
                               live_with(**{"Audio DefaultVolume": "30"}),
                               BASELINE)
        self.assertIn("re-snapshot and commit", result.message())

    def test_sip_listenport_drift_names_the_dialout_consequence(self):
        baseline = BASELINE + "xConfiguration SIP ListenPort: Off\n"
        result = compare(
            "Brookside DL Room",
            LIVE + ["xConfiguration SIP ListenPort: On"],
            baseline)
        self.assertTrue(result.drifted)
        self.assertIn("SIP ListenPort: Off -> On", result.message())
        self.assertIn("On disables Pexip dial-out for this fleet",
                      result.message())

    def test_listenport_warning_is_not_lost_when_change_list_is_truncated(self):
        many = [f"xConfiguration Audio Input Microphone {i} Level: 20"
                for i in range(1, 20)]
        baseline = (BASELINE
                    + "xConfiguration SIP ListenPort: Off\n"
                    + "\n".join(line.replace(": 20", ": 14")
                                for line in many)
                    + "\n")
        result = compare(
            "Brookside DL Room",
            LIVE + many + ["xConfiguration SIP ListenPort: On"],
            baseline)
        self.assertGreater(len(result.changed), drift.MAX_ALERT_LINES)
        self.assertIn("On disables Pexip dial-out for this fleet",
                      result.message())


class CheckDevicesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / f"{slug('Brookside DL Room')}.txt").write_text(BASELINE)
        self.devices = [DeviceConfig(name="Brookside DL Room", school="Brookside",
                                     ip="198.51.100.103")]

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_the_committed_file_for_the_room(self):
        results = drift.check_devices(
            self.devices, self.dir, lambda: None,
            read_fn=lambda d, c: (live_with(**{"Audio DefaultVolume": "30"}), None))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].changed,
                         [("Audio DefaultVolume", "85", "30")])

    def test_an_unreadable_codec_is_unread(self):
        results = drift.check_devices(
            self.devices, self.dir, lambda: None,
            read_fn=lambda d, c: (None, "TimeoutError: timed out"))
        self.assertFalse(results[0].drifted)
        self.assertIn("timed out", results[0].unread)


class SnapshotToolDriftTests(unittest.TestCase):
    def test_check_drift_applies_the_fleet_policy(self):
        # An HDMI mode moves with room activity: the laptop check must not
        # call it drift, as the nightly in-service check does not.
        sys.path.insert(0, str(ROOT / "tools"))
        self.addCleanup(sys.path.remove, str(ROOT / "tools"))
        import snapshot_codec_configs as tool

        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            hdmi = "xConfiguration Audio Input HDMI 2 Mode: "
            (out_dir / f"{slug('Brookside DL Room')}.txt").write_text(
                BASELINE + hdmi + "On\n")
            device = DeviceConfig(name="Brookside DL Room", school="Brookside",
                                  ip="198.51.100.103")
            live = LIVE + [hdmi + "Off"]
            args = SimpleNamespace(out_dir=out_dir, workers=1, no_alerts=True)
            err = io.StringIO()
            with patch("sentinel.codec_config.read_fleet_settings",
                       return_value={device.name: (live, None)}), \
                    redirect_stderr(err):
                tool.check_drift(args, make_config([device]), [device],
                                 None, 0.0)
        self.assertIn("  ok      Brookside DL Room", err.getvalue())
        self.assertIn("0 drifted", err.getvalue())


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.logged = []
        self.alerter = Alerter(make_config(devices=[]), self.logged.append,
                              db=self.db)

    def tearDown(self):
        self.db.close()

    def _raise(self, *results):
        return drift.raise_alerts(list(results), self.db, self.alerter)

    def _drifted(self, **changes):
        return compare("Brookside DL Room", live_with(**changes), BASELINE)

    def _clean(self):
        return compare("Brookside DL Room", LIVE, BASELINE)

    def test_a_changed_setting_raises_one_alert_naming_room_and_lines(self):
        counts = self._raise(self._drifted(**{"Conference AutoAnswer Mode": "Off"}))
        self.assertEqual(counts["raised"], 1)
        open_alerts = self.db.alerts.active_alerts()
        self.assertEqual(len(open_alerts), 1)
        self.assertEqual(open_alerts[0]["title"], drift.DRIFT_ALERT_TITLE)
        self.assertTrue(open_alerts[0]["message"].startswith("Brookside DL Room:"))
        self.assertIn("Conference AutoAnswer Mode: On -> Off",
                      open_alerts[0]["message"])

    def test_the_alert_is_not_device_scoped(self):
        """A device-scoped alert is auto-resolved when the codec next
        transitions to OK — a room rebooting must not clear a setting that
        is still wrong."""
        self._raise(self._drifted(**{"Audio DefaultVolume": "30"}))
        self.assertIsNone(self.db.alerts.active_alerts()[0]["device_name"])
        self.db.alerts.resolve_device_alerts("Brookside DL Room")
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_repeated_runs_over_one_unfixed_change_raise_once(self):
        result = self._drifted(**{"Audio DefaultVolume": "30"})
        self.assertEqual(self._raise(result)["raised"], 1)
        for _ in range(3):
            counts = self._raise(result)
            self.assertEqual(counts["raised"], 0)
            self.assertEqual(counts["unchanged"], 1)
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_a_different_change_replaces_the_open_alert(self):
        self._raise(self._drifted(**{"Audio DefaultVolume": "30"}))
        counts = self._raise(self._drifted(**{"Audio DefaultVolume": "30",
                                             "SIP URI": "10999@example.org"}))
        self.assertEqual((counts["raised"], counts["resolved"]), (1, 1))
        open_alerts = self.db.alerts.active_alerts()
        self.assertEqual(len(open_alerts), 1)
        self.assertIn("SIP URI", open_alerts[0]["message"])

    def test_committing_a_new_snapshot_silences_the_alert(self):
        """The issue's third acceptance criterion. Accepting the change is
        `git commit` of a fresh snapshot; the next pass then finds nothing
        to report and resolves what is open."""
        self._raise(self._drifted(**{"Audio DefaultVolume": "30"}))
        counts = self._raise(self._clean())
        self.assertEqual(counts["resolved"], 1)
        self.assertEqual(self.db.alerts.active_alerts(), [])

    def test_an_unread_codec_neither_raises_nor_resolves(self):
        self._raise(self._drifted(**{"Audio DefaultVolume": "30"}))
        counts = self._raise(drift.RoomDrift(name="Brookside DL Room",
                                            unread="TimeoutError"))
        self.assertEqual(counts, {"raised": 0, "unchanged": 0, "resolved": 0})
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)

    def test_other_rooms_alerts_are_left_alone(self):
        self._raise(self._drifted(**{"Audio DefaultVolume": "30"}))
        other = compare("Riverbend DL Room",
                              live_with(**{"SIP URI": "9@x"}), BASELINE)
        self._raise(other, self._clean())
        open_alerts = self.db.alerts.active_alerts()
        self.assertEqual([a["message"].split(":\n")[0] for a in open_alerts],
                         ["Riverbend DL Room"])

    def test_unrelated_open_alerts_are_never_touched(self):
        self.alerter.notify("Device DOWN", "Brookside DL Room (198.51.100.103) went down",
                            device_name="Brookside DL Room")
        self._raise(self._clean())
        self.assertEqual(len(self.db.alerts.active_alerts()), 1)


class ReadSettingsTests(unittest.TestCase):
    """The read guards, which decide whether a room is comparable at all.
    Every one of these must come back as "unread" rather than as a document
    to compare — treating a truncated or error document as authoritative
    would report the whole room as drifted."""

    class Dev:
        name = "Brookside DL Room"
        ip = "198.51.100.103"

    def _client(self, body):
        class Client:
            def get(self, device, path):
                if isinstance(body, Exception):
                    raise body
                return body, "https", 12
        return Client()

    def test_a_device_with_no_ip_is_never_contacted(self):
        class NoIp:
            name = "Orchardview DL Cart"
            ip = ""

        def explode():
            raise AssertionError("should not construct a client")

        lines, error = read_settings(NoIp(), explode)
        self.assertIsNone(lines)
        self.assertIn("no ip", error)

    def test_a_refused_read_is_an_error_not_an_empty_config(self):
        lines, error = read_settings(
            self.Dev(), self._client(RuntimeError("401 Unauthorized")))
        self.assertIsNone(lines)
        self.assertIn("401", error)

    def test_unparseable_xml_is_an_error(self):
        lines, error = read_settings(self.Dev(), self._client(b"<Configuration"))
        self.assertIsNone(lines)
        self.assertIn("unparseable", error)

    def test_an_implausibly_short_document_is_an_error(self):
        body = b"<Configuration><Audio><DefaultVolume>85</DefaultVolume></Audio></Configuration>"
        lines, error = read_settings(self.Dev(), self._client(body))
        self.assertIsNone(lines)
        self.assertIn("implausibly short", error)

    def test_a_full_document_flattens_to_settings(self):
        body = (b"<Configuration>"
                + b"".join(f"<S{i}>v{i}</S{i}>".encode() for i in range(250))
                + b"</Configuration>")
        lines, error = read_settings(self.Dev(), self._client(body))
        self.assertIsNone(error)
        settings = [line for line in lines if line.startswith("xConfiguration ")]
        self.assertEqual(len(settings), 250)
        # Identity rides along as a `# key: value` header so drift can read
        # the live product/firmware with the same helper it uses on the
        # committed snapshot (#244).
        self.assertEqual([line for line in lines if line.startswith("#")],
                         ["# product: unknown", "# version: unknown"])


class SummarizeTests(unittest.TestCase):
    def test_each_room_lands_in_exactly_one_bucket(self):
        summary = drift.summarize([
            compare("A", live_with(**{"Audio DefaultVolume": "30"}), BASELINE),
            compare("B", LIVE, BASELINE),
            drift.RoomDrift(name="C", unread="TimeoutError"),
        ])
        self.assertEqual(summary["drifted"], ["A"])
        self.assertEqual(summary["clean"], ["B"])
        self.assertEqual(summary["unread"], {"C": "TimeoutError"})


if __name__ == "__main__":
    unittest.main()
