"""Staging a release package on the server, and its dry run (#551).

`stage()` checks the upload against its manifest, extracts it safely to
an unpredictable staging directory, and plans the code swap with installed
code. Candidate --check-config executes in a bounded child with synthetic
credentials. Authenticated release code still runs as the service account;
this is not a hostile-code sandbox.
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

from . import patches as patch_mod
from . import versions
from . import validation
from .integrity import MAX_MEMBERS, file_hash, tree_hash, verify_tree

PACKAGE_ROOT = "DLSentinel-Windows"
MAX_UNCOMPRESSED = 300 * 1024 * 1024
MAX_UPLOAD = 100 * 1024 * 1024
_SAFE_PART = re.compile(r"^[A-Za-z0-9._-]+$")


class StageError(ValueError):
    """The upload is refused; `code` is the flag the agent reports."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check_manifest(manifest):
    if not isinstance(manifest, dict):
        raise StageError("bad_manifest", "manifest must be a JSON object")
    missing = [k for k in ("version", "commit", "sha256", "size")
               if manifest.get(k) in (None, "")]
    if missing:
        raise StageError("bad_manifest", "manifest missing " + ", ".join(missing))
    if (not all(isinstance(manifest[k], str) for k in ("version", "commit", "sha256"))
            or type(manifest["size"]) is not int or not 0 < manifest["size"] <= MAX_UPLOAD
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["sha256"])):
        raise StageError("bad_manifest", "manifest fields have invalid types or bounds")
    try:
        versions.parse(manifest["version"])
    except ValueError as e:
        raise StageError("bad_manifest", str(e)) from e
    for key in ("version", "commit"):
        if not _SAFE_PART.match(str(manifest[key])):
            raise StageError("bad_manifest", f"manifest {key} has odd characters")
    return manifest


def verify_bytes(package, manifest):
    if len(package) > MAX_UPLOAD:
        raise StageError("too_large", "package exceeds the upload byte limit")
    if len(package) != int(manifest["size"]):
        raise StageError("hash_mismatch",
                         f"upload is {len(package)} bytes, manifest says "
                         f"{manifest['size']}")
    if hashlib.sha256(package).hexdigest() != manifest["sha256"]:
        raise StageError("hash_mismatch", "upload does not match the "
                         "manifest's sha256")


def safe_members(archive):
    """The zip's members under PACKAGE_ROOT/, refusing anything unsafe."""
    total = 0
    members = []
    names = set()
    if len(archive.infolist()) > MAX_MEMBERS:
        raise StageError("unsafe_zip", "package has too many archive members")
    for info in archive.infolist():
        name = info.filename
        path = PurePosixPath(name)
        if name.startswith(("/", "\\")) or ".." in path.parts or ":" in name \
                or "\\" in name:
            raise StageError("unsafe_zip", f"unsafe path in zip: {name!r}")
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise StageError("unsafe_zip", f"symlink in zip: {name!r}")
        if not path.parts or path.parts[0] != PACKAGE_ROOT:
            raise StageError("unsafe_zip", f"entry outside {PACKAGE_ROOT}/: "
                             f"{name!r}")
        normalized = name.rstrip("/").casefold()
        if normalized in names or any(part.endswith((".", " ")) for part in path.parts):
            raise StageError("unsafe_zip", "duplicate or ambiguous Windows path in zip")
        names.add(normalized)
        total += info.file_size
        if total > MAX_UNCOMPRESSED:
            raise StageError("unsafe_zip", "package expands past "
                             f"{MAX_UNCOMPRESSED // 2**20} MB")
        members.append(info)
    return members


def read_build_info(archive):
    try:
        raw = archive.read(f"{PACKAGE_ROOT}/sentinel/build_info.json")
        info = json.loads(raw)
    except (KeyError, ValueError) as e:
        raise StageError("bad_package", "package has no readable "
                         "sentinel/build_info.json") from e
    return info if isinstance(info, dict) else {}


def extract(archive, members, dest):
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    prefix = PACKAGE_ROOT + "/"
    total = 0
    for info in members:
        rel = info.filename[len(prefix):]
        if not rel:
            continue
        target = dest / rel
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as src, open(target, "wb") as out:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                total += len(chunk)
                if total > MAX_UNCOMPRESSED:
                    raise StageError("unsafe_zip", "package exceeds extracted byte limit")
                out.write(chunk)


def staged_python(package_dir):
    """The package's own Python on Windows; this interpreter elsewhere
    (tests, a Mac sandbox)."""
    embedded = Path(package_dir) / "python_embed" / "python.exe"
    if os.name == "nt" and embedded.exists():
        return str(embedded)
    return sys.executable


def load_installer():
    # Planning must not import authenticated-but-unapplied candidate code
    # into the running service. The installed planner enumerates the new
    # tree while preserving the installed state policy.
    path = Path(__file__).resolve().parents[2] / "tools" / "upgrade_install.py"
    spec = importlib.util.spec_from_file_location("installed_upgrade_planner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_config(package_dir, config_path, runner=None):
    """(ok, errors, warnings) from the package's --check-config."""
    result = validation.run(package_dir, config_path, runner)
    out = (result.stdout or "") + (result.stderr or "")
    warnings, in_warnings = [], False
    for line in out.splitlines():
        if line.strip() == "Warnings:":
            in_warnings = True
            continue
        if line.startswith("Effective configuration"):
            in_warnings = False
        if in_warnings and line.startswith("  - "):
            warnings.append(line[4:].strip())
    errors = [] if result.returncode == 0 else [
        line.strip() for line in out.splitlines() if line.strip()][-5:]
    return result.returncode == 0, errors, warnings


def _layout_of(info):
    value = (info or {}).get("db_layout") if isinstance(info, dict) else None
    return value if isinstance(value, str) and value else None


def db_layout_advice(running_info, package_info):
    """Whether the release changes the database layout, from the
    fingerprints tools/package_windows.py stamps into build_info.json
    (#583 A2). Information for the operator, not a flag; `changed` is None when
    either build carries none."""
    running, package = _layout_of(running_info), _layout_of(package_info)
    return {"running": running, "package": package,
            "changed": None if not (running and package)
            else running != package}


def read_running_build_info(install_dir):
    try:
        info = json.loads((Path(install_dir) / "sentinel" / "build_info.json")
                          .read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def stage(package, manifest, *, install_dir, staging_root, running_build,
          config_values=None, allow_downgrade=False, runner=None):
    """Stage `package` (bytes). Returns the dry-run result (no token,
    window or flags; the route adds those)."""
    check_manifest(manifest)
    verify_bytes(package, manifest)
    archive = zipfile.ZipFile(io.BytesIO(package))
    members = safe_members(archive)
    info = read_build_info(archive)
    if info.get("version") != manifest["version"] or \
            (info.get("commit") or "") != manifest["commit"]:
        raise StageError("bad_package", "build_info.json "
                         f"({info.get('version')} {info.get('commit')}) does "
                         "not match the manifest")
    flags = []
    if info.get("dirty") or manifest.get("dirty"):
        flags.append({"code": "dirty_build",
                      "text": "the package was built from uncommitted code"})
    running_version = (running_build or {}).get("version")
    if running_version and not versions.newer(manifest["version"],
                                              running_version):
        if not allow_downgrade:
            raise StageError("downgrade", f"{manifest['version']} is not "
                             f"newer than the running {running_version}")
        flags.append({"code": "downgrade",
                      "text": f"{manifest['version']} is not newer than "
                              f"{running_version}"})

    staging_dir = Path(staging_root) / (
        f"{manifest['version']}-{manifest['commit']}-{secrets.token_hex(8)}")
    package_dir = staging_dir / "package"
    try:
        extract(archive, members, package_dir)
    finally:
        archive.close()
    (staging_dir / "package.zip").write_bytes(package)
    (staging_dir / "manifest.json").write_text(json.dumps(manifest, indent=1),
                                               "utf-8")

    expected_tree = tree_hash(package_dir)
    installer = load_installer()
    plan = installer.plan_upgrade(package_dir, Path(install_dir))

    live_path = Path(install_dir) / "sentinel_config.json"
    live = json.loads(live_path.read_text("utf-8"))
    pending = patch_mod.pending(
        patch_mod.load(package_dir / patch_mod.PATCH_DIR),
        running_version or "0.0.0")
    preview, changes, unresolved = patch_mod.apply(
        live, pending, config_values or {},
        generate=lambda kind: "(generated on apply)")
    current_copy = staging_dir / "config_current.json"
    preview_path = staging_dir / "config_preview.json"
    try:
        # Candidate validation needs schema and credential shape, never the
        # installed secret values. All temporary copies are removed even
        # when a child times out or the second validation fails.
        current_copy.write_text(json.dumps(validation.validation_config(live)), "utf-8")
        preview_path.write_text(json.dumps(validation.validation_config(preview)), "utf-8")
        if file_hash(staging_dir / "package.zip") != manifest["sha256"]:
            raise ValueError("staged archive changed")
        verify_tree(package_dir, expected_tree)
        ok, errors, warnings = check_config(package_dir, preview_path, runner)
        verify_tree(package_dir, expected_tree)
        if file_hash(staging_dir / "package.zip") != manifest["sha256"]:
            raise ValueError("staged archive changed")
        _ok0, _e0, before = check_config(package_dir, current_copy, runner)
        verify_tree(package_dir, expected_tree)
        if file_hash(staging_dir / "package.zip") != manifest["sha256"]:
            raise ValueError("staged archive changed")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise StageError("validation_failed", "candidate validation failed; "
                         "nothing was applied") from exc
    finally:
        for path in (current_copy, preview_path):
            path.unlink(missing_ok=True)
    new_warnings = [w for w in warnings if w not in before]

    if unresolved:
        flags.append({"code": "unresolved_placeholder",
                      "text": "config values missing from the laptop: "
                              + ", ".join(unresolved)})
    if not ok:
        flags.append({"code": "config_error",
                      "text": "the new config fails --check-config: "
                              + " | ".join(errors)})
    if new_warnings:
        flags.append({"code": "config_new_warning",
                      "text": "; ".join(new_warnings)})
    checks = package_dir / "release_checks.md"
    return {
        "staging_dir": str(staging_dir),
        "tree_sha256": expected_tree,
        "validation": {"planner": "installed", "candidate": "isolated-process",
                       "secrets": "synthetic", "trust": "authenticated deploy upload",
                       "sandbox": False},
        "from": {"version": running_version,
                 "commit": (running_build or {}).get("commit")},
        "to": {"version": manifest["version"], "commit": manifest["commit"]},
        "plan": {"replace": plan["replace"], "preserve": plan["preserve"],
                 "stale": plan.get("stale", [])},
        "config_diff": patch_mod.masked_changes(changes),
        "patches": [p["version"] for p in pending],
        "check_config": {"ok": ok, "errors": errors,
                         "new_warnings": new_warnings},
        "flags": flags,
        "db_layout": db_layout_advice(read_running_build_info(install_dir),
                                      info),
        "release_checks": checks.read_text("utf-8") if checks.is_file() else "",
    }
