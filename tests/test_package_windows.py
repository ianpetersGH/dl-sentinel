"""Tests for the Windows portable packaging tool (tools/package_windows.py)."""

import hashlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
import zipfile
from urllib.parse import urlsplit
from unittest import mock
from pathlib import Path
from string import Formatter

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"

sys.path.insert(0, str(TOOLS_DIR))
import package_windows                                  # noqa: E402
import upgrade_install                                  # noqa: E402
from sentinel import http                                # noqa: E402


def write_example_config(target):
    config = json.loads((ROOT / "sentinel_config.example.json").read_text(encoding="utf-8"))
    config["devices"].append({"name": "Example offline room", "monitor": False})
    (target / "sentinel_config.json").write_text(json.dumps(config), encoding="utf-8")
    return config


class WheelIsolationTests(unittest.TestCase):
    def test_old_cached_wheels_cannot_leak_into_the_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            old_wheels = cache / "wheels_win311"
            old_wheels.mkdir(parents=True)
            with zipfile.ZipFile(old_wheels / "example-1.0-py3-none-any.whl", "w") as wheel:
                wheel.writestr("example/removed.py", "old code")
                wheel.writestr("example-1.0.dist-info/METADATA", "Version: 1.0")

            def download(cmd, **kwargs):
                self.assertIn("--require-hashes", cmd)
                self.assertEqual(Path(cmd[-1]).name, "requirements.lock")
                destination = Path(cmd[cmd.index("--dest") + 1])
                with zipfile.ZipFile(destination / "example-2.0-py3-none-any.whl", "w") as wheel:
                    wheel.writestr("example/__init__.py", "current code")
                    wheel.writestr("example-2.0.dist-info/METADATA", "Name: example\nVersion: 2.0")
                sha256 = package_windows._sha256_of(destination / "example-2.0-py3-none-any.whl")
                (root / "requirements.lock").write_text(
                    f"example==2.0 \\\n    --hash=sha256:{sha256}\n", encoding="utf-8")
                expected["example"]["hashes"][:] = [sha256]
                return package_windows.subprocess.CompletedProcess(cmd, 0)

            expected = {"example": {"version": "2.0", "hashes": []}}
            with mock.patch.object(package_windows, "CACHE_DIR", cache), \
                    mock.patch.object(package_windows, "ROOT_DIR", root), \
                    mock.patch.object(package_windows, "locked_requirements", return_value=expected), \
                    mock.patch.object(package_windows.subprocess, "run", side_effect=download):
                package_windows.install_wheels_to_embedded_python(root / "embedded")
            installed = root / "embedded" / "site-packages"
            self.assertEqual((installed / "example" / "__init__.py").read_text(), "current code")
            self.assertFalse((installed / "example" / "removed.py").exists())
            self.assertEqual(
                sorted(p.name for p in installed.glob("*.dist-info")),
                ["example-2.0.dist-info"])


def make_fake_root(root: Path, with_schedule=True):
    """A checkout-shaped directory copy_application_files() can be run over.

    Only the paths that function reads are created; TEMPLATES_DIR is left
    pointing at the real templates, since those are what actually ship.
    """
    (root / "sentinel").mkdir(parents=True)
    (root / "sentinel" / "__init__.py").write_text('__version__ = "9.9.9"\n',
                                                   encoding="utf-8")
    (root / "dl_sentinel.py").write_text("# launcher\n", encoding="utf-8")
    (root / "requirements.txt").write_text("Flask\n", encoding="utf-8")
    (root / "requirements.lock").write_text("# synthetic lock\n", encoding="utf-8")
    (root / "sentinel_config.example.json").write_text('{"devices": []}\n',
                                                       encoding="utf-8")
    (root / "tools").mkdir()
    (root / "tools" / "schedule_sync.py").write_text("# sync\n",
                                                     encoding="utf-8")
    (root / "docs").mkdir()
    if with_schedule:
        schedule = root / "schedule"
        schedule.mkdir()
        (schedule / "classes.csv").write_text("key,name\nspanish-ii,Spanish II\n",
                                              encoding="utf-8")
        (schedule / package_windows.SCHEDULE_METADATA).write_text(json.dumps({
            "exported_at": "2026-09-04T14:03:11",
            "fingerprint": "deadbeef",
            "sentinel_version": "2.3.0",
            "source_host": "DLSENTINEL01",
        }), encoding="utf-8")
        (schedule / ".DS_Store").write_bytes(b"\x00mac clutter")
    return root


class PackagedGuideTests(unittest.TestCase):
    def test_guides_and_operator_links_survive_the_curated_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fake_root(Path(tmp) / "checkout", with_schedule=False)
            shutil.copytree(ROOT / "docs", root / "docs", dirs_exist_ok=True)
            (root / "docs" / "unreviewed_draft.md").write_text("not for release\n")
            target = Path(tmp) / "package"
            target.mkdir()
            with mock.patch.object(package_windows, "ROOT_DIR", root):
                package_windows.copy_application_files(target)
            guides = ("http_boundaries.md", "upgrade_boundaries.md", "zoom_evidence.md",
                             "zoom_migration.md", "room_pair_fallback.md", "call_lifecycle.md",
                             "simulated_school_day.md")
            for name in guides:
                self.assertEqual((target / "docs" / name).read_bytes(),
                                 (root / "docs" / name).read_bytes(), name)
            self.assertFalse((target / "docs" / "unreviewed_draft.md").exists())
            entrypoints = ("agent_mcp.md", "api.md", "runbook.md")
            for entry in entrypoints + guides:
                document = target / "docs" / entry
                links = [urlsplit(link) for link in
                         re.findall(r"\]\(([^)]+)\)", document.read_text(encoding="utf-8"))]
                local_guides = [link.path for link in links if not link.scheme and not link.netloc
                                and link.path.endswith(".md")]
                if entry in entrypoints:
                    self.assertIn("zoom_migration.md", local_guides, entry)
                for linked in local_guides:
                    destination = (document.parent / linked).resolve()
                    self.assertTrue(destination.is_relative_to(target.resolve()),
                                    f"{entry}: {linked} escapes the package")
                    self.assertTrue(destination.is_file(), f"{entry}: {linked}")

    def test_release_evidence_is_optional_but_its_shipped_link_resolves_when_present(self):
        for with_evidence in (False, True):
            with self.subTest(with_evidence=with_evidence), tempfile.TemporaryDirectory() as tmp:
                root = make_fake_root(Path(tmp) / "checkout", with_schedule=False)
                evidence = root / "docs" / "release_evidence.md"
                if with_evidence:
                    evidence.write_text("# Reviewed release evidence\n", encoding="utf-8")
                    (root / "release_checks.md").write_text(
                        "See [release evidence](docs/release_evidence.md).\n", encoding="utf-8")
                target = Path(tmp) / "package"
                target.mkdir()
                with mock.patch.object(package_windows, "ROOT_DIR", root):
                    package_windows.copy_application_files(target)
                shipped = target / "docs" / "release_evidence.md"
                self.assertEqual(shipped.exists(), with_evidence)
                if with_evidence:
                    self.assertEqual(shipped.read_bytes(), evidence.read_bytes())
                    checks = (target / "release_checks.md").read_text(encoding="utf-8")
                    linked = re.findall(r"\]\(([^)]+)\)", checks)[0]
                    self.assertTrue((target / linked).is_file())


class GoldenScheduleTests(unittest.TestCase):
    """The schedule ships as files because sentinel_history.db never can."""

    def _copy(self, with_schedule):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = make_fake_root(Path(tmp.name) / "checkout",
                              with_schedule=with_schedule)
        target = Path(tmp.name) / "package"
        target.mkdir()
        original = package_windows.ROOT_DIR
        package_windows.ROOT_DIR = root
        try:
            package_windows.copy_application_files(target, site_dir=root)
        finally:
            package_windows.ROOT_DIR = original
        return target

    def test_default_build_excludes_site_files_even_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fake_root(Path(tmp) / "checkout")
            (root / "sentinel_config.json").write_text("private")
            (root / "codec_configs").mkdir()
            (root / "codec_configs" / "secret.txt").write_text("private")
            target = Path(tmp) / "package"
            target.mkdir()
            with mock.patch.object(package_windows, "ROOT_DIR", root):
                package_windows.copy_application_files(target)
            self.assertEqual((target / "sentinel_config.json").read_bytes(),
                             (root / "sentinel_config.example.json").read_bytes())
            self.assertFalse((target / "codec_configs").exists())
            self.assertFalse((target / "schedule").exists())

    def test_copy_application_files_ships_the_golden_schedule(self):
        target = self._copy(with_schedule=True)
        shipped = target / package_windows.SCHEDULE_DIR
        self.assertTrue((shipped / "classes.csv").is_file())
        meta = json.loads(
            (shipped / package_windows.SCHEDULE_METADATA).read_text())
        self.assertEqual(meta["fingerprint"], "deadbeef")
        # Mac clutter must not travel to a Windows server.
        self.assertFalse((shipped / ".DS_Store").exists())
        # And the sync tool the launcher calls came with tools/.
        self.assertTrue((target / "tools" / "schedule_sync.py").is_file())

    def test_every_shipped_batch_file_has_crlf_line_endings(self):
        """cmd.exe can miss a `goto` label in an LF-only batch file, and the
        templates are LF in the repository. Mixed endings in one file are
        normalised too, never doubled to CR CR LF."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = make_fake_root(Path(tmp.name) / "checkout", with_schedule=False)
        (root / "tools" / "MIXED.bat").write_bytes(b"@echo off\r\n:here\ngoto :eof\n")
        target = Path(tmp.name) / "package"
        target.mkdir()
        original = package_windows.ROOT_DIR
        package_windows.ROOT_DIR = root
        try:
            package_windows.copy_application_files(target, site_dir=root)
        finally:
            package_windows.ROOT_DIR = original
        shipped = sorted(target.rglob("*.bat"))
        self.assertEqual(
            {bat.name for bat in shipped},
            set(package_windows.LAUNCHERS) | {"MIXED.bat"})
        for bat in shipped:
            data = bat.read_bytes()
            self.assertNotIn(b"\r\r", data, bat.name)
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), bat.name)
        self.assertEqual((target / "tools" / "MIXED.bat").read_bytes(),
                         b"@echo off\r\n:here\r\ngoto :eof\r\n")

    def test_a_checkout_with_no_schedule_still_packages(self):
        """True of every build until the first export is taken and
        committed, so it must not be an error."""
        target = self._copy(with_schedule=False)
        self.assertFalse((target / package_windows.SCHEDULE_DIR).exists())
        self.assertTrue((target / "dl_sentinel.py").is_file())

    def test_a_stale_schedule_in_the_build_directory_is_replaced(self):
        """dist/ is reused between builds; a class deleted from the repo
        must not survive in the package as a leftover file."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        target = Path(tmp.name) / "package"
        stale = target / package_windows.SCHEDULE_DIR
        stale.mkdir(parents=True)
        (stale / "classes.csv").write_text("old\n", encoding="utf-8")
        root = make_fake_root(Path(tmp.name) / "checkout")
        original = package_windows.ROOT_DIR
        package_windows.ROOT_DIR = root
        try:
            exported_at = package_windows.copy_golden_schedule(target, site_dir=root)
        finally:
            package_windows.ROOT_DIR = original
        self.assertEqual(exported_at, "2026-09-04T14:03:11")
        self.assertIn("Spanish II", (stale / "classes.csv").read_text())

    def test_unreadable_metadata_does_not_fail_the_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            schedule = Path(tmp)
            self.assertEqual(package_windows.read_schedule_metadata(schedule), {})
            (schedule / package_windows.SCHEDULE_METADATA).write_text(
                "not json", encoding="utf-8")
            self.assertEqual(package_windows.read_schedule_metadata(schedule), {})


class PackageWindowsUnitTests(unittest.TestCase):
    def test_sha256_of_computes_correct_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            test_file = Path(tmp) / "sample.txt"
            content = b"DL Sentinel standalone package test payload"
            test_file.write_bytes(content)
            expected = hashlib.sha256(content).hexdigest()
            self.assertEqual(package_windows._sha256_of(test_file), expected)

    def test_checksums_cover_what_the_release_publishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            paths = {"OUTPUT_ZIP": tmp / "DLSentinel-Windows.zip",
                     "EMAILSAFE_ZIP": tmp / "DLSentinel-Windows-emailsafe.zip",
                     "OUTPUT_MANIFEST": tmp / "DLSentinel-Windows.manifest.json",
                     "OUTPUT_SUMS": tmp / "SHA256SUMS.txt"}
            for i, name in enumerate(("OUTPUT_ZIP", "EMAILSAFE_ZIP",
                                      "OUTPUT_MANIFEST")):
                paths[name].write_bytes(b"payload %d" % i)
            with mock.patch.multiple(package_windows, **paths), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                package_windows.write_checksums()
            raw = paths["OUTPUT_SUMS"].read_bytes()
        self.assertNotIn(b"\r", raw)
        lines = raw.decode().splitlines()
        self.assertEqual(lines, [
            f"{hashlib.sha256(b'payload %d' % i).hexdigest()}  {name}"
            for i, name in enumerate(("DLSentinel-Windows.zip",
                                      "DLSentinel-Windows-emailsafe.zip",
                                      "DLSentinel-Windows.manifest.json"))])

    def test_manual_package_workflow_checks_the_manifest_and_sums(self):
        workflow = (Path(__file__).resolve().parent.parent / ".github"
                    / "workflows" / "release.yml").read_text("utf-8")
        for name in ("dist/DLSentinel-Windows.zip",
                     "dist/DLSentinel-Windows.manifest.json",
                     "dist/SHA256SUMS.txt"):
            self.assertIn(name, workflow)

    def test_curated_docs_manifest_matches_existing_files(self):
        self.assertGreater(len(package_windows.CURATED_DOCS), 3)
        docs_dir = ROOT / "docs"
        for doc_name in package_windows.CURATED_DOCS:
            doc_path = docs_dir / doc_name
            root_path = ROOT / doc_name
            exists = doc_path.exists() or root_path.exists()
            self.assertTrue(exists, f"Curated doc {doc_name} is missing from both docs/ and repo root")

    def test_every_launcher_has_a_template_and_ships_as_bat(self):
        """A launcher named here but missing from templates/ would fail the
        build; one that is not a .bat would skip the email-safe rename and
        arrive as an attachment the district's mail filter drops."""
        self.assertIn("UPGRADE_DLSENTINEL.bat", package_windows.LAUNCHERS)
        for launcher in package_windows.LAUNCHERS:
            self.assertTrue(launcher.endswith(".bat"), launcher)
            template = TOOLS_DIR / "templates" / launcher
            self.assertTrue(template.is_file(),
                            f"Launcher {launcher} has no template")

    def test_the_upgrader_ships_with_the_package(self):
        """UPGRADE_DLSENTINEL.bat calls tools/upgrade_install.py, so the
        launcher is inert if the tool is ever excluded from tools/."""
        self.assertNotIn("upgrade_install.py", package_windows.TOOLS_EXCLUDED)
        self.assertTrue((TOOLS_DIR / "upgrade_install.py").is_file())
        launcher = (TOOLS_DIR / "templates" / "UPGRADE_DLSENTINEL.bat").read_text()
        self.assertIn("upgrade_install.py", launcher)

    def test_the_update_guide_ships_filled_in_and_ascii_only(self):
        """The guide is the entry point an operator reads before touching a
        running server, so the same two rules as the notes apply: no
        unrendered placeholder, and nothing Notepad cannot show during a
        maintenance window."""
        template = (TOOLS_DIR / "templates" / package_windows.UPDATE_GUIDE)
        self.assertTrue(template.is_file(), package_windows.UPDATE_GUIDE)
        text = template.read_text(encoding="utf-8")
        text.encode("ascii")
        # Every field write_update_guide() injects, and no other: an unknown
        # placeholder would raise KeyError mid-build.
        self.assertEqual(
            {name for _, name, _, _ in Formatter().parse(text) if name},
            {"version", "commit", "built_at", "device_count",
             "exported_at", "fingerprint"})

    def test_the_update_guide_covers_all_three_push_steps(self):
        """The guide exists because an update is up to three steps performed
        by three different things. If it ever stops naming one of them, an
        operator following it start-to-finish silently skips that step."""
        text = (TOOLS_DIR / "templates"
                / package_windows.UPDATE_GUIDE).read_text(encoding="utf-8")
        # The code step, the config step, the schedule step.
        self.assertIn("UPGRADE_DLSENTINEL.bat", text)
        self.assertIn("SYNC_SCHEDULE.bat", text)
        self.assertIn("sentinel_config.json", text)
        # And the hand-off to the long form of the two it does not spell out.
        self.assertIn(package_windows.CONFIG_PUSH_NOTE, text)
        self.assertIn(package_windows.SCHEDULE_PUSH_NOTE, text)
        # The drift refusal is the one schedule outcome that stops a window
        # dead, so the guide has to say it is expected and not force past it.
        self.assertIn("--force", text)

    def test_the_update_guide_renders_the_build_config_and_export(self):
        """All three identities in one header: which build, which device
        list, which schedule. They are what an operator checks the server
        against afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            config = write_example_config(target)
            (target / package_windows.SCHEDULE_DIR).mkdir()
            (target / package_windows.SCHEDULE_DIR
             / package_windows.SCHEDULE_METADATA).write_text(json.dumps({
                 "exported_at": "2026-09-04T14:03:11",
                 "fingerprint": "abc123def456",
             }), encoding="utf-8")
            package_windows.write_update_guide(
                target, {"version": "9.9.9", "commit": "abc1234",
                         "built_at": "2026-01-01T00:00:00Z"})
            rendered = (target / package_windows.UPDATE_GUIDE).read_text(
                encoding="utf-8")
        self.assertIn("9.9.9", rendered)
        self.assertIn("abc1234", rendered)
        self.assertIn("2026-09-04T14:03:11", rendered)
        self.assertIn("abc123def456", rendered)
        self.assertNotIn("{", rendered)
        devices = [d for d in config["devices"] if isinstance(d, dict)]
        self.assertIn(f"{len(devices)} devices", rendered)

    def test_the_update_guide_says_so_when_no_schedule_shipped(self):
        """A checkout with no schedule/ still has to produce a guide whose
        schedule step reads as "nothing to push", not one with a blank where
        the export date belongs."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            write_example_config(target)
            package_windows.write_update_guide(
                target, {"version": "9.9.9", "commit": None,
                         "built_at": "2026-01-01T00:00:00Z"})
            rendered = (target / package_windows.UPDATE_GUIDE).read_text(
                encoding="utf-8")
        # Twice in the header, once where the guide tells the operator that
        # those two lines mean the schedule step does not apply.
        self.assertEqual(rendered.count(package_windows.NO_SCHEDULE), 3)
        self.assertIn("no git", rendered)
        self.assertNotIn("{", rendered)

    def test_the_update_guide_and_config_note_agree_on_the_device_count(self):
        """Both quote it, from the same packaged config. If they ever
        disagreed, an operator comparing the dashboard against the wrong one
        would conclude the config push failed when it had not."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            config = write_example_config(target)
            stamp = {"version": "9.9.9", "commit": "abc1234",
                     "built_at": "2026-01-01T00:00:00Z"}
            package_windows.write_update_guide(target, stamp)
            package_windows.write_config_push_note(target, stamp)
            guide = (target / package_windows.UPDATE_GUIDE).read_text(
                encoding="utf-8")
            note = (target / package_windows.CONFIG_PUSH_NOTE).read_text(
                encoding="utf-8")
        devices = [d for d in config["devices"] if isinstance(d, dict)]
        self.assertIn(f"{len(devices)} devices", guide)
        self.assertIn(f"{len(devices)} devices", note)

    def test_the_emailsafe_readme_sends_the_operator_to_the_guide(self):
        """READ_ME_FIRST.txt is the first file the recipient of the mailed
        package opens. An upgrade that starts anywhere other than the guide
        is one that can miss the config or schedule step."""
        note = package_windows.EMAILSAFE_NOTE.format(renames="    X\n")
        note.encode("ascii")
        self.assertIn(package_windows.UPDATE_GUIDE, note)
        self.assertLess(note.index(package_windows.UPDATE_GUIDE),
                        note.index(package_windows.CONFIG_PUSH_NOTE))

    def test_the_config_push_note_ships_filled_in_and_ascii_only(self):
        """The by-hand config swap is the one deployment step the upgrader
        deliberately refuses to do (PRESERVED), so the procedure travels in
        the package. An unrendered placeholder or a stale room list is worse
        than no note, and a non-ASCII character in a file opened in Notepad
        during a maintenance window is a needless way to lose a reader."""
        template = (TOOLS_DIR / "templates"
                    / package_windows.CONFIG_PUSH_NOTE)
        self.assertTrue(template.is_file(), package_windows.CONFIG_PUSH_NOTE)
        text = template.read_text(encoding="utf-8")
        text.encode("ascii")
        # Every field write_config_push_note() injects, and no other: an
        # unknown placeholder would raise KeyError mid-build.
        self.assertEqual(
            {name for _, name, _, _ in Formatter().parse(text) if name},
            {"version", "commit", "built_at", "device_count", "monitor_off"})
        # The trap the note exists to warn about has to be named in it.
        self.assertIn("monitor", text)
        self.assertIn("sentinel_config.json", text)

    def test_the_config_push_note_lists_unmonitored_devices(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            config = write_example_config(target)
            package_windows.write_config_push_note(
                target, {"version": "9.9.9", "commit": "abc1234",
                         "built_at": "2026-01-01T00:00:00Z"})
            rendered = (target / package_windows.CONFIG_PUSH_NOTE).read_text(
                encoding="utf-8")
        self.assertIn("9.9.9", rendered)
        self.assertIn("abc1234", rendered)
        self.assertNotIn("{", rendered)
        devices = [d for d in config["devices"] if isinstance(d, dict)]
        self.assertIn(f"{len(devices)} devices", rendered)
        for device in devices:
            if not device.get("monitor", True):
                self.assertIn(device["name"], rendered)

    def test_the_schedule_sync_launcher_calls_the_tool_and_asks_for_yes(self):
        """SYNC_SCHEDULE.bat is the only thing in the package that writes to
        the schedule, so the two properties that matter are that it runs the
        dry run first and that nothing is applied without a typed YES."""
        self.assertIn("SYNC_SCHEDULE.bat", package_windows.LAUNCHERS)
        self.assertNotIn("schedule_sync.py", package_windows.TOOLS_EXCLUDED)
        self.assertTrue((TOOLS_DIR / "schedule_sync.py").is_file())
        launcher = (TOOLS_DIR / "templates" / "SYNC_SCHEDULE.bat").read_text()
        self.assertIn(r'"tools\schedule_sync.py" --target "%TARGET%"', launcher)
        self.assertIn(
            r'"tools\schedule_sync.py" --target "%TARGET%" --apply', launcher)
        # The plan runs before the prompt, and --apply after it.
        self.assertLess(launcher.index("schedule_sync.py"),
                        launcher.index("CONFIRM=Type YES"))
        self.assertLess(launcher.index("CONFIRM=Type YES"),
                        launcher.index("--apply"))
        # The install's own runtime, as the other launchers use.
        self.assertIn(r'".\python_embed\python.exe"', launcher)

    def test_the_schedule_push_note_ships_filled_in_and_ascii_only(self):
        """The schedule apply is the second deployment step the upgrader
        deliberately will not perform, so the procedure travels in the
        package. Same rules as the config note: no unrendered placeholder,
        no character Notepad cannot show during a maintenance window."""
        template = (TOOLS_DIR / "templates"
                    / package_windows.SCHEDULE_PUSH_NOTE)
        self.assertTrue(template.is_file(), package_windows.SCHEDULE_PUSH_NOTE)
        text = template.read_text(encoding="utf-8")
        text.encode("ascii")
        self.assertEqual(
            {name for _, name, _, _ in Formatter().parse(text) if name},
            {"version", "commit", "built_at", "exported_at", "fingerprint"})
        # The three facts the note exists to carry.
        self.assertIn("SYNC_SCHEDULE.bat", text)
        self.assertIn("sentinel_history.db", text)
        self.assertIn("--force", text)

    def test_the_schedule_push_note_renders_the_shipped_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            (target / package_windows.SCHEDULE_DIR).mkdir()
            (target / package_windows.SCHEDULE_DIR
             / package_windows.SCHEDULE_METADATA).write_text(json.dumps({
                 "exported_at": "2026-09-04T14:03:11",
                 "fingerprint": "abc123def456",
                 "sentinel_version": "2.3.0",
                 "source_host": "DLSENTINEL01",
             }), encoding="utf-8")
            package_windows.write_schedule_push_note(
                target, {"version": "9.9.9", "commit": "abc1234",
                         "built_at": "2026-01-01T00:00:00Z"})
            rendered = (target / package_windows.SCHEDULE_PUSH_NOTE).read_text(
                encoding="utf-8")
        self.assertIn("9.9.9", rendered)
        self.assertIn("abc1234", rendered)
        self.assertIn("2026-09-04T14:03:11", rendered)
        self.assertIn("abc123def456", rendered)
        self.assertNotIn("{", rendered)

    def test_the_schedule_push_note_says_so_when_no_schedule_shipped(self):
        """Every build before the first export takes this path. It must
        produce a note that says plainly that there is nothing to push,
        not one with an empty line where the export date belongs."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            package_windows.write_schedule_push_note(
                target, {"version": "9.9.9", "commit": None,
                         "built_at": "2026-01-01T00:00:00Z"})
            rendered = (target / package_windows.SCHEDULE_PUSH_NOTE).read_text(
                encoding="utf-8")
        self.assertEqual(rendered.count(package_windows.NO_SCHEDULE), 3)
        self.assertIn("no git", rendered)
        self.assertNotIn("{", rendered)

    def test_launchers_upgrader_and_watchdog_agree_on_the_service_port(self):
        """The deployment runs on 8090. The start/stop launchers, the
        upgrader's still-running guard, and the watchdog's default URL all
        name that port independently — one of them left on 8080 means a
        launcher that starts a service its own tooling cannot see."""
        start = (TOOLS_DIR / "templates" / "START_DLSENTINEL.bat").read_text()
        stop = (TOOLS_DIR / "templates" / "STOP_DLSENTINEL.bat").read_text()
        upgrader = (TOOLS_DIR / "upgrade_install.py").read_text()
        watchdog = (TOOLS_DIR / "watchdog.py").read_text()
        self.assertIn("--port 8090", start)
        self.assertIn("--port 8090", stop)
        self.assertIn("SERVICE_PORT = 8090", upgrader)
        self.assertIn("127.0.0.1:8090/healthz", watchdog)
        for name, text in (("START", start), ("STOP", stop)):
            self.assertNotIn("8080", text,
                             f"{name} launcher still references port 8080")

    def test_start_never_launches_a_second_copy(self):
        """A second copy polls, dials and syncs alongside the first. START
        checks the port before it launches anything."""
        start = (TOOLS_DIR / "templates" / "START_DLSENTINEL.bat").read_text()
        port_check = start.index('netstat -aon | findstr ":8090"')
        self.assertLess(port_check, start.index("schtasks /run"))
        self.assertLess(port_check, start.index('dl_sentinel.py" --host'))

    def test_start_runs_the_boot_task_where_there_is_one(self):
        """On the server Sentinel runs from the task INSTALL_BOOT_TASK.bat
        registers, as SYSTEM. START, the installer and the upgrader must name
        the same task and the same wrapper, or START opens a windowed copy
        beside the task's and the upgrade offers the wrapper up for deletion."""
        start = (TOOLS_DIR / "templates" / "START_DLSENTINEL.bat").read_text()
        installer = (TOOLS_DIR / "INSTALL_BOOT_TASK.bat").read_text()
        self.assertIn("$TaskName  = 'DL Sentinel'", installer)
        self.assertIn('set "TASK=DL Sentinel"', start)
        self.assertIn('schtasks /run /tn "%TASK%"', start)
        self.assertIn("'RUN_AT_BOOT.bat'", installer)
        self.assertIn('if exist "RUN_AT_BOOT.bat"', start)
        self.assertIn("sentinel_log.prev.txt", installer)
        for name in ("RUN_AT_BOOT.bat", "sentinel_log.txt",
                     "sentinel_log.prev.txt"):
            self.assertIn(name, upgrade_install.PRESERVED)
        # The task is SYSTEM's: running it takes an elevated prompt, and
        # the elevation comes before the run.
        task_part = start[start.index(":start_task"):]
        self.assertLess(task_part.index("-Verb RunAs"),
                        task_part.index("schtasks /run"))

    def test_stop_elevates_and_only_reports_a_stop_it_saw(self):
        """A SYSTEM process cannot be ended from an unelevated prompt, and
        the old launcher said "Stopped" whatever taskkill answered."""
        stop = (TOOLS_DIR / "templates" / "STOP_DLSENTINEL.bat").read_text()
        self.assertLess(stop.index("-Verb RunAs"), stop.index("stop_service.py"))
        self.assertNotIn("taskkill", stop)
        after_stop = stop[stop.index("stop_service.py"):]
        self.assertIn("if errorlevel 1", after_stop)
        self.assertIn("exit /b 1", after_stop)
        self.assertNotIn("has stopped", after_stop)  # only the verified helper may say this

    def test_tools_excluded_and_patterns(self):
        self.assertIn("package_windows.py", package_windows.TOOLS_EXCLUDED)
        self.assertIn("sandbox_server.py", package_windows.TOOLS_EXCLUDED)
        self.assertIn("sandbox_showcase.py", package_windows.TOOLS_EXCLUDED)
        # CI only: it registers the real task names (#583 C3).
        self.assertIn("ci_upgrade_e2e.py", package_windows.TOOLS_EXCLUDED)
        ignored = package_windows.TOOLS_IGNORE(str(TOOLS_DIR), ["__pycache__", "script.pyc", "valid_tool.py"])
        self.assertIn("__pycache__", ignored)
        self.assertIn("script.pyc", ignored)
        self.assertNotIn("valid_tool.py", ignored)

    def test_download_file_validates_hash_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "downloaded.zip"
            payload = b"mock zip payload"
            expected_hash = hashlib.sha256(payload).hexdigest()

            class FakeResponse(io.BytesIO):
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    self.close()

            orig_urlopen = http.urlopen
            try:
                http.urlopen = lambda req, data=None, timeout=None, context=None: FakeResponse(payload)
                result = package_windows.download_file("https://example.com/file.zip", dest, sha256=expected_hash)
                self.assertEqual(result, dest)
                self.assertTrue(dest.exists())
                self.assertEqual(dest.read_bytes(), payload)
            finally:
                http.urlopen = orig_urlopen

    def test_download_file_fails_on_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "bad.zip"
            payload = b"actual payload"
            wrong_hash = "0000000000000000000000000000000000000000000000000000000000000000"

            class FakeResponse(io.BytesIO):
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    self.close()

            orig_urlopen = http.urlopen
            try:
                http.urlopen = lambda req, data=None, timeout=None, context=None: FakeResponse(payload)
                with self.assertRaises(SystemExit) as ctx:
                    package_windows.download_file("https://example.com/file.zip", dest, sha256=wrong_hash)
                self.assertIn("mismatch", str(ctx.exception).lower())
            finally:
                http.urlopen = orig_urlopen


class UpgradePiecesShipTests(unittest.TestCase):
    """Agent-driven upgrades (#551): what a package needs on the server."""

    def test_patches_checks_and_the_updater_tools_ship(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = make_fake_root(Path(tmp.name) / "checkout")
        (root / "config_patches").mkdir()
        (root / "config_patches" / "2.12.0.json").write_text("{}")
        (root / "release_checks.md").write_text("1. check\n")
        for name in ("remote_upgrade.py", "INSTALL_UPDATER_TASK.bat",
                     "RECOVER_DLSENTINEL.bat", "compact_database.py"):
            (root / "tools" / name).write_text("x\n")
        target = Path(tmp.name) / "package"
        target.mkdir()
        original = package_windows.ROOT_DIR
        package_windows.ROOT_DIR = root
        try:
            package_windows.copy_application_files(target, site_dir=root)
        finally:
            package_windows.ROOT_DIR = original
        self.assertTrue((target / "config_patches" / "2.12.0.json").is_file())
        self.assertTrue((target / "release_checks.md").is_file())
        for name in ("remote_upgrade.py", "INSTALL_UPDATER_TASK.bat",
                     "RECOVER_DLSENTINEL.bat", "compact_database.py"):
            self.assertTrue((target / "tools" / name).is_file(), name)
        self.assertEqual(
            (target / "tools" / "RECOVER_DLSENTINEL.bat").read_bytes(), b"x\r\n")

    def test_the_manifest_describes_the_zip(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        zip_path = Path(tmp.name) / "p.zip"
        zip_path.write_bytes(b"zip bytes")
        out = Path(tmp.name) / "p.manifest.json"
        with mock.patch.object(package_windows, "OUTPUT_ZIP", zip_path), \
                mock.patch.object(package_windows, "OUTPUT_MANIFEST", out):
            package_windows.write_manifest(
                {"version": "2.12.0", "commit": "abc1234", "dirty": False,
                 "built_at": "2026-12-03T20:00:00Z"})
        manifest = json.loads(out.read_text())
        self.assertEqual(manifest["size"], 9)
        self.assertEqual(manifest["sha256"],
                         hashlib.sha256(b"zip bytes").hexdigest())
        self.assertEqual(manifest["version"], "2.12.0")


if __name__ == "__main__":
    unittest.main()
