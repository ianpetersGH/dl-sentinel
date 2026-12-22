#!/usr/bin/env python3
"""Hang up one participant on the Management Node, by exact id.

Without --disconnect it lists live participants with their ids. With
--disconnect ID it hangs up that one leg, and only with --apply too.

Usage:

    python3 tools/pexip_hangup_participant.py
    python3 tools/pexip_hangup_participant.py --disconnect PARTICIPANT_ID --apply
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sentinel.config import load_config           # noqa: E402
from sentinel.pexip import PexipClient            # noqa: E402


def main():
    ap = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path,
                    default=Path("sentinel_config.json"))
    ap.add_argument("--disconnect", metavar="PARTICIPANT_ID",
                    help="exact participant id to hang up")
    ap.add_argument("--apply", action="store_true",
                    help="actually disconnect (default: print and exit)")
    args = ap.parse_args()

    config = load_config(args.config)
    if config.pexip is None:
        print("No pexip block in the config; nothing to talk to.")
        return 2
    client = PexipClient(config.pexip)

    participants = client.participants_all()

    if not args.disconnect:
        if not participants:
            print("No live participants.")
            return 0
        for p in participants:
            print(f"  conference={p.get('conference')!r} "
                  f"dir={p.get('call_direction')} "
                  f"dest={p.get('destination_alias')!r} "
                  f"src={p.get('source_alias')!r} "
                  f"connect_time={p.get('connect_time')!r}")
            print(f"    id={p.get('id')}")
        return 0

    match = next((p for p in participants
                  if p.get("id") == args.disconnect), None)
    if match is None:
        print(f"No live participant with id {args.disconnect} — nothing done.")
        return 1
    print(f"Would disconnect: conference={match.get('conference')!r} "
          f"dest={match.get('destination_alias')!r} "
          f"src={match.get('source_alias')!r}")
    if not args.apply:
        print("Dry run (no --apply); nothing disconnected.")
        return 0
    client.disconnect_participant(args.disconnect)
    print("Disconnected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
