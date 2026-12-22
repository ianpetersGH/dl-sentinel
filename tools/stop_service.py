#!/usr/bin/env python3
"""Stop only the identified listener belonging to this packaged install."""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sentinel.upgrade.process_identity import stop_listener  # noqa: E402
from sentinel.upgrade.system import WindowsSystem  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", type=Path, default=ROOT)
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args(argv)
    try:
        print(stop_listener(args.install, args.port, WindowsSystem()))
    except (OSError, RuntimeError) as exc:
        print(f"[STOP] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
