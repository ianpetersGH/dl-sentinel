"""Codec config history (#537): backed up, confirmed unchanged, drifted,
and the diff between any two configs.

The acceptance criteria from the issue are the things that must not
regress: every room shows its dates or plainly "never read"; a hand-changed
setting shows as Drifted and the diff names it with both values; a codec
that does not answer keeps its last good version and reads "unread since",
never "unchanged" or "drifted"; a swapped codec reads "Different codec";
two rooms diff against each other; and nothing writes to a codec.
"""

import json
import tempfile
import unittest
from pathlib import Path

from sentinel import drift
from sentinel.codec_config import render_snapshot, slug
from sentinel.codec_history import CodecHistory
from sentinel.codec_history.history import (
    STATUS_DIFFERENT_CODEC, STATUS_DRIFTED, STATUS_MATCHES,
    STATUS_NEVER_READ, STATUS_NO_BASELINE, STATUS_PAUSED, STATUS_UNREAD,
    compare_settings,
    content_hash, normalize, status_text, summarize)
from sentinel.codec_history.store import CodecConfigStore
from sentinel.db import DB
from sentinel.jobs import JobManager

from fixtures import (FLEET_POLICY, ROOM_A, ROOM_B, ROOM_C, IP_A, IP_B, IP_C,
                      make_config, room)
from helpers import FakeAlerter

PRODUCT = "Cisco Codec"
FIRMWARE = "ce9.15.3.22"
SERIAL = "FOC0000TEST"

BASE_SETTINGS = {
    "Audio DefaultVolume": "85",
    "Audio Input HDMI 2 Mode": "On",       # volatile: moves by itself
    "Conference AutoAnswer Mode": "On",
    "SIP ListenPort": "Off",
    "SIP URI": "room@example.org",
    "Video DefaultMainSource": "1",
}


def settings_lines(settings):
    return [f"xConfiguration {path}: {value}"
            for path, value in sorted(settings.items())]


def live(changes=None, serial=SERIAL, version=FIRMWARE, drop=()):
    """A live read's lines, as read_settings returns them."""
    settings = dict(BASE_SETTINGS, **(changes or {}))
    for path in drop:
        settings.pop(path)
    header = [f"# product: {PRODUCT}", f"# version: {version}"]
    if serial:
        header.append(f"# serial: {serial}")
    return header + settings_lines(settings)


def baseline_file(name, ip, changes=None, serial=SERIAL, version=FIRMWARE):
    return render_snapshot(name, ip, PRODUCT, version, serial,
                           settings_lines(dict(BASE_SETTINGS, **(changes or {}))))


class HistoryCase(unittest.TestCase):
    """Rooms A, B and C; A and B have shipped baselines, C has none."""

    manifest = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.write_baseline(ROOM_A, IP_A)
        self.write_baseline(ROOM_B, IP_B)
        if self.manifest is not None:
            (self.dir / "_manifest.json").write_text(json.dumps(self.manifest),
                                                   encoding="utf-8")
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.config = make_config([room(ROOM_A, IP_A), room(ROOM_B, IP_B),
                                   room(ROOM_C, IP_C)])
        self.logs = []
        self.alerter = FakeAlerter()
        self.history = CodecHistory(self.db, self.config, self.logs.append,
                                    alerter=self.alerter,
                                    baseline_dir=self.dir)

    def write_baseline(self, name, ip, **kw):
        (self.dir / f"{slug(name)}.txt").write_text(
            baseline_file(name, ip, **kw), encoding="utf-8")

    def row(self, name):
        return self.history.room_row(name)

    def read(self, at, **readings):
        """record_reads with keyword rooms: A=lines or A="error text"."""
        names = {"A": ROOM_A, "B": ROOM_B, "C": ROOM_C}
        return self.history.record_reads(
            {names[key]: ((None, value) if isinstance(value, str)
                          else (value, None))
             for key, value in readings.items()}, at=at)


class NormalizeTest(unittest.TestCase):
    def test_a_baseline_file_and_a_live_read_of_it_are_byte_identical(self):
        from_file, ident, settings = normalize(
            baseline_file(ROOM_A, IP_A).splitlines())
        from_live, _, _ = normalize(live())
        self.assertEqual(from_file, from_live)
        self.assertEqual(ident, {"product": PRODUCT, "version": FIRMWARE,
                                 "serial": SERIAL})
        self.assertEqual(len(settings), len(BASE_SETTINGS))

    def test_the_hash_ignores_settings_that_move_by_themselves(self):
        _, ident, plain = normalize(live())
        _, _, moved = normalize(live({"Audio Input HDMI 2 Mode": "Off"}))
        _, _, edited = normalize(live({"Audio DefaultVolume": "60"}))
        self.assertEqual(content_hash(ident, plain, FLEET_POLICY),
                         content_hash(ident, moved, FLEET_POLICY))
        self.assertNotEqual(content_hash(ident, plain, FLEET_POLICY),
                            content_hash(ident, edited, FLEET_POLICY))


class SeedTest(HistoryCase):
    manifest = {"devices": {
        ROOM_A: {"last_changed": "2026-08-10T15:46:34.224014",
                 "last_verified": "2026-08-10T15:46:34.224002",
                 "last_attempt": "2026-08-10T15:46:34.1", "last_error": None},
        # The last laptop run could not read B.
        ROOM_B: {"last_changed": "2026-07-28T10:00:00",
                 "last_verified": "2026-08-10T15:40:00",
                 "last_attempt": "2026-09-01T09:00:00",
                 "last_error": "URLError: timed out"},
        ROOM_C: "not a record",
    }}

    def test_every_room_shows_its_dates_or_never_read(self):
        a, b, c = self.row(ROOM_A), self.row(ROOM_B), self.row(ROOM_C)
        self.assertEqual((a["status"], a["last_read_ok"],
                          a["last_confirmed_unchanged"], a["baseline_set_at"]),
                         (STATUS_MATCHES, "2026-08-10T15:46:34",
                          "2026-08-10T15:46:34", "2026-08-10T15:46:34"))
        self.assertEqual(a["baseline_source"], "codec_configs/room_a.txt")
        self.assertEqual(a["status_text"], "Matches baseline")
        # Unread since its last good read, never "unchanged".
        self.assertEqual(b["status"], STATUS_UNREAD)
        self.assertEqual(b["status_text"], "Unread since 2026-08-10 15:40")
        self.assertEqual(b["last_error"], "URLError: timed out")
        self.assertEqual(b["last_good_status"], STATUS_MATCHES)
        self.assertEqual((c["status"], c["status_text"]),
                         (STATUS_NEVER_READ, "Never read"))
        self.assertIn("2 rooms", self.logs[-1])

    def test_loading_again_adds_no_version(self):
        self.history.seed_baselines()
        self.history.seed_baselines()
        self.assertEqual(len(self.history.store.versions(ROOM_A)), 1)

    def test_a_reshipped_baseline_is_a_new_version_and_needs_confirming(self):
        self.history.ensure_seeded()
        self.write_baseline(ROOM_A, IP_A, changes={"Audio DefaultVolume": "70"})
        self.history.baseline_dir = self.dir     # same dir: force a reseed
        self.history._seeded_for = None
        self.history.ensure_seeded()
        row = self.row(ROOM_A)
        self.assertEqual(len(self.history.store.versions(ROOM_A)), 2)
        self.assertIsNone(row["last_confirmed_unchanged"])
        # The last read found the old baseline, so it now reads as drift.
        self.assertEqual(row["status"], STATUS_DRIFTED)

    def test_a_reload_that_adds_a_room_loads_its_baseline(self):
        self.history.ensure_seeded()
        self.write_baseline(ROOM_C, IP_C)
        self.history.ensure_seeded()
        self.assertIsNone(self.row(ROOM_C)["baseline_version_id"])
        self.config.devices.append(room("Room D", "10.0.0.4"))
        self.write_baseline("Room D", "10.0.0.4")
        self.history.ensure_seeded()
        self.assertIsNotNone(self.row("Room D")["baseline_version_id"])


class SeedWithoutManifestTest(HistoryCase):
    def test_no_manifest_means_never_read_with_the_file_date_as_baseline(self):
        (self.dir / "room_c.txt").write_text("# Room C\n\n", encoding="utf-8")   # no settings
        (self.dir / "_manifest.json").write_text("not json", encoding="utf-8")
        a = self.row(ROOM_A)
        self.assertEqual(a["status"], STATUS_NEVER_READ)
        self.assertIsNotNone(a["baseline_set_at"])
        self.assertIsNone(self.row(ROOM_C)["baseline_version_id"])
        self.assertIsNone(self.history.room_row("Nowhere"))


class RecordTest(HistoryCase):
    def test_a_matching_read_backs_up_and_confirms(self):
        results = self.read("2026-11-12T18:00:00", A=live())
        row = self.row(ROOM_A)
        self.assertEqual(row["status"], STATUS_MATCHES)
        self.assertEqual(row["last_read_ok"], "2026-11-12T18:00:00")
        self.assertEqual(row["last_confirmed_unchanged"], "2026-11-12T18:00:00")
        self.assertIsNone(row["last_changed"])
        # The read matched the baseline: no copy written.
        self.assertEqual(len(self.history.store.versions(ROOM_A)), 1)
        self.assertFalse(results[0].reportable)

    def test_a_hand_changed_setting_is_drift_and_the_diff_names_it(self):
        self.read("2026-11-11T18:00:00", A=live())
        self.read("2026-11-12T18:00:00",
                  A=live({"Conference AutoAnswer Mode": "Off"}))
        row = self.row(ROOM_A)
        self.assertEqual((row["status"], row["drift_count"]), (STATUS_DRIFTED, 1))
        self.assertEqual(row["status_text"], "Drifted (1 setting)")
        self.assertEqual(row["last_confirmed_unchanged"], "2026-11-11T18:00:00")
        self.assertEqual(row["last_changed"], "2026-11-12T18:00:00")
        diff = self.history.diff(f"baseline:{ROOM_A}", f"latest:{ROOM_A}")
        (section,) = diff["sections"]
        self.assertEqual(section["name"], "Conference")
        (entry,) = section["changed"]
        self.assertEqual((entry["a"], entry["b"]), ("On", "Off"))
        self.assertEqual(entry["line_b"],
                         "xConfiguration Conference AutoAnswer Mode: Off")

    def test_an_unanswered_read_keeps_the_last_good_version(self):
        self.read("2026-11-11T18:00:00",
                  A=live({"Audio DefaultVolume": "60"}))
        latest = self.row(ROOM_A)["latest_version_id"]
        results = self.read("2026-11-12T18:00:00", A="URLError: timed out")
        row = self.row(ROOM_A)
        self.assertEqual(row["status"], STATUS_UNREAD)
        self.assertNotIn("Drifted", row["status_text"])
        self.assertEqual(row["latest_version_id"], latest)
        self.assertEqual(row["last_good_status"], STATUS_DRIFTED)
        self.assertEqual(results[0].unread, "URLError: timed out")
        self.assertEqual([d.name for d in self.history.unread_rooms()],
                         [ROOM_A])

    def test_a_room_that_never_answers_is_never_read(self):
        self.read("2026-11-12T18:00:00", C="HTTPError (HTTP 401): Unauthorized")
        row = self.row(ROOM_C)
        self.assertEqual(row["status"], STATUS_NEVER_READ)
        self.assertEqual(row["last_error"], "HTTPError (HTTP 401): Unauthorized")

    def test_a_paused_room_is_paused_not_never_read_or_unread(self):
        # The dashboard's monitor flag off: a powered-down cart times out
        # every night, and that is not something to look at.
        self.config.devices[2].monitor = False
        self.config.devices[0].monitor = False
        self.read("2026-11-12T18:00:00", A=live(), C="URLError: timed out")
        self.read("2026-11-13T18:00:00", A="URLError: timed out")
        for name in (ROOM_A, ROOM_C):
            row = self.row(name)
            self.assertEqual(row["status"], STATUS_PAUSED)
            self.assertEqual(row["status_text"], "Paused (not monitored)")
        # A's last good read is kept for when it comes back.
        self.assertEqual(self.row(ROOM_A)["last_good_status"], STATUS_MATCHES)
        self.assertEqual([d.name for d in self.history.monitored_devices()],
                         [ROOM_B])
        self.assertEqual(self.history.unread_rooms(), [])
        # Monitoring it again shows what the history knows.
        self.config.devices[0].monitor = True
        self.assertEqual(self.row(ROOM_A)["status"], STATUS_UNREAD)

    def test_a_swapped_codec_is_a_different_codec_not_drift(self):
        self.read("2026-11-12T18:00:00",
                  A=live(serial="FTT9999SWAP", version="ce11.14.3.0",
                         drop=("Video DefaultMainSource",)))
        row = self.row(ROOM_A)
        self.assertEqual(row["status"], STATUS_DIFFERENT_CODEC)
        self.assertEqual(row["status_text"], "Different codec")
        self.assertIn("FTT9999SWAP", row["device_change"])

    def test_a_read_without_a_serial_is_not_a_new_codec(self):
        self.read("2026-11-12T18:00:00", A=live(serial=None))
        self.assertEqual(len(self.history.store.versions(ROOM_A)), 1)
        self.assertEqual(self.row(ROOM_A)["status"], STATUS_MATCHES)

    def test_a_firmware_upgrade_adds_settings_without_drift(self):
        self.read("2026-11-12T18:00:00",
                  A=live({"Video Presentation Priority": "Equal"},
                         version="ce9.15.18.5"))
        row = self.row(ROOM_A)
        self.assertEqual((row["status"], row["added"]), (STATUS_MATCHES, 1))
        self.assertIn("ce9.15.18.5", row["firmware_change"])

    def test_settings_that_move_by_themselves_write_no_version(self):
        self.read("2026-11-12T18:00:00", A=live({"Audio Input HDMI 2 Mode": "Off"}))
        self.assertEqual(len(self.history.store.versions(ROOM_A)), 1)
        self.assertIsNone(self.row(ROOM_A)["last_changed"])

    def test_a_room_with_no_baseline_is_backed_up_but_not_judged(self):
        results = self.read("2026-11-12T18:00:00", C=live())
        self.assertEqual(self.row(ROOM_C)["status"], STATUS_NO_BASELINE)
        self.assertIsNone(self.row(ROOM_C)["last_confirmed_unchanged"])
        self.assertEqual(results[0].unread, drift.NO_SNAPSHOT)
        self.assertEqual(summarize(results)["no_baseline"], [ROOM_C])

    def test_history_lists_versions_newest_first_with_their_changes(self):
        self.read("2026-11-10T18:00:00", A=live({"Audio DefaultVolume": "60"}))
        self.read("2026-11-11T18:00:00", A=live())
        self.read("2026-11-12T18:00:00", A=live())
        history = self.history.history(ROOM_A)
        versions = history["versions"]
        self.assertEqual([v["source"] for v in versions],
                         ["read", "read", "baseline"])
        self.assertEqual(versions[0]["changes"],
                         {"changed": 1, "added": 0, "removed": 0})
        self.assertIsNone(versions[-1]["changes"])
        self.assertTrue(versions[0]["is_latest"])
        self.assertTrue(versions[-1]["is_baseline"])
        self.assertEqual(versions[0]["last_seen_at"], "2026-11-12T18:00:00")
        self.assertNotIn("text", versions[0])
        self.assertIsNone(self.history.history("Nowhere"))


class AlertTest(HistoryCase):
    def setUp(self):
        super().setUp()
        from sentinel.alerter import Alerter
        self.history.alerter = Alerter(self.config, self.logs.append, db=self.db)

    def open_drift(self):
        return [a for a in self.db.alerts.active_alerts()
                if a["title"] == drift.DRIFT_ALERT_TITLE]

    def test_drift_raises_one_alert_and_a_new_baseline_clears_it(self):
        changed = live({"SIP ListenPort": "On"})
        summary = self.history.finish_pass(
            self.read("2026-11-12T18:00:00", A=changed, B="timed out"), "test")
        self.assertEqual(summary["drifted"], [ROOM_A])
        self.assertEqual(summary["unread"], {ROOM_B: "timed out"})
        self.assertEqual(summary["alerts"]["raised"], 1)
        (alert,) = self.open_drift()
        self.assertIn(FLEET_POLICY.listenport_warning, alert["message"])
        # The same drift again: still one alert.
        self.history.finish_pass(self.read("2026-11-12T19:00:00", A=changed), "t")
        self.assertEqual(len(self.open_drift()), 1)
        # Re-baselined (a new codec_configs/ ships): the next check resolves.
        self.write_baseline(ROOM_A, IP_A, changes={"SIP ListenPort": "On"})
        self.history._seeded_for = None
        summary = self.history.finish_pass(
            self.read("2026-11-13T18:00:00", A=changed), "t")
        self.assertEqual(summary["matches"], [ROOM_A])
        self.assertEqual(self.open_drift(), [])

    def test_a_swap_is_reported_as_a_different_codec(self):
        summary = self.history.finish_pass(
            self.read("2026-11-12T18:00:00", A=live(serial="NEW")), "test")
        self.assertEqual(summary["different_codec"], [ROOM_A])
        self.assertIn("different codec", self.logs[-1])


class DiffTest(HistoryCase):
    def test_two_rooms_diff_against_each_other(self):
        self.read("2026-11-12T18:00:00", A=live(),
                  B=live({"SIP URI": "other@example.org"}, serial="FOC1111"))
        diff = self.history.diff(f"latest:{ROOM_A}", f"latest:{ROOM_B}")
        self.assertEqual(diff["counts"]["changed"], 1)
        self.assertEqual(diff["a"]["room"], ROOM_A)
        self.assertEqual(diff["b"]["room"], ROOM_B)
        self.assertTrue(any("Different codecs" in n for n in diff["notes"]))

    def test_hidden_settings_are_counted_and_show_all_lists_them(self):
        self.read("2026-11-12T18:00:00",
                  A=live({"Audio Input HDMI 2 Mode": "Off",
                          "Video Presentation Priority": "Equal"},
                         version="ce11.14.3.0"))
        a, b = f"baseline:{ROOM_A}", f"latest:{ROOM_A}"
        hidden = self.history.diff(a, b)
        self.assertEqual(hidden["sections"], [])
        self.assertEqual((hidden["counts"]["hidden_volatile"],
                          hidden["counts"]["hidden_firmware"]), (1, 1))
        self.assertTrue(hidden["firmware_differs"])
        self.assertEqual(len(hidden["notes"]), 3)
        shown = self.history.diff(a, b, show_all=True)
        self.assertEqual((shown["counts"]["changed"], shown["counts"]["added"]),
                         (1, 1))
        self.assertTrue(shown["show_all"])

    def test_versions_can_be_named_by_id(self):
        self.read("2026-11-12T18:00:00", A=live({"Audio DefaultVolume": "1"}))
        ids = [v["id"] for v in self.history.store.versions(ROOM_A)]
        diff = self.history.diff(str(ids[0]), ids[1])
        self.assertEqual(diff["counts"]["changed"], 1)
        self.assertEqual(diff["a"]["label"], f"{ROOM_A}, baseline "
                         f"{diff['a']['captured_at'][:10]}")

    def test_bad_references_are_lookup_errors(self):
        for ref in ("latest:Nowhere", f"latest:{ROOM_C}", "999", "nonsense", ""):
            with self.subTest(ref=ref):
                with self.assertRaises(LookupError):
                    self.history.resolve(ref)

    def test_removed_settings_are_their_own_kind(self):
        sections, counts = compare_settings({"SIP URI": "x", "SIP Proxy": "p"},
                                            {"SIP URI": "x"})
        self.assertEqual(counts["removed"], 1)
        self.assertEqual(sections[0]["removed"][0]["line_b"], None)


class DownloadTest(HistoryCase):
    def test_a_baseline_downloads_as_the_committed_file(self):
        vid = self.row(ROOM_A)["baseline_version_id"]
        filename, text = self.history.download(vid)
        self.assertEqual(text, baseline_file(ROOM_A, IP_A))
        self.assertTrue(filename.startswith("room_a_"))
        self.assertTrue(filename.endswith(f"_v{vid}.txt"))
        self.assertIsNone(self.history.download(999))

    def test_a_retired_room_downloads_without_an_address(self):
        self.read("2026-11-12T18:00:00", C=live())
        vid = self.row(ROOM_C)["latest_version_id"]
        self.config.devices.pop()
        _, text = self.history.download(vid)
        self.assertIn("# ip: unknown", text)


class CaptureRowsTest(HistoryCase):
    def test_agent_snapshot_rows_are_recorded(self):
        settings = [f"xConfiguration Filler {i} Value: x" for i in range(200)]
        self.history.record_capture_rows([
            {"name": ROOM_A, "ok": True, "settings": settings,
             "product": PRODUCT, "version": FIRMWARE, "serial": SERIAL},
            {"name": ROOM_B, "ok": True, "settings": settings[:3]},
            {"name": ROOM_C, "ok": False, "error": "timed out"},
        ], at="2026-11-12T18:00:00")
        a = self.row(ROOM_A)
        # The baseline's settings are missing, not changed: not drift.
        self.assertEqual((a["status"], a["serial"]), (STATUS_MATCHES, SERIAL))
        self.assertEqual(a["removed"], len(BASE_SETTINGS) - 1)
        self.assertIn("implausibly short", self.row(ROOM_B)["last_error"])
        self.assertEqual(self.row(ROOM_C)["last_error"], "timed out")


class StatusTextTest(unittest.TestCase):
    def test_no_baseline_text(self):
        self.assertEqual(status_text({"status": STATUS_NO_BASELINE}),
                         "No baseline")


class StoreTest(unittest.TestCase):
    def test_unknown_room_fields_are_refused(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        store = CodecConfigStore(db)
        with self.assertRaises(ValueError):
            store.update_room("R", nonsense=1)
        store.update_room("R")
        self.assertEqual(store.room("R")["room"], "R")
        self.assertIsNone(store.version(1))


# -- a full read through the real fetch path, against a fake codec ------

def config_xml(settings, version=FIRMWARE):
    """A Configuration document for `settings` plus enough filler to pass
    the plausibility floor."""
    from xml.sax.saxutils import escape
    root = {}
    for path, value in settings.items():
        node = root
        *parents, leaf = path.split(" ")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    root["Filler"] = {f"F{i}": "x" for i in range(210)}

    def render(tree):
        return "".join(f"<{k}>{render(v) if isinstance(v, dict) else escape(v)}</{k}>"
                       for k, v in tree.items())
    return (f'<Configuration product="{PRODUCT}" version="{version}">'
            f"{render(root)}</Configuration>").encode()


class FakeCodecReader:
    """Answers GETs only; any other call is a test failure."""

    def __init__(self, bodies, serial=SERIAL):
        self.bodies = bodies
        self.serial = serial
        self.paths = []

    def __call__(self):
        return self

    def get(self, device, path):
        self.paths.append(path)
        body = self.bodies.get(device.name)
        if body is None:
            raise TimeoutError("timed out")
        if "Hardware/Module" in path:
            return (f"<Status><SerialNumber>{self.serial}</SerialNumber>"
                    f"</Status>").encode(), "https", 5
        return body, "https", 5


class CheckTest(HistoryCase):
    def test_check_reads_records_and_alerts_with_gets_only(self):
        reader = FakeCodecReader({
            ROOM_A: config_xml({"Audio DefaultVolume": "85",
                                "Conference AutoAnswer Mode": "Off"}),
        })
        self.history.client_factory = reader
        summary = self.history.check(self.history.codec_devices(), how="test")
        self.assertEqual(summary["read"], 1)
        self.assertEqual(set(summary["unread"]), {ROOM_B, ROOM_C})
        self.assertEqual(self.row(ROOM_A)["status"], STATUS_DRIFTED)
        self.assertEqual(self.row(ROOM_B)["status"], STATUS_NEVER_READ)
        self.assertTrue(all(p.startswith("/getxml?") for p in reader.paths))
        self.assertTrue(self.alerter.titles())


class JobRunnerTest(unittest.TestCase):
    def test_the_job_name_is_shared_with_the_routes(self):
        from sentinel.codec_history.nightly import JOB_OPERATION
        jobs = JobManager()
        self.assertEqual(jobs.list()["active"], None)
        self.assertEqual(JOB_OPERATION, "codec_config_check")


if __name__ == "__main__":
    unittest.main()
