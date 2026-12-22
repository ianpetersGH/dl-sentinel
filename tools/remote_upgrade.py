#!/usr/bin/env python3
"""DL Sentinel updater (#551): run by the "DL Sentinel Updater" scheduled
task, never by hand except through RECOVER_DLSENTINEL.bat.

    remote_upgrade.py --request <install>\\staging\\current_request.json
    remote_upgrade.py --install <install> --restore [latest|<backup_id>]

An upgrade runs from the staged package (this file's own tree); a restore
runs from updater\\runtime, a copy RUN_UPDATER.bat makes first, so nothing
running is replaced underneath it. Progress is in
<install>\\backups\\<upgrade_or_restore_dir>\\journal.json and
updater_log.txt.
"""

import argparse
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))

from sentinel.upgrade.integrity import verify_release  # noqa: E402
from sentinel.upgrade.launch import scrub_request  # noqa: E402


def _installer():
    spec = importlib.util.spec_from_file_location(
        "upgrade_install", ROOT / "tools" / "upgrade_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--request", help="the request JSON the service wrote")
    parser.add_argument("--install", help="install directory (restore)")
    parser.add_argument("--restore", nargs="?", const="latest",
                        help="restore a backup: 'latest' or its id")
    args = parser.parse_args(argv)

    try:
        if args.request:
            request = json.loads(Path(args.request).read_text("utf-8"))
        elif args.restore and args.install:
            request = {"mode": "restore", "install_dir": args.install,
                       "backup_id": args.restore,
                       "upgrade_id": "manual-" + datetime.now().strftime("%Y%m%d%H%M%S"),
                       "requested_at": datetime.now().isoformat(timespec="seconds")}
        else:
            parser.error("give --request, or --install with --restore")
        if request.get("mode") == "upgrade":
            request["tree_sha256"] = verify_release(
                request["staging_dir"], request.get("manifest"), request.get("tree_sha256"),
                discard_legacy_caches=request.get("tree_sha256") is None)
        from sentinel.upgrade.system import WindowsSystem
        from sentinel.upgrade.updater import Updater
        installer = _installer() if request.get("mode") == "upgrade" else None
        journal = Updater(request, WindowsSystem(), installer=installer).run()
    finally:
        # The config values are only needed during the run; the config
        # now holds them. Leave no second copy in staging\.
        if args.request:
            scrub_request(args.request)
    print(f"{journal.state}: {journal.data.get('reason') or ''}".strip())
    print(f"journal: {journal.dir}")
    return 0 if journal.state in ("succeeded",) else 1


if __name__ == "__main__":
    sys.exit(main())
