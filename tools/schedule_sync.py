#!/usr/bin/env python3
"""Move the schedule between the repo's files and a server's database.

    python tools/schedule_sync.py                 show what applying would do
    python tools/schedule_sync.py --export        write the server into DIR
    python tools/schedule_sync.py --diff          server vs DIR, as a diff
    python tools/schedule_sync.py --apply         push DIR into the server

Writes nothing without --export or --apply. Every run compares the
fingerprint in `EXPORTED_FROM.json` with the live database and refuses, with
a diff, when the server has changed since the export (`--force` overrides).
An apply needs the service stopped, backs the database up first, never calls
Pexip, and restamps `EXPORTED_FROM.json` from what it wrote.
"""

import argparse
import json
import shutil
import socket
import sys
from datetime import datetime
from pathlib import Path

# The package root (for `sentinel`) and this directory (for `upgrade_install`).
_TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_TOOLS_DIR.parent))
sys.path.insert(0, str(_TOOLS_DIR))

from sentinel import __version__                              # noqa: E402
from sentinel import schedule_export, schedule_files          # noqa: E402
from sentinel.config import ConfigError, load_config          # noqa: E402
from sentinel.db import DB                                    # noqa: E402
from sentinel.http import call                                # noqa: E402
from sentinel.mcp_adapter import TOKEN_ENV, resolve_token     # noqa: E402
from sentinel.schedule_files import diff_text                 # noqa: E402,F401
from sentinel.schedule_apply import (apply_plan,              # noqa: E402
                                     plan_apply, render_plan)
from sentinel.timeutil import local_today                     # noqa: E402
from upgrade_install import SERVICE_PORT, service_is_running  # noqa: E402

DB_FILENAME = "sentinel_history.db"
CONFIG_FILENAME = "sentinel_config.json"
SCHEDULE_DIRNAME = "schedule"
EXPORT_PATH = "/api/schedule/export"

# Section headings for the summary printed after an apply, in the order
# apply_plan writes them.
SUMMARY_SECTIONS = ("classes", "rooms", "outside", "no_school",
                    "cancellations")


def read_directory(directory):
    """`{filename: text}` for whichever of the six files `directory` holds.
    Newlines are translated and a BOM dropped, so an Excel re-save of an
    export still fingerprints the same."""
    found = {}
    for filename in schedule_files.CSV_FILES + (schedule_files.METADATA_FILE,):
        path = Path(directory) / filename
        if path.is_file():
            found[filename] = path.read_text(encoding="utf-8-sig")
    return found


def recorded_fingerprint(on_disk):
    """The fingerprint `EXPORTED_FROM.json` claims, or None if unreadable."""
    raw = on_disk.get(schedule_files.METADATA_FILE)
    if raw is None:
        return None
    try:
        metadata = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return metadata.get("fingerprint") if isinstance(metadata, dict) else None


def fetch_live_export(base_url, token, timeout=30):
    """The five CSV bodies and the metadata from a running server."""
    url = base_url.rstrip("/") + EXPORT_PATH + "?format=json"
    _, _, raw = call("GET", url, headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/json"},
                     timeout=timeout)
    payload = json.loads(raw.decode("utf-8"))
    files = dict(payload.get("files") or {})
    missing = [name for name in schedule_files.CSV_FILES if name not in files]
    if missing:
        raise ValueError("the server did not return " + ", ".join(missing))
    return ({name: files[name] for name in schedule_files.CSV_FILES},
            payload.get("metadata") or {})


def local_export(db_path):
    """The same two values, read straight from an install's database. A
    class's `source_key`, which the apply matches by, is minted and kept."""
    db = DB(db_path)
    try:
        files = schedule_export.export_files(db)
    except Exception:
        db.close()
        raise
    metadata = schedule_export.export_metadata(
        schedule_files.schedule_fingerprint(files),
        socket.gethostname(), __version__)
    return db, files, metadata


def backup_database(target, backup_dir):
    """Copy the database and its WAL sidecars (which may hold committed
    data) into `backup_dir`."""
    copied = []
    for suffix in ("", "-wal", "-shm"):
        source = target / (DB_FILENAME + suffix)
        if source.exists():
            shutil.copy2(source, backup_dir / source.name)
            copied.append(source.name)
    return copied


def render_summary(summary):
    """The counts apply_plan returned, plus anything it could not do."""
    lines = []
    for section in SUMMARY_SECTIONS:
        counts = summary.get(section) or {}
        detail = ", ".join(f"{action} {count}"
                           for action, count in counts.items())
        lines.append(f"[OK] {section}: {detail}")
    for note in summary.get("notes") or []:
        lines.append(f"[NOTE] {note}")
    return "\n".join(lines)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Export, diff or apply DL Sentinel's golden schedule "
                    "(the five CSVs in schedule/).")
    parser.add_argument(
        "directory", nargs="?", metavar="DIR", default=None,
        help="the schedule directory (default: <target>/schedule)")
    parser.add_argument(
        "--target", default=None,
        help="the install to read or write (default: the directory this "
             "script was shipped in, i.e. the parent of tools/)")
    parser.add_argument(
        "--url", default=None,
        help="read a running server over HTTP instead of opening its "
             "database, e.g. http://192.0.2.10:8090. Works with --export "
             "and --diff, so a laptop can take an export without logging "
             "into the server; planning and applying need the database "
             "itself and refuse this.")
    parser.add_argument(
        "--token", default=None,
        help=f"bearer token for --url (defaults to ${TOKEN_ENV})")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--export", action="store_true",
        help="write the live schedule into DIR, overwriting the files there")
    mode.add_argument(
        "--diff", action="store_true",
        help="print the difference between DIR and the live schedule and "
             "stop. Exit code 1 means they differ, not that anything failed.")
    mode.add_argument(
        "--apply", action="store_true",
        help="push DIR into the server's database. Without it, the plan is "
             "printed and nothing is written.")
    parser.add_argument(
        "--force", action="store_true",
        help="apply even though the server's schedule has changed since "
             "this export was taken. Discards every change made on the "
             "server since then, including classes added there.")
    parser.add_argument(
        "--no-backup-db", action="store_true",
        help="skip copying sentinel_history.db into backups/ before "
             "applying. The copy is how this step is undone; skip it only "
             "when you have your own backup.")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    target = (Path(args.target) if args.target
              else Path(__file__).resolve().parent.parent)
    directory = (Path(args.directory) if args.directory
                 else target / SCHEDULE_DIRNAME)
    planning = not (args.export or args.diff)

    if args.url and planning:
        return ("[ERROR] --url can take an export or show a diff, but "
                "planning and applying read the install's own database. "
                "Run this on the server, without --url.")
    # Never rewrite the schedule under a running scheduler.
    if args.apply and service_is_running():
        return (f"[ERROR] Something is still listening on port "
                f"{SERVICE_PORT}. Run STOP_DLSENTINEL.bat first -- this "
                f"writes directly to the database the service is using.")

    if args.url:
        try:
            token = resolve_token(args.token)
        except ValueError as e:
            return f"[ERROR] {e}"

    db = None
    try:
        if args.url:
            try:
                files, metadata = fetch_live_export(args.url, token)
            except (OSError, ValueError, json.JSONDecodeError) as e:
                return f"[ERROR] Could not read {args.url}{EXPORT_PATH}: {e}"
        else:
            db_path = target / DB_FILENAME
            if not db_path.is_file():
                return (f"[ERROR] {db_path} does not exist. Point --target "
                        "at a DL Sentinel install, or pass --url to read a "
                        "server over HTTP.")
            try:
                db, files, metadata = local_export(db_path)
            except schedule_export.ExportError as e:
                return f"[ERROR] {e}"

        if args.export:
            written = schedule_export.write_export(str(directory), files,
                                                   metadata)
            print(f"[OK] Wrote the live schedule to {directory}:")
            for path in written:
                print(f"    {path}")
            print("\nNext: review the diff in git, then commit these files.")
            return 0

        on_disk = read_directory(directory)
        difference = diff_text(files, on_disk)

        if args.diff:
            if not difference:
                print(f"[OK] {directory} matches the live schedule.")
                return 0
            print(difference, end="")
            print(f"\n[DIFF] {directory} and the live schedule differ.")
            return 1

        return _plan_or_apply(args, target, directory, db, files, on_disk,
                              difference)
    finally:
        if db is not None:
            db.close()


def _plan_or_apply(args, target, directory, db, files, on_disk, difference):
    """The shared half: stale check, plan, and -- with --apply -- the write."""
    missing = [name for name in schedule_files.CSV_FILES
               if name not in on_disk]
    if missing:
        return (f"[ERROR] {directory} is missing " + ", ".join(missing) +
                ". Run --export to create the directory, or point DIR at "
                "the schedule/ folder in the package.")

    recorded = recorded_fingerprint(on_disk)
    if recorded is None:
        if args.apply:
            # No metadata means no stale check: refuse a blind overwrite.
            return (f"[ERROR] {directory} has no "
                    f"{schedule_files.METADATA_FILE}, so there is no record "
                    "of the server these files came from and no way to tell "
                    "whether that server has changed since. Take an export "
                    "first (--export) and reconcile the two by hand.")
        print(f"[WARN] {directory} has no {schedule_files.METADATA_FILE}; "
              "showing the plan without a staleness check.")
    elif recorded != schedule_files.schedule_fingerprint(files):
        if difference:
            print(difference, end="")
        print(f"\n[STALE] The server's schedule has changed since "
              f"{directory} was exported.")
        if not args.force:
            return ("[ERROR] Refusing to continue. Somebody changed the "
                    "schedule on the server after this export was taken -- "
                    "the diff above is what would be discarded. Re-export "
                    "(--export), reconcile the files, and try again; or "
                    "pass --force to overwrite the server anyway.")
        print("[FORCE] Continuing anyway; the changes above will be lost.")

    try:
        config = load_config(target / CONFIG_FILENAME)
    except ConfigError as e:
        return (f"[ERROR] Could not read {target / CONFIG_FILENAME}: {e}\n"
                "The class rows name rooms from it, and 'today' is a date "
                "in the timezone it configures.")
    today = local_today(config.timezone)

    plan = plan_apply(db, config, {name: on_disk[name]
                                   for name in schedule_files.CSV_FILES},
                      today)
    report = render_plan(plan)
    print(report)

    if not args.apply:
        print("\n[DRY RUN] Nothing was written. Re-run with --apply to push "
              "this schedule to the server.")
        return 0
    if plan.errors:
        return ("\n[ERROR] Nothing was written. Fix the errors above in "
                f"{directory} and run this again.")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = target / "backups" / f"schedule_apply_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    # Backup and report land before the first write; the copy is the undo.
    if not args.no_backup_db:
        copied = backup_database(target, backup_dir)
        print(f"\n[BACKUP] Copied {', '.join(copied)} to {backup_dir}")
    (backup_dir / "apply_report.txt").write_text(
        report + f"\n\nPlanned {datetime.now().isoformat(timespec='seconds')}"
                 f"\n", encoding="utf-8")

    try:
        summary = apply_plan(db, plan, today)
    except Exception as e:
        return (f"\n[ERROR] The schedule apply failed and was rolled back: {e}\n"
                f"The previous schedule is unchanged; backup: {backup_dir}.")

    with open(backup_dir / "apply_report.txt", "a", encoding="utf-8") as f:
        f.write(f"Applied {datetime.now().isoformat(timespec='seconds')}\n")
    print(render_summary(summary))
    restamp(directory, db, on_disk)
    print("\nNext: run START_DLSENTINEL.bat; new rooms are provisioned on "
          "start.")
    return 0


def restamp(directory, db, on_disk):
    """Rewrite `EXPORTED_FROM.json` from the schedule read back out of the
    database, so the next run's stale check matches what the apply wrote."""
    try:
        applied = schedule_export.export_files(db)
    except Exception as e:
        print(f"\n[WARN] The apply succeeded, but the schedule could not be "
              f"read back to restamp {schedule_files.METADATA_FILE}: {e}\n"
              f"        Take an export (--export) before the next apply, or "
              f"it will refuse as stale.")
        return
    metadata = schedule_export.export_metadata(
        schedule_files.schedule_fingerprint(applied),
        socket.gethostname(), __version__)
    path = Path(directory) / schedule_files.METADATA_FILE
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(schedule_export.metadata_text(metadata))
    print(f"[OK] Restamped {path}")

    if any(applied.get(name) != on_disk.get(name)
           for name in schedule_files.CSV_FILES):
        print(f"[NOTE] The schedule now on the server is not what "
              f"{directory} says (see the notes above). Take an export "
              f"(--export) and commit it, so the files match the server "
              f"again.")


if __name__ == "__main__":
    result = main()
    sys.exit(result)
