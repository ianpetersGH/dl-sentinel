"""Read-only inventory of the Management Node's dial-out plane.

Reports whether the configured `system_location` exists, which Call Routing
Rules catch a dial to a codec or to Zoom CRC, and which codecs are
registered. GETs only; safe against production at any time. `--json`
writes a full snapshot. Rule matching is a prediction, not the node's answer.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sentinel.pexip_report import (  # noqa: E402
    first_matching_rule,
    gather,
    match_destination,
    watch_participants,
)

# Destinations worth predicting a route for even when nothing is dialed.
ZOOM_CRC_SAMPLE = "1234567890.000000@zoomcrc.com"


def _tail(uri):
    """Last path segment of a resource_uri (/…/system_location/2/ -> 2)."""
    if not uri:
        return None
    return [p for p in str(uri).split("/") if p][-1]


def describe_rule(rule, locations_by_id, proxies_by_id):
    out_loc = locations_by_id.get(_tail(rule.get("outgoing_location")), "(call's own)")
    proxy = proxies_by_id.get(_tail(rule.get("sip_proxy")), "(DNS)")
    return (f"#{rule.get('priority'):>3} {rule.get('name'):28.28s} "
            f"match={rule.get('match_string'):38.38s} "
            f"to={rule.get('called_device_type'):12.12s} "
            f"proto={rule.get('outgoing_protocol'):5.5s} "
            f"out_loc={out_loc:12.12s} proxy={proxy:14.14s} "
            f"{'ON ' if rule.get('enable') else 'OFF'}"
            f"{' out' if rule.get('match_outgoing_calls') else '   '}"
            f"{' in' if rule.get('match_incoming_calls') else '  '}"
            f"{'  tag=' + rule['tag'] if rule.get('tag') else ''}")


def report(snap, cfg, out=sys.stdout):
    def head(title):
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}", file=out)

    locations = snap["system_locations"]
    rules = snap["routing_rules"]
    proxies = snap["sip_proxies"]
    locations_by_id = {str(location.get("id")): location.get("name") for location in locations}
    proxies_by_id = {str(p.get("id")): p.get("name") for p in proxies}

    print(f"Management Node: {snap['node']}   captured {snap['captured_at'][:19]}",
          file=out)

    head("SYSTEM LOCATIONS")
    configured = (cfg.pexip.system_location or "").strip()
    names = [location.get("name") for location in locations]
    for loc in locations:
        transcoding = locations_by_id.get(_tail(loc.get("transcoding_location")))
        marker = "  <-- sentinel_config.json system_location" \
            if loc.get("name") == configured else ""
        print(f"  {loc.get('name'):14.14s} id={loc.get('id'):<4} "
              f"mtu={loc.get('mtu')} "
              f"transcodes_via={transcoding or '(itself)'}{marker}", file=out)
    if not configured:
        print("\n  WARNING: no system_location configured. In manual routing "
              "mode the dial command has no source location and is refused.",
              file=out)
    elif configured not in names:
        print(f"\n  ERROR: configured system_location {configured!r} does not "
              f"exist on this node. Every dial-out will fail.", file=out)
    else:
        print(f"\n  OK: {configured!r} exists on this node.", file=out)

    head("CALL ROUTING RULES  (ascending priority — first match wins)")
    for rule in rules:
        print("  " + describe_rule(rule, locations_by_id, proxies_by_id), file=out)
    outgoing = [r for r in rules if r.get("match_outgoing_calls") and r.get("enable")]
    print(f"\n  {len(outgoing)} of {len(rules)} rule(s) match outgoing calls — "
          f"those are the ones a dial-out can use.", file=out)

    head("SIP PROXIES")
    if not proxies:
        print("  (none configured — outgoing calls resolve by DNS, or go "
              "straight to a registered device)", file=out)
    for proxy in proxies:
        print(f"  {proxy.get('name'):20.20s} {proxy.get('address')}:"
              f"{proxy.get('port')} {proxy.get('transport')}", file=out)

    # -- can Pexip actually reach our rooms right now? -----------------
    head("FLEET REGISTRATION  (config sip_uri vs. this node)")
    reg_by_alias = {}
    for reg in snap["registrations"]:
        reg_by_alias[str(reg.get("alias", "")).lower()] = reg
    provisioned = {str(d.get("alias", "")).lower() for d in snap["devices"]}

    eligible = registered = 0
    rows = []
    for dev in cfg.devices:
        uri = (dev.sip_uri or "").strip()
        if not uri:
            continue
        reg = reg_by_alias.get(uri.lower())
        is_eligible = bool(dev.auto_answer)
        eligible += is_eligible
        registered += bool(reg)
        rows.append((dev, uri, reg, uri.lower() in provisioned, is_eligible))

    for dev, uri, reg, prov, is_eligible in sorted(rows, key=lambda r: r[0].name):
        where = f"{reg.get('remote_address')} via {reg.get('node')}" if reg else "-"
        print(f"  {dev.name:32.32s} {uri:24.24s} "
              f"auto_answer={'yes' if is_eligible else 'no ':3s} "
              f"registered={'yes' if reg else 'NO ':3s} "
              f"provisioned={'yes' if prov else 'NO ':3s} {where}", file=out)

    ready = [r for r in rows if r[2] and r[4]]
    print(f"\n  {len(rows)} device(s) with a sip_uri; {eligible} auto-answer; "
          f"{registered} registered right now.", file=out)
    print(f"  {len(ready)} room(s) are dial-out eligible AND reachable by "
          f"registration at this moment.", file=out)
    print("  (An unregistered codec is usually just powered off — check "
          "again during school hours before reading anything into it.)",
          file=out)

    # -- which rule catches what we dial -------------------------------
    head("PREDICTED ROUTING FOR OUR DESTINATIONS")
    samples = []
    room = next((r for r in rows if r[4]), None)
    if room:
        dev, uri = room[0], room[1]
        samples.append((f"room, sip_uri ({dev.name})", uri))
        user = uri.split("@")[0]
        if dev.ip:
            samples.append((f"room, direct IP ({dev.name})", f"{user}@{dev.ip}"))
    samples.append(("Zoom CRC external site", ZOOM_CRC_SAMPLE))

    for label, dest in samples:
        rule = first_matching_rule(rules, dest)
        print(f"\n  {label}\n    destination: {dest}", file=out)
        if rule is None:
            print("    NO MATCHING OUTGOING RULE — a routing_rule-mode dial "
                  "to this would be refused.", file=out)
            continue
        out_loc = (locations_by_id.get(_tail(rule.get("outgoing_location")))
                   or "(call's own)")
        proxy = proxies_by_id.get(_tail(rule.get("sip_proxy"))) or "DNS"
        print(f"    would match: #{rule.get('priority')} {rule.get('name')!r} "
              f"-> {rule.get('called_device_type')} over "
              f"{rule.get('outgoing_protocol')}, out_loc={out_loc}, "
              f"proxy={proxy}", file=out)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=Path("sentinel_config.json"),
                    help="sentinel_config.json to read the pexip block and "
                         "device list from")
    ap.add_argument("--json", type=Path, nargs="?", const=Path("backups"),
                    metavar="PATH",
                    help="also write the raw snapshot; a directory gets a "
                         "timestamped filename (default: backups/)")
    ap.add_argument("--history", type=int, default=500,
                    help="how many recent outgoing participant records to "
                         "keep in the --json snapshot (default 500)")
    ap.add_argument("--match", metavar="DESTINATION",
                    help="just report which outgoing rule would catch this "
                         "destination, and exit")
    ap.add_argument("--watch", type=int, nargs="?", const=900, metavar="SECONDS",
                    help="instead of reporting, poll live participants for "
                         "this long (default 900) and print each new leg — "
                         "for observing a call someone else placed")
    ap.add_argument("--watch-interval", type=float, default=5.0,
                    help="seconds between polls in --watch mode (default 5)")
    args = ap.parse_args()

    from sentinel.config import load_config
    from sentinel.pexip import PexipClient

    cfg = load_config(args.config)
    if cfg.pexip is None or not cfg.pexip.address:
        print("No pexip block in the config — nothing to report on.",
              file=sys.stderr)
        return 2
    client = PexipClient(cfg.pexip)

    if args.match:
        prediction = match_destination(client, args.match)
        rules = prediction["routing_rules"]
        locations = prediction["locations_by_id"]
        proxies = prediction["proxies_by_id"]
        print(f"destination {args.match!r} parses to "
              f"{prediction['parsed_alias']!r}")
        for rule, hit in zip(rules, prediction["matches"], strict=False):
            flag = {True: "MATCH  ", False: "       ",
                    None: "REGEX? "}[hit]
            print(f"  {flag}{describe_rule(rule, locations, proxies)}")
        winner = prediction["winner"]
        print(f"\n  -> {'rule ' + repr(winner.get('name')) if winner else 'NO MATCH'}")
        return 0

    if args.watch:
        print(f"Watching {client.cfg.address} for {args.watch}s "
              f"(every {args.watch_interval}s). Ctrl-C to stop.",
              file=sys.stderr)

        def show_participant(participant):
            print(f"\n  [{datetime.now().strftime('%H:%M:%S')}] new participant")
            for field in ("conference", "call_direction", "destination_alias",
                          "source_alias", "remote_alias", "remote_address",
                          "protocol", "system_location", "signalling_node",
                          "proxy_node", "vendor", "call_quality"):
                if field in participant:
                    print(f"    {field:18s} {participant[field]}")

        captured = watch_participants(
            client, args.watch_interval, args.watch,
            participant_fn=show_participant,
            error_fn=lambda exc: print(f"  poll failed: {exc}", file=sys.stderr))
        print(f"\nWindow closed; {len(captured)} participant(s) seen.",
              file=sys.stderr)
        if args.json is not None:
            dest = args.json
            if dest.is_dir():
                stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
                dest = dest / f"pexip_watch_{stamp}.json"
            dest.write_text(json.dumps(captured, indent=2, default=str) + "\n",
                            encoding="utf-8")
            print(f"Capture written to {dest}", file=sys.stderr)
        return 0

    print(f"Reading {cfg.pexip.address} (read-only)...", file=sys.stderr)
    snap = gather(client, cfg, args.history)
    report(snap, cfg)

    if args.json is not None:
        dest = args.json
        if dest.is_dir():
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            dest = dest / f"pexip_routing_snapshot_{stamp}.json"
        dest.write_text(json.dumps(snap, indent=2, default=str) + "\n",
                        encoding="utf-8")
        print(f"\nRaw snapshot written to {dest}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
