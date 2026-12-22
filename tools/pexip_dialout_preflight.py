"""Probe whether Pexip can actually ring a room, and record the answer.

The only way a room's readiness becomes `verified`. THIS RINGS A REAL
CLASSROOM: dry-run without --apply; refuses if anything is live on the node
or the room's codec reports a call; hangs up only the leg it created.

Usage:

    python3 tools/pexip_dialout_preflight.py --room "ROOM NAME" --conference YOUR_VERIFY_ALIAS [--apply]

Check the room is empty before running with --apply; the tool cannot.
"""

import argparse
import sys
from pathlib import Path

def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=Path("sentinel_config.json"))
    ap.add_argument("--room", action="append", required=True,
                    help="device name from the config; repeatable")
    ap.add_argument("--conference", required=True,
                    help="explicit VMR alias to dial into (also required for dry-run)")
    ap.add_argument("--observe", type=int, default=30,
                    help="seconds to wait for the leg to connect (default 30)")
    ap.add_argument("--apply", action="store_true",
                    help="actually place the call (default: print and exit)")
    ap.add_argument("--no-record", action="store_true",
                    help="do not write the result to the readiness store")
    args = ap.parse_args()
    if not args.conference.strip():
        ap.error("--conference must be a non-empty alias")
    args.conference = args.conference.strip()

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from sentinel.codec import CodecClient
    from sentinel.config import load_config
    from sentinel.dialout_probe import PROBE_CONNECTED
    from sentinel.db import DB
    from sentinel.dialout_probe import DialoutProbe
    from sentinel.pexip import PexipClient

    cfg = load_config(args.config)
    if cfg.pexip is None or not cfg.pexip.address:
        print("No pexip block in the config.", file=sys.stderr)
        return 2

    by_name = {d.name: d for d in cfg.devices}
    devices = []
    for name in args.room:
        dev = by_name.get(name)
        if dev is None:
            print(f"No device named {name!r} in the config.", file=sys.stderr)
            return 2
        if not (dev.sip_uri or "").strip():
            print(f"{name!r} has no sip_uri — Pexip cannot dial it.",
                  file=sys.stderr)
            return 2
        devices.append(dev)

    if not args.apply:
        print(f"DRY RUN — would dial into {args.conference!r} "
              f"on {cfg.pexip.address}\n")
        for dev in devices:
            print(f"  {dev.name}\n    destination: {dev.sip_uri}\n"
                  f"    room ip:     {dev.ip}\n"
                  f"    auto-answer: {dev.auto_answer}\n")
        print("Re-run with --apply to place these calls. "
              "THIS RINGS A REAL ROOM — check it is empty first.")
        return 0

    pexip = PexipClient(cfg.pexip)
    db = None if args.no_record else DB()
    probe = DialoutProbe(pexip, codec_client=CodecClient(), db=db,
                         observe_sec=args.observe)

    if not probe.node_is_idle():
        print("REFUSING: participants are live on the node — a class may be "
              "running.", file=sys.stderr)
        for p in pexip.participants_all():
            print(f"   {p.get('display_name')!r} in {p.get('conference')!r}",
                  file=sys.stderr)
        return 1

    results = []
    for dev in devices:
        print(f"\n--- {dev.name} ({dev.sip_uri}) ---")
        idle, detail = probe.codec_is_idle(dev)
        if not idle:
            print(f"  SKIPPED: {detail}")
            results.append({"device_name": dev.name, "outcome": "skipped",
                            "detail": detail})
            continue
        print(f"  {detail}; dialling")
        results.append(probe.run(dev, args.conference))

    print("\n" + "=" * 74)
    print("DIAL-OUT PREFLIGHT")
    print("=" * 74)
    for r in results:
        print(f"  {r['device_name']:28.28s} {str(r['outcome']):16s} "
              f"{(r.get('detail') or '')[:60]}")
        calls = r.get("codec_calls")
        if calls is not None:
            print(f"  {'':28s} codec saw {len(calls)} call(s)")
    if db is not None:
        db.close()

    # Non-zero when any room could not be reached, so a wrapper can act on it.
    return 0 if all(r.get("outcome") == PROBE_CONNECTED for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
