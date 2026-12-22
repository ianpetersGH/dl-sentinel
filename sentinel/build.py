"""Which build of DL Sentinel is running.

The Windows package carries a stamp (commit and build instant) written at
packaging time, since `__version__` does not change between builds. A source
checkout has none and reports its git HEAD, labelled as a checkout.
"""

import json
import subprocess
from pathlib import Path

from . import __version__

# Written into the package by tools/package_windows.py, never into the repo.
STAMP_PATH = Path(__file__).resolve().parent / "build_info.json"

SOURCE_PACKAGE = "package"
SOURCE_CHECKOUT = "checkout"
SOURCE_UNKNOWN = "unknown"

_cache = None


def _read_stamp():
    """The packaging stamp, or None when running from source."""
    try:
        data = json.loads(STAMP_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _git_head():
    """(short commit, dirty) for this checkout; best-effort, as git may be
    absent."""
    root = Path(__file__).resolve().parent.parent
    def git(*args):
        return subprocess.run(("git", "-C", str(root)) + args,
                              capture_output=True, text=True, timeout=5)
    try:
        head = git("rev-parse", "--short", "HEAD")
        if head.returncode != 0:
            return None, False
        status = git("status", "--porcelain")
        return head.stdout.strip(), bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None, False


def build_info(refresh=False):
    """What to show the operator, as a dict: `label` for the dashboard, the
    parts for machines reading /healthz."""
    global _cache
    if _cache is not None and not refresh:
        return _cache

    stamp = _read_stamp()
    if stamp:
        info = {
            "version": stamp.get("version") or __version__,
            "commit": stamp.get("commit"),
            "built_at": stamp.get("built_at"),
            "source": SOURCE_PACKAGE,
            # The commit alone would name code that was never committed.
            "dirty": bool(stamp.get("dirty")),
        }
    else:
        commit, dirty = _git_head()
        info = {
            "version": __version__,
            "commit": commit,
            "built_at": None,
            "source": SOURCE_CHECKOUT if commit else SOURCE_UNKNOWN,
            "dirty": dirty,
        }

    info["label"] = _label(info)
    _cache = info
    return info


def _label(info):
    """A single line for the header; the build instant is never dropped."""
    parts = [f"v{info['version']}"]
    if info["commit"]:
        parts.append(info["commit"] + ("+" if info["dirty"] else ""))
    if info["source"] == SOURCE_PACKAGE and info["built_at"]:
        # "YYYY-MM-DDTHH:MM:SSZ" -> "YYYY-MM-DD HH:MM".
        stamped = info["built_at"].replace("T", " ")[:16]
        parts.append(f"built {stamped}")
    elif info["source"] == SOURCE_CHECKOUT:
        parts.append("source checkout")
    elif info["source"] == SOURCE_UNKNOWN:
        parts.append("unstamped")
    return " · ".join(parts)
