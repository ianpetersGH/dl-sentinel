#!/usr/bin/env python3
"""Build dist/DLSentinel-Windows.zip: DL Sentinel, an embedded Windows Python,
its dependencies, config, launchers and docs. Also builds the email-safe copy
with .bat launchers suffixed .txt.

Usage:
    python tools/package_windows.py
"""

import hashlib
import json
import shutil
import ssl
import sys
import tempfile
import urllib.error
import zipfile
from datetime import datetime, timezone
from pathlib import Path
import argparse
import subprocess

PYTHON_EMBED_URL = "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip"
PYTHON_ZIP_NAME = "python-3.11.9-embed-amd64.zip"
# Pinned so the shipped runtime is verified even without TLS trust.
PYTHON_ZIP_SHA256 = "009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b"

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from sentinel.http import call  # noqa: E402
from tools.runtime_inventory import (canonical_name, distribution_metadata,  # noqa: E402
                                     locked_requirements, runtime_files, verify)
CACHE_DIR = ROOT_DIR / "tools" / ".cache"
BUILD_DIR = ROOT_DIR / "dist" / "DLSentinel-Windows"
OUTPUT_ZIP = ROOT_DIR / "dist" / "DLSentinel-Windows.zip"
# Beside the zip: what upgrade_prepare checks the upload against (#551).
OUTPUT_MANIFEST = ROOT_DIR / "dist" / "DLSentinel-Windows.manifest.json"
EMAILSAFE_ZIP = ROOT_DIR / "dist" / "DLSentinel-Windows-emailsafe.zip"
# sha256sum format, attached to the GitHub release beside the zips (#583).
OUTPUT_SUMS = ROOT_DIR / "dist" / "SHA256SUMS.txt"
TEMPLATES_DIR = ROOT_DIR / "tools" / "templates"

CURATED_DOCS = [
    "README.md",
    "one_pager.md",
    "how_to_use.md",
    "runbook.md",
    "configuration.md",
    "api.md",
    "agent_mcp.md",
    "developer_guide.md",
    "decisions.md",
    "windows_deployment_guide.md",
    "http_boundaries.md",
    "upgrade_boundaries.md",
    "zoom_evidence.md",
    "zoom_migration.md",
    "room_pair_fallback.md",
    "call_lifecycle.md",
    "simulated_school_day.md",
]
# The release branch supplies its reconciled evidence ledger. Implementation
# checkouts can still build before that release-only document exists.
OPTIONAL_CURATED_DOCS = ["release_evidence.md"]

# tools/ ships whole, so a tool a doc names is never missing; these are the
# developer-only exceptions.
TOOLS_EXCLUDED = {"package_windows.py", "sandbox_server.py", "sandbox_showcase.py",
                  "ci_upgrade_e2e.py"}

# Shipped to the package root; build_emailsafe_zip() renames every .bat.
LAUNCHERS = [
    "START_DLSENTINEL.bat",
    "STOP_DLSENTINEL.bat",
    "UPGRADE_DLSENTINEL.bat",
    "SYNC_SCHEDULE.bat",
]
# Update notes shipped to the package root. UPDATE_GUIDE is the entry point;
# the other two cover the config and schedule steps the upgrader won't do.
UPDATE_GUIDE = "UPDATE_GUIDE.txt"
CONFIG_PUSH_NOTE = "UPGRADE_WITH_CONFIG_CHANGE.txt"
SCHEDULE_PUSH_NOTE = "UPGRADE_WITH_SCHEDULE_CHANGE.txt"

# Private schedule export, only included on explicit request.
SCHEDULE_DIR = "schedule"
SCHEDULE_METADATA = "EXPORTED_FROM.json"   # sentinel/schedule_files.py owns the name
NO_SCHEDULE = "no schedule shipped"
TOOLS_IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.pyc", "*.pyo", ".DS_Store", ".cache", "templates"
)


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(url: str, dest: Path, sha256: str = None) -> Path:
    """Download url to dest, verifying `sha256` (on every path, including
    the cache) when given. Verified TLS is tried first."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        print(f"[DOWNLOAD] Downloading {url} ...")
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
        try:
            _, _, body = call("GET", url, headers=headers, timeout=60,
                              max_bytes=100 * 1024 * 1024)
        except urllib.error.URLError as e:
            if not (isinstance(e.reason, ssl.SSLCertVerificationError) and sha256):
                raise
            print("[WARN] TLS verification unavailable on this host; "
                  "relying on the pinned SHA-256 instead.")
            _, _, body = call("GET", url, headers=headers, timeout=60,
                              verify=False, max_bytes=100 * 1024 * 1024)
        dest.write_bytes(body)
        print(f"[DOWNLOAD] Saved to {dest}")
    else:
        print(f"[CACHE] Using cached file: {dest.name}")

    if sha256:
        actual = _sha256_of(dest)
        if actual != sha256:
            dest.unlink()
            sys.exit(f"[ERROR] {dest.name} SHA-256 mismatch: expected {sha256}, "
                     f"got {actual}. File deleted; re-run to download again.")
        print(f"[VERIFY] SHA-256 OK for {dest.name}")
    return dest


def prepare_embedded_python(target_dir: Path):
    """Download and extract Windows embedded Python, enabling site-packages."""
    python_zip = download_file(PYTHON_EMBED_URL, CACHE_DIR / PYTHON_ZIP_NAME,
                               sha256=PYTHON_ZIP_SHA256)
    embed_dir = target_dir / "python_embed"
    embed_dir.mkdir(parents=True, exist_ok=True)

    print("[EXTRACT] Extracting embedded Python...")
    with zipfile.ZipFile(python_zip, "r") as zip_ref:
        zip_ref.extractall(embed_dir)

    # Enable import site and site-packages in python311._pth
    pth_file = embed_dir / "python311._pth"
    if pth_file.exists():
        content = pth_file.read_text()
        content = content.replace("#import site", "import site")
        # ._pth mode skips the script directory; list the app root (..).
        if "\n..\n" not in content:
            content = content.replace("\n.\n", "\n.\n..\n", 1)
        if "site-packages" not in content:
            content += "\nsite-packages\n"
        pth_file.write_text(content)
        print("[CONFIG] Enabled site-packages and app root in python311._pth")

    return embed_dir


def install_wheels_to_embedded_python(embed_dir: Path):
    """Verify the complete locked wheel set before extracting any dependency."""
    site_packages = embed_dir / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)

    req_file = ROOT_DIR / "requirements.lock"
    expected = locked_requirements(req_file)
    print("[PIPDOWNLOAD] Fetching Windows binary wheels for requirements...")

    # pip keeps its own download cache; only this resolution belongs in the ZIP.
    with tempfile.TemporaryDirectory(prefix="dlsentinel-wheels-") as tmp:
        wheels_dir = Path(tmp)
        cmd = [
            sys.executable, "-m", "pip", "download",
            "--platform", "win_amd64",
            "--python-version", "311",
            "--implementation", "cp", "--abi", "cp311",
            "--only-binary=:all:",
            "--require-hashes",
            "--dest", str(wheels_dir),
            "-r", str(req_file)
        ]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"[ERROR] pip download failed:\n{res.stderr}")
            sys.exit(1)

        inventory = []
        found = set()
        for whl in sorted(wheels_dir.glob("*.whl")):
            with zipfile.ZipFile(whl) as wheel:
                metadata = [n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")]
                if len(metadata) != 1:
                    raise ValueError(f"invalid wheel metadata: {whl.name}")
                name, version = distribution_metadata(wheel.read(metadata[0]).decode("utf-8"))
                pin = expected.get(name)
                sha256 = _sha256_of(whl)
                if (not pin or name in found or version != pin["version"]
                        or sha256 not in pin["hashes"]):
                    raise ValueError(f"wheel not in reviewed lock: {whl.name}")
                for member in wheel.namelist():
                    if ("\\" in member or ":" in member or member.startswith("/")
                            or ".." in Path(member).parts):
                        raise ValueError(f"unsafe wheel path: {whl.name}")
                    if any(part.endswith(".data") for part in Path(member).parts):
                        raise ValueError(f"wheel requires unsupported installation scheme: {whl.name}")
                found.add(canonical_name(name))
                inventory.append({"filename": whl.name, "name": name,
                                  "version": version, "sha256": sha256})
        if found != set(expected):
            raise ValueError("downloaded wheel set differs from reviewed lock")
        print("[EXTRACT] Installing binary wheels into site-packages...")
        for whl in sorted(wheels_dir.glob("*.whl")):
            with zipfile.ZipFile(whl, "r") as zip_ref:
                zip_ref.extractall(site_packages)
    print(f"[OK] Dependencies installed into {site_packages.name}")
    return inventory


def write_runtime_inventory(target_dir, wheels):
    inventory = {"schema": 1,
                 "python_archive": {"filename": PYTHON_ZIP_NAME,
                                    "sha256": PYTHON_ZIP_SHA256},
                 "lock_sha256": _sha256_of(target_dir / "requirements.lock"),
                 "wheels": wheels,
                 "files": runtime_files(target_dir / "python_embed")}
    (target_dir / "runtime_inventory.json").write_text(
        json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    verify(target_dir)
    return inventory


def windows_line_endings(target_dir: Path):
    """Rewrite every .bat in the package with CRLF line endings.

    The templates are LF in the repository. cmd.exe reads a batch file in
    blocks and can miss a label in an LF-only file, so a `goto` lands in the
    wrong place or nowhere. Converting here, rather than trusting each
    checkout's git settings, makes every build ship the same bytes."""
    for bat in sorted(target_dir.rglob("*.bat")):
        data = bat.read_bytes()
        crlf = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        if crlf != data:
            bat.write_bytes(crlf)


def copy_application_files(target_dir: Path, site_dir=None):
    """Copy sentinel/ package, launchers, config, and documentation."""
    print("[COPY] Copying application source files...")

    # Copy sentinel/ package
    dest_sentinel = target_dir / "sentinel"
    if dest_sentinel.exists():
        shutil.rmtree(dest_sentinel)
    shutil.copytree(
        ROOT_DIR / "sentinel",
        dest_sentinel,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
    )

    # Copy root files
    shutil.copy2(ROOT_DIR / "dl_sentinel.py", target_dir / "dl_sentinel.py")
    shutil.copy2(ROOT_DIR / "requirements.txt", target_dir / "requirements.txt")
    shutil.copy2(ROOT_DIR / "requirements.lock", target_dir / "requirements.lock")
    shutil.copy2(ROOT_DIR / "sentinel_config.example.json", target_dir / "sentinel_config.example.json")

    # Default sentinel_config.json
    if site_dir is not None and (site_dir / "sentinel_config.json").is_file():
        shutil.copy2(site_dir / "sentinel_config.json", target_dir / "sentinel_config.json")
    else:
        shutil.copy2(ROOT_DIR / "sentinel_config.example.json", target_dir / "sentinel_config.json")

    # Copy batch launchers
    for launcher in LAUNCHERS:
        shutil.copy2(TEMPLATES_DIR / launcher, target_dir / launcher)

    # Copy operator tools (sentinel/ sits beside them, as in the repo)
    dest_tools = target_dir / "tools"
    if dest_tools.exists():
        shutil.rmtree(dest_tools)
    shutil.copytree(ROOT_DIR / "tools", dest_tools, ignore=TOOLS_IGNORE)
    for name in TOOLS_EXCLUDED:
        (dest_tools / name).unlink(missing_ok=True)
    print(f"  - Included {len(list(dest_tools.glob('*.py')))} operator tools")
    windows_line_endings(target_dir)

    # Copy the codec config baseline the drift check compares against
    dest_baseline = target_dir / "codec_configs"
    if dest_baseline.exists():
        shutil.rmtree(dest_baseline)
    if site_dir is not None and (site_dir / "codec_configs").is_dir():
        shutil.copytree(
            site_dir / "codec_configs",
            dest_baseline,
            ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
        )
        print("  - Included codec config baseline")

    copy_golden_schedule(target_dir, site_dir)

    # Agent-driven upgrades (#551): the config patches every upgrade
    # applies, and the release's own post-upgrade checks.
    dest_patches = target_dir / "config_patches"
    if dest_patches.exists():
        shutil.rmtree(dest_patches)
    if (ROOT_DIR / "config_patches").exists():
        shutil.copytree(ROOT_DIR / "config_patches", dest_patches,
                        ignore=shutil.ignore_patterns(".DS_Store"))
    if (ROOT_DIR / "release_checks.md").exists():
        shutil.copy2(ROOT_DIR / "release_checks.md",
                     target_dir / "release_checks.md")

    # Copy curated docs
    docs_dir = target_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    for doc_name in CURATED_DOCS + OPTIONAL_CURATED_DOCS:
        src = ROOT_DIR / "docs" / doc_name if (ROOT_DIR / "docs" / doc_name).exists() else ROOT_DIR / doc_name
        if src.exists():
            shutil.copy2(src, docs_dir / doc_name)
            print(f"  - Included doc: {doc_name}")


def read_schedule_metadata(schedule_dir: Path):
    """`EXPORTED_FROM.json` as a dict; `{}` if it is absent or unreadable."""
    try:
        return json.loads(
            (schedule_dir / SCHEDULE_METADATA).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def copy_golden_schedule(target_dir: Path, site_dir=None):
    """Copy the explicitly selected private `schedule/` into the package, if it has one.

    The schedule travels as CSVs, never as a database; applying it is a
    separate step. Returns the export's `exported_at`, or None.
    """
    source = site_dir / SCHEDULE_DIR if site_dir else None
    dest = target_dir / SCHEDULE_DIR
    if dest.exists():
        shutil.rmtree(dest)
    if source is None or not source.is_dir():
        print("  - No schedule/ in the repo; package ships without one")
        return None
    shutil.copytree(
        source, dest,
        ignore=shutil.ignore_patterns(".DS_Store", "__pycache__"))
    exported_at = read_schedule_metadata(dest).get("exported_at", "unknown")
    print(f"  - Included golden schedule (exported {exported_at})")
    return exported_at


def build_db_layout():
    """The layout fingerprint of a fresh database built by this code
    (#583): upgrade_prepare compares it with the running build's to say
    whether a release changes the database layout. None if it cannot be
    worked out; the advisory then reads unknown."""
    from sentinel.upgrade.dblayout import fresh_layout
    try:
        return fresh_layout()
    except Exception as e:                    # advisory only
        print(f"  - Could not fingerprint the database layout: {e}")
        return None


def write_build_stamp(target_dir: Path):
    """Stamp the package with its version, commit and build instant, which
    the dashboard and /healthz report."""
    version = "unknown"
    init_text = (ROOT_DIR / "sentinel" / "__init__.py").read_text(encoding="utf-8")
    for line in init_text.splitlines():
        if line.startswith("__version__"):
            version = line.split("=", 1)[1].strip().strip('"\'')
            break

    def git(*args):
        try:
            done = subprocess.run(("git", "-C", str(ROOT_DIR)) + args,
                                  capture_output=True, text=True, timeout=5)
            return done.stdout.strip() if done.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    commit = git("rev-parse", "--short", "HEAD")
    stamp = {
        "version": version,
        "commit": commit,
        "dirty": bool(git("status", "--porcelain")),
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "db_layout": build_db_layout(),
    }
    destination = target_dir / "sentinel" / "build_info.json"
    destination.write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
    print(f"[STAMP] {stamp['version']} {stamp['commit'] or '(no git)'}"
          f"{'+dirty' if stamp['dirty'] else ''} built {stamp['built_at']}")
    return stamp


def _packaged_device_count(target_dir: Path) -> int:
    """How many devices the packaged config carries."""
    config = json.loads(
        (target_dir / "sentinel_config.json").read_text(encoding="utf-8"))
    return len([d for d in config.get("devices", []) if isinstance(d, dict)])


def write_update_guide(target_dir: Path, stamp):
    """Ship the whole update procedure (code, config, schedule) in order,
    with the build, device count and schedule identity filled in."""
    meta = read_schedule_metadata(target_dir / SCHEDULE_DIR)
    text = (TEMPLATES_DIR / UPDATE_GUIDE).read_text(encoding="utf-8").format(
        version=stamp["version"],
        commit=stamp["commit"] or "no git",
        built_at=stamp["built_at"],
        device_count=_packaged_device_count(target_dir),
        exported_at=meta.get("exported_at") or NO_SCHEDULE,
        fingerprint=meta.get("fingerprint") or NO_SCHEDULE,
    )
    (target_dir / UPDATE_GUIDE).write_text(text, encoding="utf-8")
    print(f"  - Wrote {UPDATE_GUIDE} (the update entry point)")


def write_config_push_note(target_dir: Path, stamp):
    """Ship the by-hand procedure for a release that also changes the config
    (the upgrader preserves it), with the build and unmonitored rooms filled
    in."""
    config = json.loads(
        (target_dir / "sentinel_config.json").read_text(encoding="utf-8"))
    devices = [d for d in config.get("devices", []) if isinstance(d, dict)]
    off = sorted(d.get("name", "?") for d in devices
                 if not d.get("monitor", True))
    text = (TEMPLATES_DIR / CONFIG_PUSH_NOTE).read_text(encoding="utf-8").format(
        version=stamp["version"],
        commit=stamp["commit"] or "no git",
        built_at=stamp["built_at"],
        device_count=len(devices),
        monitor_off="".join(f"    {name}\n" for name in off)
                    or "    (none - every packaged room is monitored)\n",
    )
    (target_dir / CONFIG_PUSH_NOTE).write_text(text, encoding="utf-8")
    print(f"  - Wrote {CONFIG_PUSH_NOTE} ({len(off)} rooms ship unmonitored)")


def write_schedule_push_note(target_dir: Path, stamp):
    """Ship the by-hand procedure for a release that also changes the
    schedule, with the build and the export identity filled in."""
    meta = read_schedule_metadata(target_dir / SCHEDULE_DIR)
    exported_at = meta.get("exported_at") or NO_SCHEDULE
    text = (TEMPLATES_DIR / SCHEDULE_PUSH_NOTE).read_text(
        encoding="utf-8").format(
        version=stamp["version"],
        commit=stamp["commit"] or "no git",
        built_at=stamp["built_at"],
        exported_at=exported_at,
        fingerprint=meta.get("fingerprint") or NO_SCHEDULE,
    )
    (target_dir / SCHEDULE_PUSH_NOTE).write_text(text, encoding="utf-8")
    print(f"  - Wrote {SCHEDULE_PUSH_NOTE} (schedule: {exported_at})")


def build_zip():
    """Build the final ZIP archive."""
    print(f"[PACKAGING] Creating zip archive: {OUTPUT_ZIP} ...")
    if OUTPUT_ZIP.exists():
        OUTPUT_ZIP.unlink()

    shutil.make_archive(
        str(OUTPUT_ZIP.with_suffix("")),
        "zip",
        root_dir=BUILD_DIR.parent,
        base_dir=BUILD_DIR.name
    )
    size_mb = OUTPUT_ZIP.stat().st_size / (1024 * 1024)
    print(f"[SUCCESS] Package created successfully: {OUTPUT_ZIP} ({size_mb:.2f} MB)")


EMAILSAFE_NOTE = """DL Sentinel - Windows Portable (email-safe copy)
==================================================

Mail filters and Windows itself will quarantine or silently strip .bat
attachments, so the launcher scripts in this ZIP ship with a .txt suffix
appended. They are unchanged otherwise.

AFTER EXTRACTING, RENAME THESE FILES:

{renames}
If File Explorer hides extensions, turn on
View > Show > File name extensions first, or the rename will not take.

NEW MACHINE: Read docs/one_pager.md before starting. Configure and validate
sentinel_config.json first. The default package contains examples.

EXISTING INSTALL: Read UPDATE_GUIDE.txt first. Never extract over the install.
Keep your current settings and database. UPGRADE_WITH_CONFIG_CHANGE.txt and
UPGRADE_WITH_SCHEDULE_CHANGE.txt apply only to planned private site changes.
"""


def write_manifest(stamp):
    """The release zip's identity, for agent-driven upgrades (#551)."""
    data = OUTPUT_ZIP.read_bytes()
    manifest = {"version": stamp.get("version"), "commit": stamp.get("commit"),
                "built_at": stamp.get("built_at"),
                "dirty": bool(stamp.get("dirty")),
                "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    OUTPUT_MANIFEST.write_text(json.dumps(manifest, indent=1) + "\n",
                               encoding="utf-8")
    print(f"[MANIFEST] {OUTPUT_MANIFEST.name}: {manifest['version']} "
          f"{manifest['commit']} sha256 {manifest['sha256'][:12]}...")


def write_checksums():
    """SHA256SUMS.txt for what the release publishes; `sha256sum -c`
    reads it."""
    lines = [f"{_sha256_of(path)}  {path.name}\n"
             for path in (OUTPUT_ZIP, EMAILSAFE_ZIP, OUTPUT_MANIFEST)]
    OUTPUT_SUMS.write_text("".join(lines), encoding="utf-8", newline="\n")
    print(f"[SUMS] {OUTPUT_SUMS.name}: {len(lines)} files")


def build_emailsafe_zip():
    """Build a mail-gateway-friendly variant with .bat launchers suffixed .txt
    and a note on renaming them back."""
    print(f"[PACKAGING] Creating email-safe archive: {EMAILSAFE_ZIP} ...")
    if EMAILSAFE_ZIP.exists():
        EMAILSAFE_ZIP.unlink()

    renamed = []
    with zipfile.ZipFile(EMAILSAFE_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(BUILD_DIR.rglob("*")):
            if path.is_dir():
                continue
            arcname = Path(BUILD_DIR.name) / path.relative_to(BUILD_DIR)
            if path.suffix.lower() == ".bat":
                arcname = arcname.with_name(arcname.name + ".txt")
                renamed.append(arcname.name)
            zf.write(path, str(arcname))
        rename_lines = "".join(
            f"    {name}{' ' * max(1, 27 - len(name))}->   {name[:-len('.txt')]}\n"
            for name in renamed)
        zf.writestr(str(Path(BUILD_DIR.name) / "READ_ME_FIRST.txt"),
                    EMAILSAFE_NOTE.format(renames=rename_lines))

    for name in renamed:
        print(f"  - Renamed launcher for mail delivery: {name}")
    size_mb = EMAILSAFE_ZIP.stat().st_size / (1024 * 1024)
    print(f"[SUCCESS] Email-safe package created: {EMAILSAFE_ZIP} ({size_mb:.2f} MB)")


def main():
    parser = argparse.ArgumentParser(description="Build a portable Windows package with example settings.")
    parser.add_argument("--site-dir", type=Path,
                        help="PRIVATE BUILD ONLY. Include this folder's config, schedule and baselines.")
    args = parser.parse_args()
    if args.site_dir:
        if not (args.site_dir / "sentinel_config.json").is_file():
            parser.error("--site-dir requires a private sentinel_config.json")
        print("PRIVATE BUILD. Both ZIPs contain site data. Never distribute publicly.")

    print("===================================================")
    print("  BUILDING PORTABLE WINDOWS PACKAGE FOR DL SENTINEL ")
    print("===================================================")

    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    embed_dir = prepare_embedded_python(BUILD_DIR)
    wheels = install_wheels_to_embedded_python(embed_dir)
    copy_application_files(BUILD_DIR, args.site_dir)
    write_runtime_inventory(BUILD_DIR, wheels)
    stamp = write_build_stamp(BUILD_DIR)
    write_update_guide(BUILD_DIR, stamp)
    write_config_push_note(BUILD_DIR, stamp)
    write_schedule_push_note(BUILD_DIR, stamp)
    build_zip()
    write_manifest(stamp)
    build_emailsafe_zip()
    write_checksums()

    print("\nPackage build complete!")
    print(f"Distribution ZIP: {OUTPUT_ZIP}")
    print(f"Email-safe ZIP:   {EMAILSAFE_ZIP}  (same data as the standard archive)")


if __name__ == "__main__":
    main()
