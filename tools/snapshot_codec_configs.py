"""Snapshot every codec's full configuration to version-controlled text.

Read-only against the fleet. One sorted file per room in xConfiguration
syntax, so `git diff` names each old value in a form that pastes straight
back into a codec; no timestamps, so an unchanged room never diffs.
Merge-only: a codec that cannot be read keeps its last good snapshot.

    python tools/snapshot_codec_configs.py
    # Keep snapshots in private storage, outside the public repository.

To find settings that moved since (still writing nothing to codecs):

    python tools/snapshot_codec_configs.py --check-drift
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sentinel.codec_config import (  # noqa: E402
    check_drift_devices,
    probe_devices,
    snapshot_devices,
)


def check_drift(args, cfg, devices, CodecClient, t0):
    """--check-drift: diff live-versus-committed and alert."""
    from sentinel import drift as drift_lib
    from sentinel.alerter import Alerter
    from sentinel.constants import DB_PATH
    from sentinel.db import DB

    # The fleet policy, as the nightly check passes it: volatile settings
    # are not drift, and a ListenPort change carries the fleet's warning.
    results = check_drift_devices(
        devices, args.out_dir, CodecClient, workers=args.workers,
        policy=cfg.fleet_policy)

    for result in sorted(results, key=lambda r: r.name):
        if result.unread:
            print(f"  unread  {result.name:30s} {result.unread}", file=sys.stderr)
        elif result.device_change and not result.drifted:
            # Its own outcome: nothing was edited, the box was replaced.
            print(f"  SWAPPED {result.name}", file=sys.stderr)
            for line in result.message().splitlines():
                print(f"            {line}", file=sys.stderr)
        elif result.drifted:
            print(f"  DRIFT   {result.name}", file=sys.stderr)
            for line in result.message().splitlines():
                print(f"            {line}", file=sys.stderr)
        else:
            print(f"  ok      {result.name}", file=sys.stderr)

    summary = drift_lib.summarize(results)
    swapped = (f", {len(summary['swapped'])} on a different codec"
               if summary["swapped"] else "")
    print(f"\n{len(summary['drifted'])} drifted{swapped}, "
          f"{len(summary['clean'])} match the committed snapshot, "
          f"{len(summary['unread'])} unread "
          f"({time.monotonic() - t0:.1f}s)", file=sys.stderr)

    if args.no_alerts:
        print("--no-alerts: nothing raised", file=sys.stderr)
        return 0

    db = DB(args.db or DB_PATH)
    try:
        counts = drift_lib.raise_alerts(
            results, db, Alerter(cfg, lambda msg: None, db=db),
            log_fn=lambda msg: print(f"  {msg}", file=sys.stderr))
    finally:
        db.close()
    print(f"alerts: {counts['raised']} raised, {counts['unchanged']} already "
          f"open unchanged, {counts['resolved']} resolved", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sentinel-config", type=Path, default=Path("sentinel_config.json"))
    ap.add_argument("--out-dir", type=Path, default=Path("codec_configs"),
                    help="directory of per-room snapshots (created if absent)")
    ap.add_argument("--only", action="append", default=None,
                    help="limit to devices whose name contains this (repeatable)")
    ap.add_argument("--workers", type=int, default=8,
                    help="parallel codec reads (default 8; the fleet is ~53 devices)")
    ap.add_argument("--keep-xml", action="store_true",
                    help="also write the raw XML alongside each .txt")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change without writing")
    ap.add_argument("--probe", action="store_true",
                    help="diagnose /Configuration vs /Status per codec and exit")
    ap.add_argument("--check-drift", action="store_true",
                    help="compare live settings against the committed "
                         "snapshots and raise one alert per drifted room. "
                         "Writes nothing — not to a codec, and not "
                         "to the snapshots.")
    ap.add_argument("--db", type=Path, default=None,
                    help="history database the drift alerts land in "
                         "(default: the service's own, next to dl_sentinel.py)")
    ap.add_argument("--no-alerts", action="store_true",
                    help="with --check-drift: report to the terminal only, "
                         "raising nothing and touching no database")
    args = ap.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from sentinel.codec import CodecClient
    from sentinel.config import load_config

    cfg = load_config(args.sentinel_config)
    devices = [d for d in cfg.devices if d.type == "codec"]
    if args.only:
        needles = [n.lower() for n in args.only]
        devices = [d for d in devices
                   if any(n in d.name.lower() for n in needles)]
    if not devices:
        print("No codecs matched.", file=sys.stderr)
        return 1

    t0 = time.monotonic()

    if args.probe:
        results = probe_devices(devices, CodecClient, workers=args.workers)
        json.dump(results, sys.stdout, indent=2)
        print()
        both = sum(1 for r in results if r["config"]["ok"] and r["status"]["ok"])
        status_only = [r for r in results if r["status"]["ok"] and not r["config"]["ok"]]
        neither = [r for r in results if not r["status"]["ok"] and not r["config"]["ok"]]
        print(f"\nconfig+status OK: {both}   status only: {len(status_only)}   "
              f"neither: {len(neither)}   ({time.monotonic() - t0:.1f}s)", file=sys.stderr)
        return 0

    if args.check_drift:
        return check_drift(args, cfg, devices, CodecClient, t0)

    result = snapshot_devices(
        devices, args.out_dir, CodecClient, workers=args.workers,
        keep_xml=args.keep_xml, dry_run=args.dry_run)
    for name, error in result.kept:
        print(f"  kept  {name:30s} {error}", file=sys.stderr)
    for name, error in result.unparseable:
        print(f"  PARSE {name:30s} {error}", file=sys.stderr)
    for name in result.changed:
        print(f"  write {name}", file=sys.stderr)

    print(f"\n{len(result.changed)} changed, {len(result.unchanged)} unchanged, "
          f"{len(result.kept)} kept from prior data, "
          f"{len(result.unparseable)} unparseable "
          f"({result.elapsed:.1f}s)", file=sys.stderr)

    if args.dry_run:
        print("dry run -- nothing written", file=sys.stderr)
        return 0

    print(f"snapshots in {args.out_dir}/, manifest at {result.manifest_path}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
