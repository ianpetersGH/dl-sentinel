"""Canonical content inventory for extracted, authenticated release trees."""

import hashlib
import json
import os
import re
import zipfile
from pathlib import Path, PurePosixPath

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_TREE_BYTES = 300 * 1024 * 1024
MAX_MEMBERS = 20000
PACKAGE_ROOT = "DLSentinel-Windows"


def file_hash(path, *, limit=None):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            if limit is not None and size > limit:
                raise ValueError("candidate file exceeds byte limit")
            digest.update(chunk)
    return digest.hexdigest()


def tree_hash(root):
    root = Path(root)
    if not root.is_dir() or _is_link(root):
        raise ValueError("candidate root is missing or is a symlink")
    entries = []
    total = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        # Inspect reparse points before os.walk descends into a Windows
        # junction. Reject those as well as ordinary symbolic links.
        for name in dirs + files:
            path = Path(directory) / name
            if _is_link(path):
                raise ValueError("candidate tree contains a symlink or reparse point")
            rel = path.relative_to(root).as_posix()
            if path.is_dir():
                entries.append((rel, "dir"))
            elif path.is_file():
                size = path.stat().st_size
                total += size
                if total > MAX_TREE_BYTES:
                    raise ValueError("candidate tree exceeds byte limit")
                entries.append((rel, "file", size, file_hash(path, limit=size)))
            else:
                raise ValueError("candidate tree contains a non-regular file")
            if len(entries) > MAX_MEMBERS:
                raise ValueError("candidate tree has too many entries")
    return _inventory_hash(entries)


def _is_link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _inventory_hash(entries):
    return hashlib.sha256(json.dumps(sorted(entries), separators=(",", ":")).encode()).hexdigest()


def archive_tree_hash(archive_path):
    """Inventory ZIP contents including implicit parent directories.

    Used for legacy-server requests that predate the staged tree digest.
    The signed archive is authoritative; existing extracted files are not.
    """
    entries, directories, seen = [], set(), set()
    total = 0
    with zipfile.ZipFile(archive_path) as archive:
        if len(archive.infolist()) > MAX_MEMBERS:
            raise ValueError("candidate archive has too many members")
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            if (not path.parts or path.parts[0] != PACKAGE_ROOT
                    or path.is_absolute() or ".." in path.parts
                    or "\\" in info.filename or ":" in info.filename
                    or (info.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError("candidate archive contains an unsafe path")
            rel = PurePosixPath(*path.parts[1:])
            name = rel.as_posix()
            if name == ".":
                continue
            if name.casefold() in seen:
                raise ValueError("candidate archive contains duplicate paths")
            seen.add(name.casefold())
            directories.update(p.as_posix() for p in rel.parents if p.as_posix() != ".")
            if info.is_dir():
                directories.add(name)
                continue
            digest, size = hashlib.sha256(), 0
            with archive.open(info) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    size += len(chunk)
                    total += len(chunk)
                    if total > MAX_TREE_BYTES:
                        raise ValueError("candidate archive exceeds extracted byte limit")
                    digest.update(chunk)
            entries.append((name, "file", size, digest.hexdigest()))
    entries.extend((name, "dir") for name in directories)
    return _inventory_hash(entries)


def verify_release(staging_dir, manifest, expected_tree=None, *, discard_legacy_caches=False):
    """Recheck the uploaded archive and every extracted file before use."""
    root = Path(staging_dir)
    archive = root / "package.zip"
    expected_archive = manifest.get("sha256") if isinstance(manifest, dict) else None
    if (not isinstance(expected_archive, str) or len(expected_archive) != 64
            or archive.is_symlink() or not archive.is_file()
            or archive.stat().st_size > MAX_ARCHIVE_BYTES
            or file_hash(archive, limit=MAX_ARCHIVE_BYTES) != expected_archive):
        raise ValueError("staged package does not match its manifest")
    archive_digest = archive_tree_hash(archive)
    if expected_tree is not None and archive_digest != expected_tree:
        raise ValueError("candidate inventory does not match its staged archive")
    if discard_legacy_caches:
        if expected_tree is not None:
            raise ValueError("cache cleanup is only for a legacy request")
        _discard_legacy_caches(root / "package", archive)
    verify_tree(root / "package", archive_digest)
    return archive_digest


def _discard_legacy_caches(package, archive):
    """Delete, never trust, caches an old server created while staging.

    2.15 imports the candidate installer in its own process. That import
    precedes any code in the new release, and Python writes its cache even
    if the imported module disables future cache writes. Only extra PEP3147
    cache files paired with an archived source file are removed. Everything
    remaining must still match the complete authenticated archive inventory.
    """
    if not package.is_dir() or _is_link(package):
        raise ValueError("candidate root is missing or is a symlink")
    with zipfile.ZipFile(archive) as source:
        names = {str(PurePosixPath(*PurePosixPath(i.filename).parts[1:]))
                 for i in source.infolist()}
    count = 0
    cache_dirs = []
    for directory, dirs, files in os.walk(package, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            count += 1
            if count > MAX_MEMBERS or _is_link(path):
                raise ValueError("legacy candidate contains a link or too many entries")
            rel = path.relative_to(package)
            if path.is_dir() and name == "__pycache__" and rel.as_posix() not in names:
                cache_dirs.append(path)
            match = re.fullmatch(r"(.+)\.cpython-\d+(?:\.opt-[012])?\.pyc", name)
            if (path.is_file() and path.parent.name == "__pycache__" and match
                    and rel.as_posix() not in names
                    and (rel.parent.parent / (match[1] + ".py")).as_posix() in names):
                path.unlink()
    for directory in reversed(cache_dirs):
        if not any(directory.iterdir()):
            directory.rmdir()


def verify_tree(root, expected):
    if not isinstance(expected, str) or tree_hash(root) != expected:
        raise ValueError("extracted candidate tree changed since staging")
