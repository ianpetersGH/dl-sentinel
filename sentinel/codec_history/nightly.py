"""The nightly codec config read (#537): one pass over every codec room
after school, then up to two retries an hour apart for the rooms that did
not answer.

The maintenance thread calls `tick(now)` every pass; a due pass is started
as a job on the one-at-a-time agent job runner, so it never runs beside an
operator's prepare/apply. A busy runner just means the next tick tries
again. Read-only towards codecs.
"""

import json
from datetime import datetime, timedelta

from ..jobs import JobBusyError
from ..timeutil import get_zone

NIGHTLY_HOUR = 18            # local, in the configured zone
NIGHTLY_RETRIES = 2
RETRY_GAP = timedelta(minutes=60)
NIGHTLY_SETTING = "codec_config_nightly"
JOB_OPERATION = "codec_config_check"


class NightlyConfigCheck:
    def __init__(self, history, start_job_fn, db, log_fn, hour=NIGHTLY_HOUR,
                 retries=NIGHTLY_RETRIES, retry_gap=RETRY_GAP):
        self.history = history
        self.start_job = start_job_fn
        self.db = db
        self.log = log_fn
        self.hour = hour
        self.retries = retries
        self.retry_gap = retry_gap

    def _load(self, today):
        try:
            state = json.loads(self.db.get_setting(NIGHTLY_SETTING) or "{}")
        except ValueError:
            state = {}
        if not isinstance(state, dict) or state.get("date") != today:
            state = {"date": today, "passes": 0, "last_at": None}
        return state

    def state(self):
        """The persisted marker, for the page: today's passes so far."""
        try:
            state = json.loads(self.db.get_setting(NIGHTLY_SETTING) or "{}")
        except ValueError:
            state = {}
        state = state if isinstance(state, dict) else {}
        return {"hour": self.hour, "retries": self.retries,
                "date": state.get("date"), "passes": state.get("passes", 0),
                "last_at": state.get("last_at")}

    def tick(self, now):
        """Start a due pass. Returns the job, or None when nothing is due."""
        config = self.history.config
        local = now.astimezone(get_zone(config.timezone))
        if local.hour < self.hour or config.in_school_hours(local):
            return None
        today = local.date().isoformat()
        state = self._load(today)
        passes = state["passes"]
        if passes > self.retries:
            return None
        if passes == 0:
            devices = self.history.monitored_devices()
            how = "nightly"
        else:
            last = datetime.fromisoformat(state["last_at"])
            if local - last < self.retry_gap:
                return None
            devices = self.history.unread_rooms()
            how = f"nightly retry {passes}"
        if not devices:
            state["passes"] = self.retries + 1
            self._save(state)
            return None
        try:
            job = self.start_job(
                JOB_OPERATION,
                lambda: self.history.check(devices, how=how))
        except JobBusyError:
            return None
        # Marked before the pass finishes: a failed pass waits for the next.
        state.update(passes=passes + 1, last_at=local.isoformat())
        self._save(state)
        self.log(f"Codec configs: {how} pass started for "
                 f"{len(devices)} room(s)")
        return job

    def _save(self, state):
        self.db.set_setting(NIGHTLY_SETTING, json.dumps(state))
