#!/usr/bin/env python3
"""Installed verifier copied outside the swap, before candidate execution."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sentinel.upgrade.integrity import verify_release  # noqa: E402
from sentinel.upgrade.launch import scrub_request  # noqa: E402
from sentinel.upgrade.validation import environment  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request = json.loads(args.request.read_text("utf-8"))
        verify_release(request["staging_dir"], request["manifest"], request["tree_sha256"])
        package = Path(request["staging_dir"]) / "package"
        embedded = package / "python_embed" / "python.exe"
        python = embedded if os.name == "nt" and embedded.is_file() else Path(sys.executable)
        # Keep only platform variables required by the Windows tools. No
        # API/deploy credentials or caller Python path cross this boundary.
        env = environment(Path(__file__).resolve().parent)
        env["PATH"] = os.pathsep.join((str(python.parent),
            str(Path(env.get("SystemRoot", "/")) / "System32"),
            str(Path(env.get("SystemRoot", "/")) / "System32" / "WindowsPowerShell" / "v1.0")))
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run([str(python), "-B", "-X", "utf8",
                               str(package / "tools" / "remote_upgrade.py"),
                               "--request", str(args.request.resolve())],
                              cwd=Path(__file__).resolve().parent, env=env,
                              stdin=subprocess.DEVNULL, check=False).returncode
    finally:
        scrub_request(args.request)


if __name__ == "__main__":
    sys.exit(main())
