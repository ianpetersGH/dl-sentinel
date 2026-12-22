#!/usr/bin/env python3
"""Upgrade an existing DL Sentinel install in place, preserving its state
(the config the service rewrites, the history database, logs, reports).

Run it from the NEW package, pointed at the OLD install:

    python tools/upgrade_install.py --target "C:\\DLSentinel-Windows"

It prints a plan and writes nothing. Add --apply to perform the upgrade.
"""

import argparse
import json
import re
import shutil
import socket
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

# State the install owns: never copied from the package, never deleted. A
# preserve list fails safe: a forgotten entry leaves a stale file, not a lost one.
PRESERVED = {
    "sentinel_config.json",     # rewritten by the service on monitor toggles
    "sentinel_history.db",      # the fleet's only history
    "sentinel_log.txt",         # written by START_DLSENTINEL.bat or the boot task
    "sentinel_log.prev.txt",    # the boot task's previous run
    "RUN_AT_BOOT.bat",          # the boot task's wrapper (INSTALL_BOOT_TASK.bat)
    "reports",                  # generated HTML digests
    "backups",                  # prior upgrades and rollback records
    "staging",                  # staged release packages (#551)
    "updater",                  # the updater task's launcher (#551)
}

# The service's port, from START_DLSENTINEL.bat; never upgrade under it.
SERVICE_PORT = 8090

VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)


def read_version(root: Path):
    """The `__version__` of the install (or package) rooted at `root`,
    parsed rather than imported."""
    init = root / "sentinel" / "__init__.py"
    if not init.exists():
        return None
    match = VERSION_RE.search(init.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def looks_like_install(root: Path):
    """Whether `root` is a DL Sentinel install, so a mistyped --target that
    happens to exist cannot be handed to shutil.rmtree."""
    return (root / "dl_sentinel.py").is_file() and (root / "sentinel").is_dir()


def service_is_running(port=SERVICE_PORT, host="127.0.0.1"):
    """Whether something is listening on the service port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            return probe.connect_ex((host, port)) == 0
        except OSError:
            return False


def _load_config(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def compare_configs(shipped_path: Path, live_path: Path):
    """Differences between the packaged config and the one on the server.
    Report only: the live config always wins."""
    shipped, live = _load_config(shipped_path), _load_config(live_path)
    if shipped is None or live is None:
        return None

    def by_name(config):
        return {d.get("name"): d for d in config.get("devices", [])
                if isinstance(d, dict) and d.get("name")}

    shipped_devices, live_devices = by_name(shipped), by_name(live)
    monitor_changed = sorted(
        name for name in shipped_devices.keys() & live_devices.keys()
        if bool(shipped_devices[name].get("monitor", True))
        != bool(live_devices[name].get("monitor", True))
    )
    return {
        "keys_added": sorted(shipped.keys() - live.keys()),
        "keys_removed": sorted(live.keys() - shipped.keys()),
        "devices_added": sorted(shipped_devices.keys() - live_devices.keys()),
        "devices_removed": sorted(live_devices.keys() - shipped_devices.keys()),
        "monitor_differs": monitor_changed,
    }


def plan_upgrade(source: Path, target: Path):
    """What the upgrade would replace, preserve, and leave behind."""
    source_entries = sorted(p.name for p in source.iterdir())
    replace = [name for name in source_entries if name not in PRESERVED]
    preserve = sorted(name for name in PRESERVED if (target / name).exists())
    # Files the package no longer ships: reported, never deleted.
    stale = sorted(p.name for p in target.iterdir()
                   if p.name not in PRESERVED and p.name not in source_entries)
    return {"replace": replace, "preserve": preserve, "stale": stale}


def render_plan(source: Path, target: Path, plan, config_diff,
                from_version, to_version):
    lines = [
        "DL Sentinel upgrade plan",
        "=" * 60,
        f"  package (new):  {source}   version {to_version or 'unknown'}",
        f"  install (old):  {target}   version {from_version or 'unknown'}",
        "",
        f"REPLACE ({len(plan['replace'])}) - deleted from the install, then "
        "copied fresh from the package,",
        "  so modules dropped by this release do not linger and get imported:",
    ]
    lines += [f"    {name}" for name in plan["replace"]]
    lines += ["", f"PRESERVE ({len(plan['preserve'])}) - not touched:"]
    lines += [f"    {name}" for name in plan["preserve"]] or ["    (none found)"]

    if plan["stale"]:
        lines += ["", f"LEAVE IN PLACE ({len(plan['stale'])}) - in the install "
                      "but no longer shipped; review by hand:"]
        lines += [f"    {name}" for name in plan["stale"]]

    lines += ["", "CONFIG - the server's sentinel_config.json is kept as-is."]
    if config_diff is None:
        lines.append("    Could not read both configs; compare them by hand.")
    elif not any(config_diff.values()):
        lines.append("    No differences from the packaged config.")
    else:
        labels = [
            ("keys_added", "settings in the new package, absent on the server "
                           "(add by hand if this release needs them)"),
            ("keys_removed", "settings on the server the package no longer has "
                             "(usually harmless; retired keys)"),
            ("devices_added", "devices in the new package, absent on the server"),
            ("devices_removed", "devices on the server, absent from the package"),
            ("monitor_differs", "monitor flag differs - the server's value is "
                                "the real one and is being kept"),
        ]
        for key, label in labels:
            if config_diff[key]:
                lines.append(f"    {label}:")
                lines += [f"      - {name}" for name in config_diff[key]]
    return "\n".join(lines)


# Four attempts, at most 1.75 seconds waiting per operation. Do not retry
# perform_upgrade itself: its backups must never be replaced by partial code.
SWAP_RETRY_DELAYS = (0.25, 0.5, 1.0)


def _retry_file_operation(operation, *args, **kwargs):
    for attempt in range(len(SWAP_RETRY_DELAYS) + 1):
        try:
            return operation(*args, **kwargs)
        except OSError as exc:
            # copytree aggregates per-file OSErrors as shutil.Error, including
            # held files. Retry that aggregate too, with the same short bound.
            held = isinstance(exc, (PermissionError, shutil.Error))
            if (not held and getattr(exc, "winerror", None) not in (32, 33)
                    or attempt == len(SWAP_RETRY_DELAYS)):
                raise
            time.sleep(SWAP_RETRY_DELAYS[attempt])


def perform_upgrade(source: Path, target: Path, plan, backup_dir: Path,
                    backup_db=False):
    """Back up state, then replace code. Returns the backup directory."""
    backup_dir.mkdir(parents=True, exist_ok=False)
    for name in ("sentinel_config.json",):
        live = target / name
        if live.exists():
            shutil.copy2(live, backup_dir / name)
    if backup_db:
        db = target / "sentinel_history.db"
        if db.exists():
            # Copying only the main file drops committed WAL frames. SQLite
            # backup reads a coherent snapshot including those frames.
            destination = backup_dir / db.name
            try:
                with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as source_db, \
                        closing(sqlite3.connect(destination)) as target_db:
                    source_db.backup(target_db)
                    if target_db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise sqlite3.DatabaseError("backup failed integrity check")
            except BaseException:
                destination.unlink(missing_ok=True)
                raise

    for name in plan["replace"]:
        src, dst = source / name, target / name
        if src.is_dir():
            if dst.exists():
                _retry_file_operation(shutil.rmtree, dst)
            # The old tree was removed before copying. Overlaying only this
            # new tree lets a retry finish a partially copied destination.
            _retry_file_operation(shutil.copytree, src, dst, dirs_exist_ok=True)
        else:
            _retry_file_operation(shutil.copy2, src, dst)
    return backup_dir


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Upgrade a DL Sentinel install in place, keeping its "
                    "config, history database, and reports.")
    parser.add_argument("--target", default=r"C:\DLSentinel-Windows",
                        help="the install to upgrade (default: %(default)s)")
    parser.add_argument("--source", default=None,
                        help="the new package (default: the directory this "
                             "script was run from)")
    parser.add_argument("--apply", action="store_true",
                        help="perform the upgrade; without it nothing is written")
    parser.add_argument("--backup-db", action="store_true",
                        help="also copy sentinel_history.db into the backup. "
                             "Off by default: the upgrade never writes to it, "
                             "and the file is large enough that copying it "
                             "every time fills the disk.")
    parser.add_argument("--force", action="store_true",
                        help="upgrade even if the service is still listening")
    args = parser.parse_args(argv)

    source = (Path(args.source) if args.source
              else Path(__file__).resolve().parent.parent)
    target = Path(args.target)

    if not looks_like_install(source):
        return f"[ERROR] {source} is not a DL Sentinel package."
    if not target.exists():
        return (f"[ERROR] {target} does not exist. This upgrades an existing "
                "install; for a new machine, extract the package instead.")
    if not looks_like_install(target):
        return (f"[ERROR] {target} exists but is not a DL Sentinel install "
                "(no dl_sentinel.py and sentinel/). Refusing to touch it.")
    if source.resolve() == target.resolve():
        return (f"[ERROR] Source and target are the same directory ({target}). "
                "Extract the new package somewhere else first, then run this "
                "from there.")

    from_version, to_version = read_version(target), read_version(source)
    plan = plan_upgrade(source, target)
    config_diff = compare_configs(source / "sentinel_config.json",
                                  target / "sentinel_config.json")
    report = render_plan(source, target, plan, config_diff,
                         from_version, to_version)
    print(report)

    if not args.apply:
        print("\n[DRY RUN] Nothing was written. Re-run with --apply to upgrade.")
        return 0

    if service_is_running() and not args.force:
        return ("\n[ERROR] Something is still listening on port "
                f"{SERVICE_PORT}. Run STOP_DLSENTINEL.bat first, or pass "
                "--force if you know the port belongs to something else.")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = target / "backups" / f"upgrade_{stamp}"
    print(f"\n[BACKUP] Saving current state to {backup_dir} ...")
    perform_upgrade(source, target, plan, backup_dir, backup_db=args.backup_db)
    (backup_dir / "upgrade_report.txt").write_text(
        report + f"\n\nApplied {datetime.now().isoformat(timespec='seconds')}\n",
        encoding="utf-8")

    print(f"[OK] Replaced {len(plan['replace'])} item(s); "
          f"kept {len(plan['preserve'])}.")
    print(f"[OK] Upgraded {from_version or 'unknown'} -> "
          f"{to_version or 'unknown'} at {target}")
    print("\nNext: run START_DLSENTINEL.bat in the install (on a server with "
          "the start-on-boot task it runs the task) and confirm the "
          "dashboard loads.")
    return 0


if __name__ == "__main__":
    result = main()
    if isinstance(result, str):
        sys.exit(result)
    sys.exit(result)
