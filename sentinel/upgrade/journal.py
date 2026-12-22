"""The updater's step journal: one JSON file per upgrade, rewritten
atomically after every step, read by the status endpoint on either
version of the code."""

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

JOURNAL_NAME = "journal.json"
LOG_NAME = "updater_log.txt"
MANIFEST_NAME = "manifest.json"

RUNNING = "running"
SUCCEEDED = "succeeded"
ROLLED_BACK = "rolled_back"
FAILED_DOWN = "failed_down"
REFUSED = "refused"          # preflight said no; nothing was changed
CLEARED = "cleared"          # operator cleared the journal; no recovery was done
FINAL_STATES = (SUCCEEDED, ROLLED_BACK, FAILED_DOWN, REFUSED, CLEARED)
REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def write_json(path, data):
    """Publish a complete JSON document, retaining the previous one on error.

    Windows readers can briefly deny replacement while the status endpoint
    opens a journal. Retry only that sharing/permission failure, with a
    bounded wait. Each writer owns its temporary file, so a concurrent
    writer cannot truncate or rename another writer's pending document.
    """
    path = Path(path)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=path.name + ".", suffix=".tmp", delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(data, fh, indent=1, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(len(REPLACE_RETRY_DELAYS) + 1):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == len(REPLACE_RETRY_DELAYS):
                    raise
                time.sleep(REPLACE_RETRY_DELAYS[attempt])
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def read_json(path):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return None


class Journal:
    def __init__(self, directory, data):
        self.dir = Path(directory)
        self.data = data

    @classmethod
    def create(cls, directory, upgrade_id, mode, from_build, to_build,
               steps):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        journal = cls(directory, {
            "upgrade_id": upgrade_id, "mode": mode,
            "from": from_build, "to": to_build,
            "state": RUNNING, "reason": None,
            "started": _now(), "ended": None,
            "backup_id": directory.name,
            "announced": False,
            "steps": [{"name": s, "status": "pending", "started": None,
                       "ended": None, "detail": None} for s in steps]})
        journal.save()
        return journal

    @classmethod
    def load(cls, directory):
        data = read_json(Path(directory) / JOURNAL_NAME)
        return cls(directory, data) if isinstance(data, dict) else None

    def save(self):
        write_json(self.dir / JOURNAL_NAME, self.data)

    def log(self, message):
        line = f"{_now()} {message}"
        with open(self.dir / LOG_NAME, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return line

    def _step(self, name):
        for step in self.data["steps"]:
            if step["name"] == name:
                return step
        step = {"name": name, "status": "pending", "started": None,
                "ended": None, "detail": None}
        self.data["steps"].append(step)
        return step

    def begin(self, name):
        step = self._step(name)
        step.update(status="running", started=_now())
        self.save()
        self.log(f"[{name}] started")

    def done(self, name, detail=None):
        step = self._step(name)
        step.update(status="done", ended=_now(), detail=detail)
        self.save()
        self.log(f"[{name}] done" + (f": {detail}" if detail else ""))

    def fail(self, name, detail):
        step = self._step(name)
        step.update(status="failed", ended=_now(), detail=detail)
        self.save()
        self.log(f"[{name}] FAILED: {detail}")

    def skip(self, name, detail=None):
        step = self._step(name)
        step.update(status="skipped", detail=detail)
        self.save()

    def finish(self, state, reason=None):
        self.data.update(state=state, reason=reason, ended=_now())
        self.save()
        self.log(f"finished: {state}" + (f" ({reason})" if reason else ""))

    @property
    def state(self):
        return self.data.get("state")


def latest_dir(backups_dir, prefixes=("upgrade_", "restore_")):
    """The directory of the newest journal under `backups_dir` (upgrades
    and restores), or None when there is none."""
    backups_dir = Path(backups_dir)
    if not backups_dir.is_dir():
        return None
    candidates = [p for p in backups_dir.iterdir()
                  if p.is_dir() and p.name.startswith(tuple(prefixes))
                  and (p / JOURNAL_NAME).is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p / JOURNAL_NAME).stat().st_mtime)


def latest(backups_dir, prefixes=("upgrade_", "restore_")):
    """The newest journal under `backups_dir`, or None (none there, or the
    newest could not be read just now)."""
    newest = latest_dir(backups_dir, prefixes)
    return Journal.load(newest) if newest else None
