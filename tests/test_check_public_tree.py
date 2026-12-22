"""Tests for tools/dev/check_public_tree.py, the publish gate (#475).

Every value here is made up; the real fleet files are never read.
"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "dev"))

import check_public_tree as gate                      # noqa: E402

SECRETS = ["Pa55word-Room", "tok-abcdef123456", "pexip-Secret9", "555123.98765@zoomcrc.com",
           "777000.4321@zoomcrc.com"]

CONFIG = {
    "pexip": {"address": "pexip.examplecoop.org", "username": "admin", "password": "pexip-Secret9"},
    "web": {"api_token": SECRETS[1]},
    "display_names": {"Southview Central": "QFC"},
    "devices": [
        {"name": "Southview DL Room", "school": "Southview", "ip": "10.77.4.20",
         "password": "Pa55word-Room", "sip_uri": "qf.dl@examplecoop.org"},
        {"name": "Clearview Cart", "school": "Clearview", "ip": "198.18.9.9", "password": "Pa55word-Room"},
    ],
}

SCHEDULE = {
    "rooms.csv": "name,alias,pin,host_view,guest_view,managed_by_sentinel\n"
                 "Lakeside VMR,60001,,,,true\n",
    "outside_destinations.csv": "name,destination\nPartner Hall,555123.98765@zoomcrc.com\n",
    "classes.csv": "key,name,destination,participants\nk1,Math,,Southview DL Room\n",
    "tutoring/2027.csv": "Days Off:,1/1/2027\nDistrict:,Parkview CSD\nVirtual Tutor:,Wren Oakhart\n"
                         "Virtual Tutor Email:,wren.oakhart@examplecoop.org\n"
                         "Zoom Link:,777000.4321@zoomcrc.com\n",
}

CODEC = "# Southview DL Room\n# ip: 10.77.4.20\n# serial: FOC9999XYZ1\n" \
        "*c xConfiguration Provisioning ExternalManager Address: \"tms.examplecoop.org\"\n"

TREE = {
    "sentinel/clean.py": "print('nothing to see')\nHOST = '127.0.0.1'\nDOC = '192.0.2.10'\n",
    "sentinel/leaky.py": "\n".join([
        "PASSWORD = 'Pa55word-Room'",            # 1 credential
        "ROOM = 'Southview DL Room'",           # 2 fleet-name
        "TO = 'wren.oakhart@examplecoop.org'",   # 3 email (+ address: org domain)
        "IP = '10.77.200.1'",                    # 4 address (fleet network)
        "URL = 'https://tms.examplecoop.org/x'",  # 5 address + deployment-word
        "TAG = 'EXAMPLECOOP_MODE'",              # 6 deployment-word (domain label)
        "DIAL = '555123.98765@zoomcrc.com'",     # 7 dial-string
        "TUTOR = 'Wren Oakhart'",                # 8 fleet-name (tutoring)
        "SERIAL = 'FOC9999XYZ1'",                # 9 serial (fleet-name)
        "ZOOM = 'zoom.us and 8.8.8.8'",          # 10 clean: public domain, unknown IP
    ]) + "\n",
}


def make_tree(root: Path) -> None:
    (root / "sentinel_config.json").write_text(json.dumps(CONFIG))
    for name, text in SCHEDULE.items():
        path = root / "schedule" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (root / "codec_configs").mkdir()
    (root / "codec_configs" / "southview_dl_room.txt").write_text(CODEC)
    (root / "codec_configs" / "_manifest.json").write_text(json.dumps(
        {"devices": {"Southview DL Room": {"ip": "10.77.4.20", "school": "Southview"}}}))
    for rel, text in TREE.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def run(root: Path, *args: str):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = gate.main(["--root", str(root), *args])
    return code, out.getvalue(), err.getvalue()


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_tree(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def findings(self):
        values = gate.collect(self.root)
        return {(rel, line): set(cats) for rel, line, cats in gate.scan(self.root, values)}

    def test_reports_each_category_by_file_and_line(self):
        found = self.findings()
        leaky = {line: cats for (rel, line), cats in found.items() if rel == "sentinel/leaky.py"}
        self.assertIn("credential", leaky[1])
        self.assertIn("fleet-name", leaky[2])
        self.assertIn("email", leaky[3])
        self.assertIn("address", leaky[4])
        self.assertTrue({"address", "deployment-word"} <= leaky[5])
        self.assertEqual({"deployment-word"}, leaky[6])
        self.assertIn("dial-string", leaky[7])
        self.assertIn("fleet-name", leaky[8])
        self.assertIn("fleet-name", leaky[9])
        self.assertNotIn(10, leaky)

    def test_clean_file_and_fleet_data_are_not_reported(self):
        files = {rel for rel, _ in self.findings()}
        self.assertEqual({"sentinel/leaky.py"}, files)

    def test_output_never_contains_a_value(self):
        code, out, err = run(self.root)
        self.assertEqual(0, code)
        self.assertIn("sentinel/leaky.py:1: credential", out)
        text = out + err
        for value in SECRETS + ["Southview", "Wren", "examplecoop", "10.77", "FOC9999XYZ1"]:
            self.assertNotIn(value, text)

    def test_strict_exits_nonzero_only_when_something_is_found(self):
        self.assertEqual(1, run(self.root, "--strict")[0])
        (self.root / "sentinel" / "leaky.py").unlink()
        code, out, err = run(self.root, "--strict")
        self.assertEqual(0, code)
        self.assertIn("0 line(s)", err)

    def test_summary_prints_counts_only(self):
        code, out, _ = run(self.root, "--summary")
        self.assertEqual(0, code)
        self.assertNotIn("leaky.py:", out)
        self.assertIn("credential: 1", out)

    def test_hashed_words_match_after_a_non_letter(self):
        path = self.root / "sentinel" / "words.py"
        path.write_text("A = 'zorbleq'\nB = 'CONN_ZORBLEQ_X'\nC = 'xzorbleq'\n")
        with patch.object(gate, "WORD_HASHES", frozenset({gate.sha("zorbleq")})):
            found = self.findings()
        self.assertIn(("sentinel/words.py", 1), found)
        self.assertIn(("sentinel/words.py", 2), found)
        self.assertNotIn(("sentinel/words.py", 3), found)

    def test_shipped_word_list_is_hashes_only(self):
        self.assertIsInstance(gate.WORD_HASHES, frozenset)
        for item in gate.WORD_HASHES:
            self.assertRegex(item, r"^[0-9a-f]{64}$")

    def test_public_check_rejects_site_inputs(self):
        self.assertEqual(run(self.root, "--public", "--strict")[0], 1)

    def test_separate_reference_detects_a_leak_in_an_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp)
            (candidate / "file.txt").write_text(SECRETS[0])
            flags = ("--public", "--strict", "--reference", str(self.root))
            self.assertEqual(run(candidate, *flags)[0], 1)
            (candidate / "file.txt").write_text("demo")
            self.assertEqual(run(candidate, *flags)[0], 0)

    def test_missing_fleet_data_scans_cleanly(self):
        with tempfile.TemporaryDirectory() as empty:
            (Path(empty) / "a.py").write_text("x = 1\n")
            self.assertEqual(0, run(Path(empty), "--strict")[0])


if __name__ == "__main__":
    unittest.main()
