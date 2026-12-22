#!/usr/bin/env python3
"""Apply this package's config_patches/ to an install's config, by hand.

The agent's upgrade (runbook section 23) applies config_patches/ itself. The
by-hand upgrade (UPGRADE_DLSENTINEL.bat) deliberately does not touch
sentinel_config.json. This is the missing step for a by-hand upgrade of a
release that ships a patch: the same ops, applied with the same code. Every
patch newer than the version being upgraded FROM is applied, in order.

Run it from the NEW package, with the service stopped:

    python_embed\\python.exe tools\\apply_config_patches.py --from-version 2.15.0

It prints the changes (secrets masked) and writes nothing. Add --apply to
write them. A "${laptop:<path>}" value is filled from this package's own
sentinel_config.json, which is the repository's (the laptop's) config, the
same source the agent sends. Before writing, the live file is copied to
backups\\sentinel_config.json.pre_patches_<timestamp>. Run
dl_sentinel.py --check-config afterwards, as the procedure says.
"""

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PACKAGE_ROOT))

from sentinel.upgrade import patches as patch_mod  # noqa: E402
from sentinel.upgrade import versions  # noqa: E402

sys.path.insert(0, str(PACKAGE_ROOT / "tools"))
from upgrade_install import (looks_like_install, read_version,  # noqa: E402
                             service_is_running)


def package_values(patches, package_config):
    """The ${laptop:...} values the patches need, from the package config;
    the paths it lacks are left out (and reported unresolved)."""
    out = {}
    for path in patch_mod.laptop_paths(patches):
        value = patch_mod.get_path(package_config, path)
        if value is patch_mod.MISSING:
            continue
        node = out
        parts = path.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return out


def plan(target, from_version, source=PACKAGE_ROOT):
    """(pending patches, new config, masked changes, unresolved paths)."""
    all_patches = patch_mod.load(source / patch_mod.PATCH_DIR)
    todo = patch_mod.pending(all_patches, from_version)
    live = json.loads((target / "sentinel_config.json").read_text("utf-8"))
    shipped = json.loads((source / "sentinel_config.json").read_text("utf-8"))
    new, changes, unresolved = patch_mod.apply(
        live, todo, package_values(todo, shipped))
    return todo, new, patch_mod.masked_changes(changes), unresolved


def render(todo, changes, unresolved, from_version):
    lines = [f"Config patches newer than {from_version}: "
             f"{', '.join(p['version'] for p in todo) or 'none'}"]
    for patch in todo:
        lines.append(f"  {patch['version']}: {patch.get('description', '')}")
    if not changes:
        lines.append("No changes: the install's config already has them.")
    for c in changes:
        after = json.dumps(c["after"], default=str)
        if len(after) > 160:
            after = after[:157] + "..."
        lines.append(f"  [{c['version']}] {c['op']} {c['path']}: {after}")
    if unresolved:
        lines.append("UNRESOLVED (this package's config lacks them): "
                     + ", ".join(sorted(set(unresolved))))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--target", default=r"C:\DLSentinel-Windows",
                        help="the install whose sentinel_config.json to patch")
    parser.add_argument("--from-version",
                        help="the version being upgraded from; default: the "
                             "install's version, if its code is not yet "
                             "this package's")
    parser.add_argument("--apply", action="store_true",
                        help="write the changes (default: print them only)")
    args = parser.parse_args(argv)

    target = Path(args.target)
    if not looks_like_install(target):
        print(f"[ERROR] {target} is not a DL Sentinel install.")
        return 1
    if target.resolve() == PACKAGE_ROOT.resolve():
        print("[ERROR] Run this from the NEW package, not from the install.")
        return 1
    package_version = read_version(PACKAGE_ROOT)
    from_version = args.from_version or read_version(target)
    if not from_version:
        print("[ERROR] Cannot read the install's version; pass "
              "--from-version.")
        return 1
    if not args.from_version and from_version == package_version:
        print(f"[ERROR] The install already runs {package_version}'s code, so "
              f"its version no longer says what it was upgraded from. Pass "
              f"--from-version (the version before this upgrade).")
        return 1
    try:
        versions.parse(from_version)
    except ValueError as e:
        print(f"[ERROR] --from-version: {e}")
        return 1

    try:
        todo, new, changes, unresolved = plan(target, from_version)
    except (OSError, ValueError, patch_mod.PatchError) as e:
        print(f"[ERROR] {e}")
        return 1
    print(render(todo, changes, unresolved, from_version))
    if unresolved:
        print("\n[ERROR] Nothing was written.")
        return 1
    if not args.apply or not changes:
        if changes:
            print("\nDry run: nothing was written. Add --apply to write it.")
        return 0
    if service_is_running():
        print("\n[ERROR] DL Sentinel is still running (port 8090). Stop it "
              "first: it rewrites sentinel_config.json. Nothing was written.")
        return 1

    config_path = target / "sentinel_config.json"
    backups = target / "backups"
    backups.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = backups / f"sentinel_config.json.pre_patches_{stamp}"
    shutil.copy2(config_path, backup)
    tmp = config_path.with_name(config_path.name + ".tmp")
    tmp.write_text(json.dumps(new, indent=2) + "\n", "utf-8")
    os.replace(tmp, config_path)
    print(f"\n[DONE] {len(changes)} change(s) written. The previous config is "
          f"{backup}.\nNow run, from the install:\n"
          f"  python_embed\\python.exe dl_sentinel.py --check-config")
    return 0


if __name__ == "__main__":
    sys.exit(main())
