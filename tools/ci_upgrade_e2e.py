#!/usr/bin/env python3
"""CI only (#583 C3): the real upgrade path on a GitHub-hosted Windows runner.

    python tools/ci_upgrade_e2e.py run --root C:\\DLS-ci --work <dir>
    python tools/ci_upgrade_e2e.py teardown --root C:\\DLS-ci --artifacts <dir>

`run` builds disposable packages (A as is, B/C/D with raised patch
versions), installs A under the shipped scheduled-task
layout (the installers' own PowerShell, pointed at the scratch folder and
a free port), starts it on a sandbox config, upgrades A -> B through the
HTTP API with DeployClient, then runs the drill B -> C with a simulated
health failure and expects the rollback to B. It then kills D's updater
after swap and recovers B through a copied runtime. An optional pinned
2.15.0 release ZIP replaces A to qualify the actual legacy server path.
`teardown` stops and
deletes the two tasks and copies journals and logs out for the artifact.

The unit tests drive the updater with a fake System; the 2026-12-03 stop
race (#581) only showed with real Windows process timing, which this has.

Never on a real server: it registers tasks named "DL Sentinel" and "DL
Sentinel Updater", so it refuses to run outside GitHub Actions on a
GitHub-hosted Windows runner, or where either task already exists. The
packages it builds drop the committed fleet config, and the install's
config is replaced with a sandbox one (no real device, no Pexip, no Zoom)
and checked before the first start. Standard library only.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sentinel.upgrade import client as deploy_client           # noqa: E402
from sentinel.upgrade.activity import updater_lock              # noqa: E402
from sentinel.upgrade.journal import (CLEARED, FINAL_STATES, ROLLED_BACK,  # noqa: E402
                                      RUNNING, SUCCEEDED, Journal, latest)
from sentinel.upgrade.system import WindowsSystem               # noqa: E402
from sentinel.upgrade.updater import (RESTORED_HEALTH,          # noqa: E402
                                      RESTORED_START, UPGRADE_STEPS, Updater)

SERVICE_TASK = "DL Sentinel"
UPDATER_TASK = "DL Sentinel Updater"
PACKAGE_DIR = "DLSentinel-Windows"
FLEET_CONFIG = "sentinel_config.json"
STATE_FILE = "e2e_state.json"
BASELINE_SHA256 = os.getenv("DL_SENTINEL_BASELINE_SHA256")
BASELINE_COMMIT = os.getenv("DL_SENTINEL_BASELINE_COMMIT")
# RFC 5737 TEST-NET-1: documentation space, never routed.
TEST_NET = ipaddress.ip_network("192.0.2.0/24")
DUMMY_IP = "192.0.2.10"
# Production markers that must never appear in the sandbox config: these
# generic ones, plus the fleet's own addresses and domains, read from the
# tracked fleet config (fleet_markers) rather than written here (#473).
PROD_MARKERS = ("zoomcrc", "pexip-mgmt")
HEALTH_TIMEOUT_SEC = 240
UPGRADE_TIMEOUT_SEC = 600
POLL_SEC = 3
# Files worth keeping from the install; never the config, database or
# code payloads.
ARTIFACT_PATTERNS = ("runtime_checks.txt", "backups/*/journal.json", "backups/*/updater_log.txt",
                     "backups/*/journal.before-clear.json",
                     "backups/*/journal.before-interruption.json",
                     "backups/*/manifest.json", "updater/*.txt",
                     "staging/*/manifest.json", "sentinel_log*.txt",
                     "RUN_AT_BOOT.bat", "updater/RUN_UPDATER.bat")


class E2EFailure(RuntimeError):
    pass


def say(text):
    print(f"[e2e {datetime.now():%H:%M:%S}] {text}", flush=True)


# -- guards ---------------------------------------------------------------

def refuse_unless_ci(env=None, os_name=os.name):
    """Raise unless this is a GitHub-hosted Windows runner."""
    env = os.environ if env is None else env
    if (os_name != "nt" or env.get("GITHUB_ACTIONS") != "true"
            or env.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise E2EFailure(
            "Refusing to run: this registers the 'DL Sentinel' scheduled "
            "tasks and is only for a GitHub-hosted Windows runner "
            "(GITHUB_ACTIONS=true, RUNNER_ENVIRONMENT=github-hosted).")


def task_exists(name):
    return subprocess.run(["schtasks", "/query", "/tn", name],
                          capture_output=True).returncode == 0


# -- the sandbox config ---------------------------------------------------

def _pbkdf2_hash(password):
    """A werkzeug-format password hash, so the config loads; nobody logs
    in, and the password is thrown away."""
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(),
                                 600000).hex()
    return f"pbkdf2:sha256:600000${salt}${digest}"


def sandbox_config(deploy_token):
    """A config that can reach nothing: one device on TEST-NET, no Pexip,
    no Zoom, no closings watcher. Scheduling is off to verify that both
    upgrade and rollback accept a deliberately disabled scheduler."""
    return {
        "poll_interval_sec": 60,
        "timezone": "America/New_York",
        "scheduling_enabled": False,
        "dial_direction": "codec",
        "tutoring": {"enabled": False},
        "far_end": {"enabled": False},
        "closings": {"mode": "off"},
        "zoom": {"account_id": "", "client_id": "", "client_secret": ""},
        "upgrade": {"health_timeout_sec": 180, "keep_versions": 2},
        "web": {
            "secret_key": secrets.token_hex(32),
            "api_token": secrets.token_hex(32),
            "deploy_token": deploy_token,
            "api_tokens": [{"name": "ci-reader", "token": secrets.token_hex(32),
                            "scopes": ["fleet.read"]}],
            "deploy_from": ["127.0.0.1"],
            "users": [{"username": "ci",
                       "password_hash": _pbkdf2_hash(secrets.token_urlsafe(16)),
                       "role": "admin"}],
        },
        "devices": [{"name": "CI Room", "school": "CI School",
                     "ip": DUMMY_IP, "monitor": False, "port": 443,
                     "protocol": "https", "username": "ci",
                     "password": "ci", "type": "codec"}],
    }


# Blocks the laptop has and the installed config does not: what a config
# patch copies with ${laptop:...} (2.17.0, #473). Documentation addresses.
# The patterns matter: they load compiled, and 2.17.0's --check-config could
# not print them, so the drill passed while every real upgrade failed (2.17.1).
LAPTOP_ONLY_BLOCKS = {
    "http_feedback": {"retired_servers": [
        {"hosts": ["192.0.2.228"], "reason": "a retired CI feedback server"}]},
    "fleet_policy": {"suppressed_diagnostics": ["SIPListenPortAndOutboundMode"],
                     "volatile_settings": [r"^Audio(?: \d+)? Input(?: \d+)? HDMI \d+ Mode(?: \d+)?$"],
                     "closure_excluded_schools": ["CI Infrastructure"]},
    "connection_types": [{"key": "partner", "label": "Partner",
                          "domains": ["vc.partner.example"]},
                         # A key of another length. Before 2.17.2
                         # validation_config() masked "key" to x's, so equal
                         # lengths collided; no longer required, still varied.
                         {"key": "uni", "label": "University",
                          "name_pattern": r"\buniversity\b"}],
}


def laptop_config(installed_path, work):
    """The drill's stand-in for the laptop's sentinel_config.json: the
    installed sandbox config plus LAPTOP_ONLY_BLOCKS, so a patch that
    copies a block from the laptop really adds it during the upgrade."""
    cfg = {**json.loads(installed_path.read_text("utf-8")), **LAPTOP_ONLY_BLOCKS}
    assert_sandbox(cfg)
    path = Path(work) / "laptop_config.json"
    path.write_text(json.dumps(cfg, indent=2) + "\n", "utf-8")
    return path


def fleet_markers(path=None):
    """Lower-cased addresses and domains of the real fleet: the Pexip host,
    device IPs and SIP domains, and the deploy_from hosts. Empty when the
    tree has no fleet config."""
    try:
        fleet = json.loads((path or ROOT / FLEET_CONFIG).read_text("utf-8"))
    except (OSError, ValueError):
        return set()
    markers = set()
    address = str((fleet.get("pexip") or {}).get("address") or "")
    markers.add(urllib.parse.urlparse(address).hostname or "")
    for dev in fleet.get("devices") or []:
        markers.add(str(dev.get("ip") or ""))
        markers.add(str(dev.get("sip_uri") or "").rpartition("@")[2])
    markers.update(str(h) for h in (fleet.get("web") or {}).get("deploy_from") or [])
    return {m.lower() for m in markers if m and m.lower() != "example.org"}


def assert_sandbox(cfg, markers=None):
    """Raise unless `cfg` cannot reach anything real. `markers` defaults to
    PROD_MARKERS plus fleet_markers()."""
    if markers is None:
        markers = (*PROD_MARKERS, *sorted(fleet_markers()))
    problems = []
    if cfg.get("pexip") is not None:
        problems.append("has a pexip block")
    zoom = cfg.get("zoom") or {}
    if any(str(v).strip() for v in zoom.values()):
        problems.append("has Zoom credentials")
    if (cfg.get("tutoring") or {}).get("enabled", True):
        problems.append("tutoring is not disabled")
    if (cfg.get("far_end") or {}).get("enabled", True):
        problems.append("the far-end check is not disabled")
    if (cfg.get("closings") or {}).get("mode") != "off":
        problems.append("the closings watcher is not off")
    devices = cfg.get("devices") or []
    if not devices:
        problems.append("has no devices")
    for dev in devices:
        try:
            inside = ipaddress.ip_address(str(dev.get("ip"))) in TEST_NET
        except ValueError:
            inside = False
        if not inside:
            problems.append(f"device {dev.get('name')!r} is at "
                            f"{dev.get('ip')!r}, outside {TEST_NET}")
    text = json.dumps(cfg).lower()
    # A fleet marker is named by kind only, so the log never lists the fleet.
    problems += [f"mentions {marker!r}" if marker in PROD_MARKERS
                 else "mentions a fleet address or domain"
                 for marker in markers if marker in text]
    if problems:
        raise E2EFailure("Not a sandbox config, refusing to start it: "
                         + "; ".join(problems))


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# -- packages -------------------------------------------------------------

VERSION_LINE = re.compile(r'^__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"', re.M)


def bump_version(init_text, patch_steps):
    """sentinel/__init__.py's text with the patch version raised."""
    match = VERSION_LINE.search(init_text)
    if not match:
        raise E2EFailure("no __version__ in sentinel/__init__.py")
    major, minor, patch = (int(g) for g in match.groups())
    new = f"{major}.{minor}.{patch + patch_steps}"
    return VERSION_LINE.sub(f'__version__ = "{new}"', init_text, count=1), new


def baseline_package(path):
    """Official v2.15.0 artifact, pinned independently of mutable release URLs."""
    path = Path(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if not BASELINE_COMMIT or digest != BASELINE_SHA256:
        raise E2EFailure("baseline does not match the pinned v2.15.0 release ZIP")
    with zipfile.ZipFile(path) as archive:
        info = json.loads(archive.read(f"{PACKAGE_DIR}/sentinel/build_info.json"))
    if info.get("version") != "2.15.0" or info.get("commit") != BASELINE_COMMIT or info.get("dirty"):
        raise E2EFailure("baseline release build identity does not match v2.15.0")
    say(f"official v2.15.0 ZIP: sha256={digest}, commit={info['commit']}")
    return path, info


def _git(*args, cwd=ROOT):
    done = subprocess.run(
        ["git", "-c", "user.name=upgrade-e2e",
         "-c", "user.email=upgrade-e2e@localhost", *args],
        cwd=str(cwd), capture_output=True, text=True)
    if done.returncode != 0:
        raise E2EFailure(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip()


def build_package(work, label, patch_steps, interrupt=False,
                  laptop_probe=False):
    """Build a package from a throwaway commit in its own worktree: the
    fleet config removed, the version raised by `patch_steps`. Committed,
    so build_info is clean and names its own commit, as a release is.
    `laptop_probe` adds a CI-only patch copying LAPTOP_ONLY_BLOCKS.
    Returns (zip path, build_info). Nothing is pushed."""
    src = work / f"src-{label}"
    _git("worktree", "add", "--detach", str(src), "HEAD")
    cache = ROOT / "tools" / ".cache"
    if cache.is_dir():
        shutil.copytree(cache, src / "tools" / ".cache", dirs_exist_ok=True)
    (src / FLEET_CONFIG).unlink(missing_ok=True)
    init = src / "sentinel" / "__init__.py"
    if patch_steps:
        text, version = bump_version(init.read_text("utf-8"), patch_steps)
        init.write_text(text, "utf-8")
        if laptop_probe:
            add_laptop_probe_patch(src, version)
    if interrupt:
        instrument_interruption(src)
    _git("add", "-A", cwd=src)
    _git("commit", "--allow-empty", "-q", "-m", f"upgrade-e2e {label} (CI only, not pushed)",
         cwd=src)
    say(f"building package {label}")
    done = subprocess.run([sys.executable, "tools/package_windows.py"],
                          cwd=str(src), capture_output=True, text=True)
    if done.returncode != 0:
        print(done.stdout[-4000:], done.stderr[-4000:])
        raise E2EFailure(f"package build {label} failed")
    built = src / "dist" / f"{PACKAGE_DIR}.zip"
    out = work / f"{label}.zip"
    shutil.copy2(built, out)
    with zipfile.ZipFile(out) as archive:
        info = json.loads(archive.read(
            f"{PACKAGE_DIR}/sentinel/build_info.json"))
    if info.get("dirty"):
        raise E2EFailure(f"package {label} is dirty: {info}")
    if not cache.is_dir() and (src / "tools" / ".cache").is_dir():
        shutil.copytree(src / "tools" / ".cache", cache)
    say(f"package {label}: {info['version']} ({info['commit']})")
    return out, info


def add_laptop_probe_patch(src, version):
    """A CI-only patch, at B's version, that copies LAPTOP_ONLY_BLOCKS from
    the laptop. The release's own ${laptop:...} patch (2.17.0) is pending
    only from an older build: from A at 2.17.0 or later it never applied,
    so the A->B check failed on every release from 2.17.0 on. This keeps
    the laptop path, and --check-config on its patterns, exercised whatever
    the release version. add_if_absent: a no-op when the release's own
    patch already added the blocks (the 2.15.0 baseline drill)."""
    patch = {"version": version,
             "description": "CI-only laptop-value probe",
             "ops": [{"op": "add_if_absent", "path": key,
                      "value": "${laptop:" + key + "}"}
                     for key in LAPTOP_ONLY_BLOCKS]}
    (src / "config_patches" / f"{version}.json").write_text(
        json.dumps(patch), "utf-8")


def instrument_interruption(src):
    """Only the disposable candidate commit pauses; no production pause flag."""
    updater = src / "sentinel" / "upgrade" / "updater.py"
    old = '        return f"replaced {len(plan[\'replace\'])} item(s)"'
    pause = (
        '        write_json(self.install / "staging" / "ci_after_swap.json",\n'
        '                   {"pid": os.getpid(), "parent_pid": os.getppid()})\n'
        '        while True:\n'
        '            time.sleep(1)  # CI-only process interruption probe\n')
    updater.write_text(_replace_once(updater.read_text("utf-8"), old,
                                     pause + old, "interruption probe"), "utf-8")
    version = VERSION_LINE.search((src / "sentinel" / "__init__.py").read_text("utf-8"))
    version = ".".join(version.groups())
    patch = {"version": version, "description": "CI-only temporary config value probe",
             "ops": [{"op": "set", "path": "web.secret_key",
                      "value": "${laptop:web.secret_key}"}]}
    (src / "config_patches" / f"{version}.json").write_text(json.dumps(patch), "utf-8")


# -- install ----------------------------------------------------------------

def _replace_once(text, old, new, what):
    count = text.count(old)
    if count != 1:
        raise E2EFailure(f"{what}: expected {old!r} once, found it {count} "
                         "times. The installer changed; update "
                         "tools/ci_upgrade_e2e.py to match.")
    return text.replace(old, new)


def installer_powershell(bat_text, kind, install, port):
    """The PowerShell half of a shipped installer, pointed at `install`
    and `port`. The boot installer stops before its reboot test."""
    marker = "#PS" + "START"
    start = bat_text.find("\n" + marker)
    if start < 0:
        raise E2EFailure(f"{kind}: no {marker} line")
    ps = bat_text[start + 1:]
    ps = _replace_once(ps, "$Install   = 'C:\\DLSentinel-Windows'",
                       f"$Install   = '{install}'", kind)
    if kind == "boot":
        ps = _replace_once(ps, "$Port      = 8090", f"$Port      = {port}",
                           kind)
        ps = _replace_once(ps, "--port 8090", f"--port {port}", kind)
        ps = _replace_once(ps, "    # 5. The test is a real reboot",
                           "    exit 0   # CI: never the reboot test\n"
                           "    # 5. The test is a real reboot", kind)
    return ps


def run_installer(install, kind, port, work):
    name = {"boot": "INSTALL_BOOT_TASK.bat",
            "updater": "INSTALL_UPDATER_TASK.bat"}[kind]
    bat = (install / "tools" / name).read_text("utf-8")
    script = work / f"{kind}_installer.ps1"
    script.write_text(installer_powershell(bat, kind, install, port),
                      "utf-8")
    done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy",
                           "Bypass", "-File", str(script)],
                          capture_output=True, text=True, timeout=300)
    print(done.stdout, done.stderr, flush=True)
    if done.returncode != 0:
        raise E2EFailure(f"{name} exited {done.returncode}")


def install_package(package, root, port, deploy_token, work):
    """Extract A, replace its config with the sandbox one, register the
    two tasks the shipped installers create."""
    for task in (SERVICE_TASK, UPDATER_TASK):
        if task_exists(task):
            raise E2EFailure(f"scheduled task {task!r} already exists; "
                             "this is not a clean runner")
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    with zipfile.ZipFile(package) as archive:
        archive.extractall(root)
    install = root / PACKAGE_DIR
    cfg = sandbox_config(deploy_token)
    assert_sandbox(cfg)
    config_path = install / FLEET_CONFIG
    config_path.write_text(json.dumps(cfg, indent=2) + "\n", "utf-8")
    # Read back what the service will read.
    assert_sandbox(json.loads(config_path.read_text("utf-8")))
    for leftover in ("sentinel_history.db", "sentinel_history.db-wal",
                     "sentinel_history.db-shm"):
        (install / leftover).unlink(missing_ok=True)
    run_installer(install, "boot", port, work)
    run_installer(install, "updater", port, work)
    return install, config_path


def check_packaged_runtime(install, legacy=False):
    """Exercise the shipped interpreter and parser, without loading config."""
    python = install / "python_embed" / "python.exe"
    commands = [
        [str(python), str(install / "tools" / "runtime_inventory.py"), str(install)],
        [str(python), "-c",
         "import sys,unittest; "
         f"sys.path.insert(0, {str(ROOT / 'tests')!r}); "
         "suite=unittest.defaultTestLoader.loadTestsFromNames("
         "['test_packaged_xml','test_codec_parse']); "
         "result=unittest.TextTestRunner(verbosity=2).run(suite); "
         "sys.exit(not result.wasSuccessful())"],
    ]
    if legacy:
        # Historical artifact predates the lock inventory and parser fix.
        # Record exactly what ran; only upgraded/restored current builds must
        # pass the new inventory and parser assertions.
        commands = [[str(python), "-c", "import sys,pyexpat; "
                     "print('legacy release Python:',sys.version); "
                     "print('legacy release Expat:',pyexpat.EXPAT_VERSION)"]]
    for command in commands:
        done = subprocess.run(command, capture_output=True, text=True,
                              encoding="utf-8", timeout=120, cwd=install)
        output = done.stdout + done.stderr
        with (install / "runtime_checks.txt").open("a", encoding="utf-8") as log:
            log.write(output + "\n")
        say(output)
        if done.returncode:
            raise E2EFailure("packaged runtime verification failed")


# -- health -----------------------------------------------------------------

def wait_healthy(install, port, build, started, timeout=HEALTH_TIMEOUT_SEC):
    """The updater's own health gate: /healthz names `build`, and the
    expected threads ticked since `started`."""
    checker = Updater({"install_dir": str(install), "port": port},
                      WindowsSystem())
    deadline = time.monotonic() + timeout
    why = "not checked"
    while time.monotonic() < deadline:
        ok, why = checker._healthy(build, started)
        if ok:
            return why
        time.sleep(POLL_SEC)
    raise E2EFailure(f"not healthy after {timeout} s: {why}")


# -- upgrades ---------------------------------------------------------------

class _NoReleases:
    """DeployClient always gets an explicit package here; GitHub is never
    asked."""

    def fetch(self, version):
        raise AssertionError("the e2e test never fetches a GitHub release")


def deploy(client, package, drill=False):
    """Stage `package`, apply it, and wait for the journal to be final.
    Returns (journal, status)."""
    staged = client.prepare(package_path=str(package))
    say(f"staged {staged['to']}; db_layout {staged.get('db_layout')}")
    if staged.get("flags"):
        raise E2EFailure(f"prepare raised flags: {staged['flags']}")
    accepted = client.apply(staged["token"], simulate_health_failure=drill,
                            allow_test_failure=drill)
    upgrade_id = accepted.get("upgrade_id")
    say(f"apply accepted: {upgrade_id}")
    deadline = time.monotonic() + UPGRADE_TIMEOUT_SEC
    last = None
    while time.monotonic() < deadline:
        try:
            status = client.status()
        except (deploy_client.DeployError, ValueError) as e:
            status = {"reachable": False, "detail": str(e)}
        journal = status.get("journal") if status.get("reachable") else None
        if journal and journal.get("upgrade_id") == upgrade_id:
            running = [s["name"] for s in journal.get("steps", [])
                       if s["status"] == "running"]
            now = (journal.get("state"), tuple(running))
            if now != last:
                say(f"journal {journal.get('state')}; running: "
                    f"{', '.join(running) or '-'}")
                last = now
            if journal.get("state") in FINAL_STATES:
                return journal, status
        time.sleep(POLL_SEC)
    raise E2EFailure(f"upgrade {upgrade_id} not final after "
                     f"{UPGRADE_TIMEOUT_SEC} s")


def _steps(journal):
    return {s["name"]: s for s in journal.get("steps", [])}


def check_upgrade(journal, install):
    """A -> B: succeeded, the steps in order and all done, a real stop,
    and a hot backup with its timings."""
    problems = []
    if journal.get("state") != SUCCEEDED:
        problems.append(f"state {journal.get('state')}: "
                        f"{journal.get('reason')}")
    names = [s["name"] for s in journal.get("steps", [])]
    if names != list(UPGRADE_STEPS):
        problems.append(f"steps {names}, expected {list(UPGRADE_STEPS)}")
    not_done = [f"{s['name']}={s['status']}" for s in journal.get("steps", [])
                if s["status"] != "done"]
    if not_done:
        problems.append("steps not done: " + ", ".join(not_done))
    stop = (_steps(journal).get("stop") or {}).get("detail") or ""
    if not stop.startswith("stopped"):
        problems.append(f"stop step says {stop!r}; the running service "
                        "was not seen stopping (#572, #581)")
    manifest_path = install / "backups" / journal["backup_id"] / \
        "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text("utf-8"))
    except (OSError, ValueError) as e:
        problems.append(f"no backup manifest: {e}")
        manifest = {}
    if manifest:
        if not (manifest.get("complete") and manifest.get("hot")):
            problems.append("backup manifest is not complete and hot")
        want = {"code_copy", "db_copy", "integrity", "hash", "config_copy"}
        missing = want - set(manifest.get("seconds") or {})
        if missing:
            problems.append(f"backup timings missing: {sorted(missing)}")
        if not manifest.get("db"):
            problems.append("the backup has no database copy")
    return problems


def check_drill(journal):
    """B -> C with a simulated health failure: rolled back, the database
    kept (same layout), the restored build started and healthy."""
    problems = []
    if journal.get("state") != ROLLED_BACK:
        problems.append(f"state {journal.get('state')}: "
                        f"{journal.get('reason')}")
    steps = _steps(journal)
    health = steps.get("health") or {}
    if health.get("status") != "failed" or \
            "simulated" not in (health.get("detail") or ""):
        problems.append(f"health step: {health}")
    restore = (steps.get("restore") or {}).get("detail") or ""
    if "database kept: layout unchanged" not in restore:
        problems.append(f"restore step says {restore!r}, expected the "
                        "database kept (layout unchanged)")
    for name in (RESTORED_START, RESTORED_HEALTH):
        if (steps.get(name) or {}).get("status") != "done":
            problems.append(f"{name}: {steps.get(name)}")
    return problems


def check_clear_journal(client, install, build):
    """Synthetic interrupted journal only, before the real A -> B upgrade.

    This exercises the Windows byte lock across processes and the real
    Task Scheduler COM query through the running service's signed route.
    """
    journal = Journal.create(install / "backups" / "upgrade_clear_probe",
                             "clear-probe", "upgrade", build, build, ["swap"])
    journal.begin("swap")
    payload = journal.dir / "code" / "probe.py"
    payload.parent.mkdir()
    payload.write_text("# synthetic backup\n", "utf-8")
    before = json.loads((journal.dir / "journal.json").read_text("utf-8"))
    with updater_lock(install):
        try:
            client.clear("clear-probe", "CI must refuse while the lock is held")
        except deploy_client.DeployError as exc:
            if "409" not in str(exc):
                raise E2EFailure(f"clear refusal was not HTTP 409: {exc}") from exc
        else:
            raise E2EFailure("clear accepted while an updater lock was held")
    if client.status().get("journal") != before:
        raise E2EFailure("refused clear changed the journal")
    cleared = client.clear("clear-probe", "CI synthetic interrupted run")
    if cleared.get("journal", {}).get("state") != CLEARED:
        raise E2EFailure(f"clear did not return cleared: {cleared}")
    evidence = json.loads((journal.dir / "journal.before-clear.json").read_text("utf-8"))
    if evidence != before or payload.read_text("utf-8") != "# synthetic backup\n":
        raise E2EFailure("clear changed the original evidence or backup payload")
    if client.status().get("journal", {}).get("state") != CLEARED:
        raise E2EFailure("cleared journal did not persist")
    say("journal clear: refused a held process lock, then cleared; evidence and backup kept")


def _build(info):
    return {"version": info["version"], "commit": info["commit"]}


def check_temporary_secrets(install, canary):
    """Check request/validation copies only; the live config intentionally owns it."""
    request = install / "staging" / "current_request.json"
    if request.exists():
        body = request.read_text("utf-8")
        if "config_values" in json.loads(body) or canary in body:
            raise E2EFailure("temporary config values remain in the updater request")
    for pattern in ("*/config_current.json", "*/config_preview.json", "*/.validate-*"):
        if list((install / "staging").glob(pattern)):
            raise E2EFailure("a temporary candidate validation copy remains")
    say("temporary request values and validation config copies are absent")


def check_windows_processes(install, port, build, work):
    """Real same-image foreign listener refusal, Sentinel stop, UTF-8 tee."""
    python = install / "python_embed" / "python.exe"
    helper = install / "tools" / "stop_service.py"
    foreign_port = free_port()
    marker = work / "foreign-listener.ready"
    code = ("import socket,time; from pathlib import Path; "
            "s=socket.socket(); s.bind(('127.0.0.1'," + str(foreign_port) + ")); "
            "s.listen(); Path(" + repr(str(marker)) + ").touch(); time.sleep(120)")
    foreign = subprocess.Popen([str(python), "-X", "utf8", "-c", code],
                               stdin=subprocess.DEVNULL, cwd=work)
    try:
        deadline = time.monotonic() + 20
        while not marker.exists() and foreign.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if not marker.exists():
            raise E2EFailure("foreign-listener probe did not start")
        refused = subprocess.run([str(python), str(helper), "--install", str(install),
                                  "--port", str(foreign_port)], capture_output=True,
                                 encoding="utf-8", timeout=60)
        if refused.returncode == 0 or foreign.poll() is not None:
            raise E2EFailure("STOP did not preserve a foreign listener using the installed Python")
    finally:
        if foreign.poll() is None:
            foreign.kill()
        foreign.wait(timeout=10)
        marker.unlink(missing_ok=True)
    stopped = subprocess.run([str(python), str(helper), "--install", str(install),
                               "--port", str(port)], capture_output=True,
                              encoding="utf-8", timeout=90)
    if stopped.returncode or not WindowsSystem().port_free(port):
        raise E2EFailure("STOP did not stop the verified Sentinel listener")
    deadline = time.monotonic() + 20
    while WindowsSystem().task_state(SERVICE_TASK) == 4:
        if time.monotonic() >= deadline:
            raise E2EFailure("the stopped Sentinel task did not exit")
        time.sleep(0.2)
    started = datetime.now()
    WindowsSystem().run_task(SERVICE_TASK)
    wait_healthy(install, port, build, started)
    command = next(line for line in (install / "START_DLSENTINEL.bat").read_text("utf-8").splitlines()
                   if ' -c "' in line)
    tee = command.split(' -c "', 1)[1].removesuffix('"')
    sample = "Café → ready\n".encode("utf-8")
    result = subprocess.run([str(python), "-X", "utf8", "-c", tee], input=sample,
                            capture_output=True, cwd=work, timeout=20)
    if (result.returncode or result.stdout.replace(b"\r\n", b"\n") != sample
            or (work / "sentinel_log.txt").read_bytes().replace(b"\r\n", b"\n") != sample):
        raise E2EFailure("the shipped launcher tee did not preserve UTF-8 bytes")
    say("STOP preserved a foreign listener, stopped verified Sentinel; UTF-8 tee round trip passed")


def check_interruption(client, package, install, port, previous, canary):
    """Kill real updater processes after swap, then use the recovery runtime."""
    staged = client.prepare(package_path=str(package))
    if staged.get("flags"):
        raise E2EFailure(f"interruption candidate raised flags: {staged['flags']}")
    accepted = client.apply(staged["token"])
    marker = install / "staging" / "ci_after_swap.json"
    deadline = time.monotonic() + UPGRADE_TIMEOUT_SEC
    while not marker.exists() and time.monotonic() < deadline:
        current = latest(install / "backups")
        if (current is not None and current.data.get("upgrade_id") == accepted["upgrade_id"]
                and current.state in FINAL_STATES):
            raise E2EFailure(f"interruption candidate ended before swap: {current.data.get('reason')}")
        time.sleep(0.5)
    if not marker.exists():
        raise E2EFailure("interruption candidate never reached the completed swap")
    processes = json.loads(marker.read_text("utf-8"))
    stuck = latest(install / "backups")
    if (stuck is None or stuck.state != RUNNING
            or stuck.data.get("upgrade_id") != accepted["upgrade_id"]
            or _steps(stuck.data)["swap"]["status"] != "running"):
        raise E2EFailure("interruption did not find the expected running swap journal")
    before = stuck.data.copy()
    evidence = stuck.dir / "journal.before-interruption.json"
    evidence.write_text(json.dumps(before, indent=1), "utf-8")
    system = WindowsSystem()
    # Kill the bootstrap first, so it cannot scrub in finally when its child
    # dies. Both images must belong to this guarded, disposable install.
    for pid in (processes["parent_pid"], processes["pid"]):
        details = system.process_details(pid)
        image = Path((details or {}).get("ExecutablePath") or "")
        if not details or not image.is_relative_to(install):
            raise E2EFailure("interruption PID is not owned by the scratch install")
        system.kill(pid)
    system.end_task(UPDATER_TASK)
    deadline = time.monotonic() + 30
    while any(system.process_details(pid) for pid in processes.values()):
        if time.monotonic() >= deadline:
            raise E2EFailure("interrupted updater processes did not exit")
        time.sleep(0.2)
    request_path = install / "staging" / "current_request.json"
    if canary not in request_path.read_text("utf-8"):
        raise E2EFailure("interruption failed to exercise stale temporary secret cleanup")
    if Journal.load(stuck.dir).data != before:
        raise E2EFailure("killing the updater changed the unfinished journal")
    # Same copied runtime as RECOVER_DLSENTINEL.bat. A request supplies CI's
    # free port; the interactive launcher intentionally retains port 8090.
    runtime = install / "updater" / "ci-recovery"
    for name in ("python_embed", "sentinel", "tools"):
        shutil.copytree(install / name, runtime / name)
    recovery = runtime / "request.json"
    recovery.write_text(json.dumps({"mode": "restore", "upgrade_id": "ci-recovery",
        "install_dir": str(install), "backup_id": stuck.dir.name, "port": port}), "utf-8")
    started = datetime.now()
    result = subprocess.run([str(runtime / "python_embed" / "python.exe"), "-B", "-X", "utf8",
                             str(runtime / "tools" / "remote_upgrade.py"), "--request", str(recovery)],
                            capture_output=True, encoding="utf-8", timeout=UPGRADE_TIMEOUT_SEC,
                            cwd=runtime)
    say(result.stdout + result.stderr)
    recovered = Journal.load(stuck.dir)
    if result.returncode or recovered.state != ROLLED_BACK:
        raise E2EFailure("interrupted upgrade did not recover the prior build")
    if json.loads(evidence.read_text("utf-8")) != before:
        raise E2EFailure("recovery lost the original interrupted evidence")
    if not (stuck.dir / "manifest.json").is_file() or not (stuck.dir / "code").is_dir():
        raise E2EFailure("recovery lost the backup needed for diagnosis")
    wait_healthy(install, port, previous, started)
    check_packaged_runtime(install)
    check_temporary_secrets(install, canary)
    say("real updater interruption recovered the previous build; evidence and backup preserved")


def run(args):
    refuse_unless_ci()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    root = Path(args.root)
    port = args.port or free_port()
    deploy_token = secrets.token_hex(32)
    (work / STATE_FILE).write_text(json.dumps(
        {"root": str(root), "port": port}), "utf-8")

    pkg_a, info_a = (baseline_package(args.baseline_package) if args.baseline_package
                     else build_package(work, "A", 0))
    pkg_b, info_b = build_package(work, "B", 1, laptop_probe=True)
    pkg_c, info_c = build_package(work, "C", 2)
    pkg_d, _info_d = build_package(work, "D", 3, interrupt=True)

    install, config_path = install_package(pkg_a, root, port, deploy_token,
                                           work)
    say(f"installed A at {install}, port {port}")
    check_packaged_runtime(install, legacy=bool(args.baseline_package))
    started = datetime.now()
    assert_sandbox(json.loads(config_path.read_text("utf-8")))
    subprocess.run(["schtasks", "/run", "/tn", SERVICE_TASK], check=True)
    say("A: " + wait_healthy(install, port, _build(info_a), started))

    # Laptop values for ${laptop:...} patches come from the sandbox config
    # plus LAPTOP_ONLY_BLOCKS, never the checkout's fleet config.
    deploy_client.REPO_CONFIG = laptop_config(config_path, work)
    client = deploy_client.DeployClient(f"http://127.0.0.1:{port}",
                                        deploy_token, releases=_NoReleases())

    check_clear_journal(client, install, _build(info_a))
    failures = []
    journal, _status = deploy(client, pkg_b)
    print(json.dumps(journal, indent=1), flush=True)
    failures += [f"A->B: {p}" for p in check_upgrade(journal, install)]
    installed = json.loads(config_path.read_text("utf-8"))
    failures += [f"A->B: the config patch did not add {key} from the laptop"
                 for key, value in LAPTOP_ONLY_BLOCKS.items()
                 if installed.get(key) != value]
    if failures:
        raise E2EFailure("\n  ".join(["upgrade e2e failed:"] + failures))
    say("backup step: " + str(_steps(journal).get("backup", {}).get("detail")))
    say("B: " + wait_healthy(install, port, _build(info_b), started))
    check_packaged_runtime(install)
    canary = json.loads(config_path.read_text("utf-8"))["web"]["secret_key"]
    check_temporary_secrets(install, canary)
    check_windows_processes(install, port, _build(info_b), work)

    drill_started = datetime.now()
    journal, _status = deploy(client, pkg_c, drill=True)
    print(json.dumps(journal, indent=1), flush=True)
    failures += [f"drill B->C: {p}" for p in check_drill(journal)]
    if failures:
        raise E2EFailure("\n  ".join(["upgrade e2e failed:"] + failures))
    say("after the drill: " + wait_healthy(install, port, _build(info_b),
                                           drill_started))
    check_packaged_runtime(install)
    check_temporary_secrets(install, canary)
    check_interruption(client, pkg_d, install, port, _build(info_b), canary)
    say(f"passed: {info_a['version']} -> {info_b['version']} succeeded; "
        f"drill to {info_c['version']} rolled back to {info_b['version']}")
    return 0


# -- teardown ---------------------------------------------------------------

def collect_artifacts(install, dest):
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for pattern in ARTIFACT_PATTERNS:
        for path in install.glob(pattern):
            if path.is_file():
                target = dest / path.relative_to(install)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                copied += 1
    return copied


def teardown(args):
    refuse_unless_ci()
    root = Path(args.root)
    for task in (SERVICE_TASK, UPDATER_TASK):
        subprocess.run(["schtasks", "/end", "/tn", task], capture_output=True)
    # Whatever still runs from the scratch install (the service, an
    # updater mid-run) goes, so its files can be read and deleted.
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process | Where-Object "
                    f"{{ $_.ExecutablePath -like '{root}\\*' }} | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                   capture_output=True)
    for task in (SERVICE_TASK, UPDATER_TASK):
        subprocess.run(["schtasks", "/delete", "/tn", task, "/f"],
                       capture_output=True)
    install = root / PACKAGE_DIR
    if install.is_dir():
        say(f"copied {collect_artifacts(install, Path(args.artifacts))} "
            f"file(s) to {args.artifacts}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="build, install, upgrade, drill")
    p_run.add_argument("--root", required=True,
                       help="scratch folder for the install")
    p_run.add_argument("--work", required=True,
                       help="scratch folder for builds")
    p_run.add_argument("--port", type=int, default=None)
    p_run.add_argument("--baseline-package", help="pinned official v2.15.0 ZIP instead of current A")
    p_down = sub.add_parser("teardown", help="remove the tasks, keep logs")
    p_down.add_argument("--root", required=True)
    p_down.add_argument("--artifacts", required=True)
    args = parser.parse_args(argv)
    try:
        return run(args) if args.command == "run" else teardown(args)
    except E2EFailure as e:
        print(f"[e2e] FAILED: {e}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
