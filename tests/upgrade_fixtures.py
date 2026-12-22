"""Shared pieces for the agent-driven upgrade tests (#551): a fake install
tree, a fake release package, and a fake Windows for the updater."""

import importlib.util
import io
import json
import shutil
import sqlite3
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 12, 3, 16, 0, 0)          # a Thursday, after classes


def stale_backup_health(age="3d", name="sentinel_history-2026-11-30.db"):
    return {"backup": {"stale": True, "name": name,
                       "last": "2026-11-30T03:00:00"},
            "problems": [f"the newest database backup is {age} old ({name})"]}

# A stand-in dl_sentinel.py for packages: --check-config fails on a config
# with "bad": true, warns on "warn": "<text>", and prints the real format.
STUB_MAIN = '''import json, sys
args = sys.argv[1:]
cfg = json.load(open(args[args.index("--config") + 1]))
if cfg.get("bad"):
    print("Config error: bad is set", file=sys.stderr)
    sys.exit(1)
print("Config file OK")
if cfg.get("warn"):
    print("\\nWarnings:")
    print("  - " + cfg["warn"])
print("\\nEffective configuration:")
print("{}")
'''


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "upgrade_install_for_tests", ROOT / "tools" / "upgrade_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_tree(root, version, commit, extra=None):
    """The code half of an install or package at `root`."""
    root = Path(root)
    (root / "sentinel").mkdir(parents=True, exist_ok=True)
    (root / "sentinel" / "__init__.py").write_text(
        f'__version__ = "{version}"\n', "utf-8")
    (root / "sentinel" / "build_info.json").write_text(json.dumps(
        {"version": version, "commit": commit, "dirty": False,
         "built_at": "2026-12-01T20:00:00Z"}), "utf-8")
    (root / "dl_sentinel.py").write_text(STUB_MAIN, "utf-8")
    (root / "python_embed").mkdir(exist_ok=True)
    (root / "python_embed" / "python.exe").write_text(f"py {version}", "utf-8")
    (root / "tools").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "tools" / "upgrade_install.py",
                 root / "tools" / "upgrade_install.py")
    for name, text in (extra or {}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
    return root


def make_install(root, version="2.12.0", commit="aaa1111", config=None,
                 rows=3):
    root = write_tree(root, version, commit)
    (root / "sentinel_config.json").write_text(json.dumps(
        config if config is not None else
        {"devices": [{"name": "Room A"}], "web": {"api_token": "t"}},
        indent=2), "utf-8")
    db = sqlite3.connect(str(root / "sentinel_history.db"))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS t (n INTEGER)")
    db.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    db.commit()
    db.close()
    (root / "backups").mkdir(exist_ok=True)
    return root


def db_rows(root):
    db = sqlite3.connect(str(Path(root) / "sentinel_history.db"))
    try:
        return db.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        db.close()


def installed_version(root):
    text = (Path(root) / "sentinel" / "__init__.py").read_text("utf-8")
    return text.split('"')[1]


def package_zip(version="2.13.0", commit="bbb2222", patches=None, extra=None,
                dirty=False, mangle=None):
    """A release zip as bytes, laid out like tools/package_windows.py."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        base = "DLSentinel-Windows/"
        zf.writestr(base + "sentinel/__init__.py",
                    f'__version__ = "{version}"\n')
        zf.writestr(base + "sentinel/build_info.json", json.dumps(
            {"version": version, "commit": commit, "dirty": dirty,
             "built_at": "2026-12-01T20:00:00Z"}))
        zf.writestr(base + "dl_sentinel.py", STUB_MAIN)
        # No python_embed/: on Windows staging would execute a real
        # package's python.exe, and a fake one cannot run (WinError 216).
        # Without it, staging uses this interpreter, as for any package
        # that ships none.
        zf.writestr(base + "tools/upgrade_install.py",
                    (ROOT / "tools" / "upgrade_install.py").read_text("utf-8"))
        zf.writestr(base + "tools/remote_upgrade.py", "# stub\n")
        zf.writestr(base + "release_checks.md", "1. check it\n")
        for p in patches or []:
            zf.writestr(base + f"config_patches/{p['version']}.json",
                        json.dumps(p))
        for name, text in (extra or {}).items():
            zf.writestr(base + name, text)
        if mangle:
            mangle(zf)
    return buf.getvalue()


class FakeSystem:
    """Windows, as the updater sees it. The service is "running" when its
    task was started; /healthz reports the installed version."""

    def __init__(self, install, now=T0):
        self.install = Path(install)
        self.clock = now
        self.mono = 0.0
        self.tasks = {"DL Sentinel", "DL Sentinel Updater"}
        self.running = True
        self.foreign_pid = False
        self.disk = 50 * 2**30
        self.health_fail = False        # 503 forever
        self.health_fail_versions = set()   # 503 while this version runs
        self.wrong_build = False
        self.check_fail = False
        self.calls = []
        self.started_at = None

    # time
    def now(self):
        return self.clock

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.mono += seconds
        self.clock += timedelta(seconds=seconds)

    # tasks / processes
    def task_exists(self, name):
        return name in self.tasks

    def task_state(self, name):
        return 3 if name in self.tasks else None

    def end_task(self, name):
        self.calls.append(("end_task", name))
        if name == "DL Sentinel":
            self.running = False

    def run_task(self, name):
        self.calls.append(("run_task", name))
        if name not in self.tasks:
            raise RuntimeError(f"no task {name}")
        if name == "DL Sentinel":
            self.running = True
            self.started_at = self.clock

    def listener_pid(self, port):
        if self.foreign_pid:
            return 999
        return 4242 if self.running else None

    def process_image(self, pid):
        if pid == 999:
            return "C:\\Other\\other.exe"
        return str(self.install / "python_embed" / "python.exe")

    def kill(self, pid):
        self.calls.append(("kill", pid))
        self.running = False

    def port_free(self, port):
        return not self.running and not self.foreign_pid

    def disk_free(self, path):
        return self.disk

    def check_config(self, install, config_path):
        self.calls.append(("check_config", str(config_path)))
        cfg = json.loads(Path(config_path).read_text("utf-8"))
        if self.check_fail or cfg.get("bad"):
            return False, "Config error: bad"
        return True, "Config file OK"

    def healthz(self, port):
        if not self.running:
            return None, None
        version = installed_version(self.install)
        info = json.loads((self.install / "sentinel" / "build_info.json")
                          .read_text("utf-8"))
        if self.wrong_build:
            version = "9.9.9"
        stamp = self.clock.isoformat()
        body = {"build": {"version": version, "commit": info.get("commit")},
                "components": {n: {"alive": True, "last_ok": stamp}
                               for n in ("poller", "scheduler", "maintenance")}}
        if self.health_fail or version in self.health_fail_versions:
            return 503, body
        return 200, body
