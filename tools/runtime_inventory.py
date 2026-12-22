"""Verify the portable runtime before running it. Never loads fleet config."""

import argparse
import hashlib
import importlib.util
import json
import re
from email.parser import Parser
from pathlib import Path


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            result.update(chunk)
    return result.hexdigest()


def canonical_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_requirements(path):
    """Read our generated exact pins and their allowed archive hashes."""
    result = {}
    current = None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        pin = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)\s*\\?", line)
        if pin:
            current = canonical_name(pin[1])
            if current in result:
                raise ValueError(f"duplicate locked dependency: {current}")
            result[current] = {"version": pin[2], "hashes": []}
        elif line.strip().startswith("--hash=sha256:") and current:
            value = line.strip().split(":", 1)[1].rstrip(" \\")
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("invalid dependency hash")
            result[current]["hashes"].append(value)
        elif line.strip() and not line.lstrip().startswith("#"):
            raise ValueError(f"unsupported lock entry: {line}")
    if not result or any(not row["hashes"] for row in result.values()):
        raise ValueError("dependency lock must contain pins and hashes")
    return result


def distribution_metadata(text):
    data = Parser().parsestr(text)
    if not data.get("Name") or not data.get("Version"):
        raise ValueError("wheel metadata must contain Name and Version")
    return canonical_name(data["Name"]), data["Version"]


def runtime_files(root):
    files = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        # CPython creates caches during ordinary use. Only its recognized
        # cache layout with a present source is exempt; a sibling .pyc is a
        # separately importable sourceless module, not a disposable cache.
        if path.parent.name == "__pycache__" and path.suffix == ".pyc":
            try:
                source = Path(importlib.util.source_from_cache(str(path)))
            except ValueError:
                source = None
            if source is not None and source.is_file():
                continue
        files[path.relative_to(root).as_posix()] = digest(path)
    return files


def verify(package):
    package = Path(package)
    inventory = json.loads((package / "runtime_inventory.json").read_text(encoding="utf-8"))
    lock = locked_requirements(package / "requirements.lock")
    if digest(package / "requirements.lock") != inventory["lock_sha256"]:
        raise ValueError("packaged dependency lock changed")
    wheels = inventory["wheels"]
    if len(wheels) != len(lock) or {row["name"] for row in wheels} != set(lock):
        raise ValueError("wheel inventory differs from dependency lock")
    for row in wheels:
        pin = lock[row["name"]]
        if row["version"] != pin["version"] or row["sha256"] not in pin["hashes"]:
            raise ValueError(f"unlocked wheel: {row['name']}")
    embed = package / "python_embed"
    actual = runtime_files(embed)
    if actual != inventory["files"]:
        changed = sorted(k for k in set(actual) | set(inventory["files"])
                         if actual.get(k) != inventory["files"].get(k))
        raise ValueError("portable runtime changed: " + ", ".join(changed[:10]))
    installed = {}
    for metadata in (embed / "site-packages").glob("*.dist-info/METADATA"):
        name, version = distribution_metadata(metadata.read_text(encoding="utf-8"))
        if name in installed:
            raise ValueError(f"duplicate installed distribution: {name}")
        installed[name] = version
    if installed != {name: row["version"] for name, row in lock.items()}:
        raise ValueError("installed distributions differ from dependency lock")
    return inventory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    args = parser.parse_args()
    inventory = verify(args.package)
    # With the embedded interpreter this records its actual parser, not the
    # Mac/Linux packager's Expat. The harness retains this output as evidence.
    import pyexpat
    import sys
    print(json.dumps({"verified": True, "wheels": len(inventory["wheels"]),
                      "python": sys.version, "executable": sys.executable,
                      "expat": pyexpat.EXPAT_VERSION}, indent=2))


if __name__ == "__main__":
    main()
