"""One-at-a-time, process-local background jobs for agent fleet operations."""

import json
import threading
import traceback
import uuid
from collections import deque
from datetime import datetime, timezone


# What a completed job looks like in a listing (`summary_listing`). Only
# succeeded and failed jobs are ever completed.
COMPLETED_STATUSES = ("succeeded", "failed")
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 1000
_SUMMARY_FIELDS = ("id", "operation", "status", "submitted_at",
                   "started_at", "finished_at")
# Result fields small enough to carry in a summary, when a result has them.
_RESULT_HINTS = ("ok", "summary", "counts")
_HINT_MAX_CHARS = 2000
# How a per-room row in a job result names its room (narrow_job).
_ROOM_KEYS = ("room", "device_name", "name")


class JobBusyError(RuntimeError):
    """Raised when a second fleet operation is submitted while one runs."""


def _now():
    return datetime.now(timezone.utc).isoformat()


class JobManager:
    """Run exactly one operation at a time and retain 20 completed records.

    Jobs intentionally live only in memory. A process restart clears both the
    active operation and history; callers poll by id and resubmit if needed.
    """

    def __init__(self, retention=20, thread_factory=threading.Thread):
        self.retention = retention
        self._thread_factory = thread_factory
        self._lock = threading.Lock()
        self._active = None
        self._thread = None
        self._accepting = True
        self._completed = deque(maxlen=retention)

    def start(self, operation, fn):
        with self._lock:
            if not self._accepting:
                raise JobBusyError("fleet jobs are stopped; no new work is accepted")
            if self._active is not None:
                raise JobBusyError(
                    f"job {self._active['id']} ({self._active['operation']}) is already running")
            job = {
                "id": uuid.uuid4().hex,
                "operation": operation,
                "status": "running",
                "submitted_at": _now(),
                "started_at": _now(),
                "finished_at": None,
                "result": None,
                "error": None,
            }
            self._active = job
            try:
                thread = self._thread_factory(
                    target=self._run, args=(job, fn), daemon=True,
                    name=f"sentinel-agent-{operation}")
                self._thread = thread
                thread.start()
            except BaseException as exc:
                self._thread = None
                self._finish(job, "failed", None, self._error(exc))
                raise
            return self._public(job)

    def _run(self, job, fn):
        status, result, error = "failed", None, None
        try:
            result = fn()
        except BaseException as exc:
            error = self._error(exc)
            if not isinstance(exc, Exception):
                raise
        else:
            status = "succeeded"
        finally:
            with self._lock:
                self._finish(job, status, result, error)

    @staticmethod
    def _error(exc):
        return {"type": type(exc).__name__, "message": str(exc),
                "traceback": traceback.format_exc(limit=12)}

    def _finish(self, job, status, result, error):
        """Publish completion with the job lock held, even on start failure."""
        job.update(status=status, result=result, error=error, finished_at=_now())
        self._completed.appendleft(job)
        if self._active is job:
            self._active = None

    def begin_stop(self):
        """Close admission before the service stops producers of fleet jobs."""
        with self._lock:
            self._accepting = False

    def stop(self, timeout=10):
        self.begin_stop()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        return thread is None or not thread.is_alive()

    def resume(self):
        """Reopen admission only after a stopped worker has finished."""
        with self._lock:
            if self._active is not None:
                return False
            self._accepting = True
            return True

    @staticmethod
    def _public(job):
        # A shallow copy is enough: callers serialize it immediately and no
        # nested object is mutated after completion.
        return dict(job)

    def get(self, job_id):
        with self._lock:
            if self._active is not None and self._active["id"] == job_id:
                return self._public(self._active)
            for job in self._completed:
                if job["id"] == job_id:
                    return self._public(job)
        return None

    def list(self):
        with self._lock:
            active = self._public(self._active) if self._active else None
            completed = [self._public(job) for job in self._completed]
        return {"active": active, "completed": completed,
                "retention": self.retention}


def summarize_job(job):
    """One job without its result body: times, status, the error's type and
    message, the result's size in JSON characters, the length of each list
    in it, and its `ok`/`summary`/`counts` when they are small. A job that
    is already a summary (no `result` key) comes back as it is."""
    if "result" not in job:
        return dict(job)
    out = {key: job.get(key) for key in _SUMMARY_FIELDS}
    if "result_filter" in job:
        out["result_filter"] = job["result_filter"]
    error = job.get("error")
    if isinstance(error, dict):
        error = {"type": error.get("type"), "message": error.get("message")}
    out["error"] = error
    result = job.get("result")
    out["result_size"] = (0 if result is None
                          else len(json.dumps(result, default=str)))
    if isinstance(result, dict):
        lists = {key: len(value) for key, value in result.items()
                 if isinstance(value, (list, dict))}
        if lists:
            out["result_lengths"] = lists
        for key in _RESULT_HINTS:
            if key in result and len(json.dumps(
                    result[key], default=str)) <= _HINT_MAX_CHARS:
                out[f"result_{key}"] = result[key]
    elif isinstance(result, list):
        out["result_lengths"] = {"items": len(result)}
    return out


def narrow_job(job, *, summary=False, rooms=None):
    """One job made readable. `summary` drops the result body
    (`summarize_job`). `rooms` keeps, in every list of per-room rows in the
    result, only the rows for those rooms, and says what it left out: a
    fleet snapshot is megabytes, one room of it is not. A row's room is its
    `room`, `device_name` or `name`. Without either option the job comes
    back untouched, which is what an apply tool must be given.

    Applying it to its own output changes nothing, so the MCP adapter can
    run it on whatever a server of any version sends."""
    if rooms and "result_filter" not in job:
        job = _only_rooms(job, rooms)
    return summarize_job(job) if summary else job


def _row_room(row):
    if isinstance(row, dict):
        for key in _ROOM_KEYS:
            if isinstance(row.get(key), str):
                return row[key]
    return None


def _only_rooms(job, rooms):
    wanted = {name.casefold(): name for name in rooms}
    result = job.get("result")
    found, kept, dropped = set(), {}, {}
    if isinstance(result, dict):
        narrowed = dict(result)
        for key, value in result.items():
            if not (isinstance(value, list) and value
                    and all(_row_room(row) is not None for row in value)):
                continue
            rows = [row for row in value
                    if _row_room(row).casefold() in wanted]
            found.update(_row_room(row).casefold() for row in rows)
            kept[key], dropped[key] = len(rows), len(value) - len(rows)
            narrowed[key] = rows
        result = narrowed
    out = dict(job, result=result)
    out["result_filter"] = {
        "rooms": list(rooms), "kept": kept, "dropped": dropped,
        "not_found": [name for folded, name in wanted.items()
                      if folded not in found],
        "note": ("Only these rooms' rows are shown; everything else in the "
                 "result is as it was. A filtered plan is for reading: an "
                 "apply tool needs the whole job (get_job without rooms).")}
    return out


def summary_listing(listing, *, full=False, limit=DEFAULT_LIST_LIMIT,
                    operation=None, status=None):
    """`JobManager.list()`'s shape, narrowed: completed jobs filtered by
    operation and status, newest first, at most `limit`, and summarized
    unless `full`. Applying it to its own output changes nothing, so the
    MCP adapter can run it on whatever a server of any version sends."""
    completed = list(listing.get("completed") or [])
    total = listing.get("total_completed", len(completed))
    if operation:
        completed = [job for job in completed
                     if job.get("operation") == operation]
    if status:
        completed = [job for job in completed if job.get("status") == status]
    # A server that already filtered says how many matched before its limit.
    matched = listing.get("matched", len(completed))
    if limit is not None:
        completed = completed[:limit]
    if not full:
        completed = [summarize_job(job) for job in completed]
    # The active job is as JobManager.list() gives it: it has no result
    # until it finishes, when it moves to completed.
    out = {"active": listing.get("active"), "completed": completed,
           "total_completed": total, "matched": matched,
           "retention": listing.get("retention"),
           "full": bool(full), "limit": limit}
    if operation:
        out["operation"] = operation
    if status:
        out["status"] = status
    if not full:
        out["note"] = ("Summaries only. get_job(job_id) returns one job's "
                       "full result.")
    return out
