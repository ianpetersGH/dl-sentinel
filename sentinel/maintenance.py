"""Maintenance: nightly database backups, housekeeping and the weekly and
monthly report files.

Its own thread, not the scheduler's, so `scheduling_enabled: false` does not
stop backups and daily work never delays a class.
"""

import json
import threading
import time
from datetime import datetime, timedelta, timezone

from .backup import flush_file, quarantine, verify_backup
from .closings.store import BODY_RETENTION_DAYS as CLOSINGS_BODY_RETENTION_DAYS
from .closings.store import \
    FETCH_RETENTION_DAYS as CLOSINGS_FETCH_RETENTION_DAYS
from .constants import (
    ALERT_RETENTION_DAYS,
    BACKUP_DIR,
    HEARTBEAT_MAINTENANCE,
    MAINTENANCE_TICK_SEC,
    POLL_HISTORY_RETENTION_DAYS,
)
from .digests import (
    LAST_MONTHLY_REPORT_SETTING,
    LAST_WEEKLY_REPORT_SETTING,
    write_monthly_report,
    write_weekly_report,
)
from .periodic import PeriodicThread
from .rollup import RollupJob
from .timeutil import DEFAULT_TIMEZONE, age_seconds, get_zone

EVENTS_RETENTION_DAYS = 400       # > 365 so year-over-year has both ends
BACKUP_PREFIX = "sentinel_history-"
BACKUP_HOUR = 3                   # local hour, after the 02:00 materialize
BACKUP_KEEP = 14
FEEDBACK_CHECK_INTERVAL_SEC = 3600
# Paused rooms are pinged daily before school; any that answer are unpaused.
PAUSED_RECHECK_HOUR = 6

BACKUP_SUFFIX = ".db"
LAST_BACKUP_SETTING = "last_backup"
LAST_MAINTENANCE_SETTING = "last_maintenance_date"
LAST_PAUSED_CHECK_SETTING = "last_paused_check"
LAST_FEEDBACK_CHECK_SETTING = "last_feedback_check"
# Integrity checks of backup files, by name and file identity, so a restart
# does not re-read every kept backup (2.17.2 on prod: 14 files, ~14 GB, more
# than 20 minutes before the first maintenance heartbeat).
VERIFIED_BACKUPS_SETTING = "verified_backups"
# Optional checks of already-written backups stop for the pass once this
# much time has gone; at least one runs per pass, so all are reached.
BACKUP_VERIFY_BUDGET_SEC = 20

# Report times are local wall clock in the configured zone.
WEEKLY_REPORT_WEEKDAY = 4         # Friday (Monday = 0)
WEEKLY_REPORT_TIME = "16:00"
MONTHLY_REPORT_DAY = 1            # after the nightly rollup/backup
MONTHLY_REPORT_TIME = "06:00"


class MaintenanceThread(PeriodicThread):
    """Nightly `VACUUM INTO` backup, retention pruning, the report files,
    and a heartbeat.

    Every pass is wrapped, tick() takes an injected clock, and daily work is
    guarded by a done-today marker rather than a time equality check.
    """

    label = "Maintenance"

    def __init__(self, db, log_fn, alerter=None, config=None,
                 backup_dir=BACKUP_DIR, keep=BACKUP_KEEP, hour=BACKUP_HOUR,
                 retention_days=POLL_HISTORY_RETENTION_DAYS,
                 events_retention_days=EVENTS_RETENTION_DAYS,
                 poll_interval=MAINTENANCE_TICK_SEC, now_fn=datetime.now,
                 paused_check_fn=None, paused_check_hour=PAUSED_RECHECK_HOUR,
                 feedback_check_fn=None,
                 feedback_interval_sec=FEEDBACK_CHECK_INTERVAL_SEC,
                 reports_dir=None, config_check_fn=None,
                 closings_store=None, monotonic_fn=time.monotonic,
                 verify_budget_sec=BACKUP_VERIFY_BUDGET_SEC,
                 defer_first_pass=False):
        super().__init__("SentinelMaintenance", poll_interval)
        self.db = db
        self.log = log_fn
        self.alerter = alerter
        self.config = config
        self.backup_dir = backup_dir
        self.keep = keep
        self.hour = hour
        self.retention_days = retention_days
        self.events_retention_days = events_retention_days
        self.now = now_fn
        # Pings paused rooms and resumes those that answer; injected.
        self.paused_check_fn = paused_check_fn
        self.paused_check_hour = paused_check_hour
        # The hourly HttpFeedback pass; run here, not on the job queue, so it
        # never contends with an operator's prepare/apply.
        self.feedback_check_fn = feedback_check_fn
        self.feedback_interval_sec = feedback_interval_sec
        self.rollup = RollupJob(db, config) if config is not None else None
        # Weekly and monthly report files go here; None writes none.
        self.reports_dir = reports_dir
        # The nightly codec config read (#537): called every pass with the
        # clock; it decides whether a pass is due and queues it as a job.
        self.config_check_fn = config_check_fn
        # The closings watcher's fetch log and raw bodies are pruned here
        # too (#583 C4); None prunes neither.
        self.closings_store = closings_store
        self._maintained_date = None
        self._paused_checked_date = None
        self._feedback_checked_at = None
        self.monotonic = monotonic_fn
        self._reported_date = None
        self._monthly_reported_month = None
        # path -> file identity of a passed / failed integrity check. Read by
        # /healthz threads, written here: guarded by _checks_lock.
        self._backup_checks = {}
        self._backup_failures = {}
        self._checks_lock = threading.Lock()
        self._checks_loaded = False
        self.verify_budget_sec = verify_budget_sec
        self._verify_deadline = None
        self._optional_verified = False
        # The service's first pass after a start does only light work and
        # its heartbeat; backups, the paused-room ping, the feedback sweep
        # and the codec config read wait for the next pass.
        self.defer_first_pass = defer_first_pass
        self._passes = 0

    # -- the tick -----------------------------------------------------

    def tick(self):
        """One maintenance pass."""
        now = self.now()
        zone = get_zone(self.config.timezone if self.config is not None
                        else DEFAULT_TIMEZONE)
        local = now.astimezone(zone)
        light = self.defer_first_pass and self._passes == 0
        self._passes += 1
        self._verify_deadline = self.monotonic() + self.verify_budget_sec
        self._optional_verified = False
        if not light:
            self._maybe_backup(local)
            self._verify_some_backups()
            self._maybe_check_paused(local)
            self._maybe_check_feedback(now)
            self._maybe_check_configs(now)
        if self.reports_dir is not None:
            self._maybe_weekly_report(local)
            self._maybe_monthly_report(local)
        self.db.record_heartbeat(HEARTBEAT_MAINTENANCE)

    def _maybe_backup(self, now):
        """Back up once a day and retry unfinished rollup/pruning passes.

        A successful copy is not a completed maintenance pass. Both markers
        survive restart; pruning waits for a verified copy and full rollup.
        """
        today = now.strftime("%Y-%m-%d")
        if self._maintained_date is None:
            self._maintained_date = self.db.get_setting(LAST_MAINTENANCE_SETTING)
        if now.hour < self.hour:
            return
        path = self.backup_dir / f"{BACKUP_PREFIX}{today}{BACKUP_SUFFIX}"
        try:
            self._recover_older_pending(path)
            self._ensure_backup(path)
            self.db.set_setting(LAST_BACKUP_SETTING, today)
            self._resolve_alert("Database Backup Failed")
        except Exception as e:
            # Not marked done: retry next tick, and alert now.
            self.log(f"Maintenance: DATABASE BACKUP FAILED ({e})")
            self._alert("Database Backup Failed",
                        f"DL Sentinel could not back up its database to "
                        f"{path}: {e}\n\nSchedules and the call log are the "
                        f"only data here that cannot be rebuilt. Check the "
                        f"disk and the backups folder.")
            return

        if self._maintained_date == today:
            return

        # Preserve every raw row and restore point while catch-up is
        # incomplete. A partial day's upserts are safe to repeat, but its
        # source polls and events must remain until the whole day succeeds.
        rolled_up = False
        if self.rollup is not None:
            yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                covered = self.rollup.catch_up(yesterday)
                if covered != yesterday:
                    raise RuntimeError("daily rollup did not confirm complete catch-up")
                rolled_up = True
                self._resolve_alert("Daily Rollup Failed")
            except Exception as e:
                self.log(f"Maintenance: daily rollup failed ({e}); keeping raw "
                         "history and backups for retry")
                self._alert("Daily Rollup Failed",
                            f"Daily history through {yesterday} is incomplete: {e}. "
                            f"Raw polls, events and backups are retained. The next "
                            f"maintenance pass retries; {path.name} is the "
                            "verified pre-prune backup.")

        if rolled_up:
            backups_pruned = self._prune_backups(current=path)
            pruned = self.db.fleet.prune_old_polls(self.retention_days)
            if pruned:
                self.log(f"Maintenance: pruned {pruned} poll row(s) older than "
                         f"{self.retention_days} days")
            pruned_events = self.db.fleet.prune_old_events(self.events_retention_days)
            if pruned_events:
                self.log(f"Maintenance: pruned {pruned_events} event row(s) "
                         f"older than {self.events_retention_days} days")
        # Alert/closing retention does not consume the rollup's source data.
        pruned_alerts = self.db.alerts.prune_old_alerts()
        if pruned_alerts:
            self.log(f"Maintenance: pruned {pruned_alerts} alert row(s) "
                     f"older than {ALERT_RETENTION_DAYS} days")
        self._prune_closings()
        if rolled_up and backups_pruned:
            self.db.set_setting(LAST_MAINTENANCE_SETTING, today)
            self._maintained_date = today

    @staticmethod
    def _identity(path):
        stat = path.stat()
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    def _load_checks(self):
        """Results saved by an earlier process, once per process."""
        with self._checks_lock:
            if self._checks_loaded:
                return
            self._checks_loaded = True
        try:
            saved = json.loads(self.db.get_setting(VERIFIED_BACKUPS_SETTING) or "{}")
        except (TypeError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            return
        with self._checks_lock:
            for name, identity in saved.items():
                if (isinstance(name, str) and name.startswith(BACKUP_PREFIX)
                        and isinstance(identity, list) and len(identity) == 5):
                    self._backup_checks.setdefault(self.backup_dir / name, tuple(identity))

    def _save_checks(self):
        with self._checks_lock:
            saved = {path.name: list(identity)
                     for path, identity in self._backup_checks.items()
                     if path.parent == self.backup_dir
                     and path.name.startswith(BACKUP_PREFIX)
                     and path.name.endswith(BACKUP_SUFFIX)}
        try:
            self.db.set_setting(VERIFIED_BACKUPS_SETTING, json.dumps(saved, sort_keys=True))
        except Exception as e:
            # A lost cache costs a re-check later, never a wrong answer.
            self.log(f"Maintenance: could not save backup check results ({e})")

    def _known_good(self, path, identity):
        self._load_checks()
        with self._checks_lock:
            return self._backup_checks.get(path) == identity

    def _known_bad(self, path, identity):
        with self._checks_lock:
            return self._backup_failures.get(path) == identity

    def backup_verified(self, name):
        """Whether backup `name` passed its integrity check and is unchanged
        since. Reads the file's identity only, never its pages."""
        path = self.backup_dir / name
        try:
            return self._known_good(path, self._identity(path))
        except OSError:
            return False

    def _forget(self, path):
        with self._checks_lock:
            self._backup_checks.pop(path, None)
            self._backup_failures.pop(path, None)

    def _verify_backup(self, path):
        """Cache an integrity check only while the file's identity is unchanged."""
        if path.is_symlink():
            raise ValueError("backup is not a regular file")
        identity = self._identity(path)
        if self._known_good(path, identity):
            return
        try:
            verify_backup(path)
        except Exception:
            with self._checks_lock:
                self._backup_failures[path] = identity
                self._backup_checks.pop(path, None)
            raise
        with self._checks_lock:
            self._backup_checks[path] = identity
            self._backup_failures.pop(path, None)
        self._save_checks()

    def _may_verify_optional(self):
        """Whether this pass may start one more check of an existing backup
        that nothing depends on yet: always the first, then within budget."""
        if not self._optional_verified:
            return True
        return self._verify_deadline is None or self.monotonic() < self._verify_deadline

    def _verify_some_backups(self):
        """Work through unchecked backups, newest first, within the pass's
        budget, so a restart never blocks on reading every kept file."""
        try:
            existing = sorted(
                (p for p in self.backup_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_SUFFIX}")
                 if p.is_file() and not p.is_symlink()), reverse=True)
        except OSError:
            return
        for path in existing:
            try:
                identity = self._identity(path)
            except OSError:
                continue
            if self._known_good(path, identity) or self._known_bad(path, identity):
                continue
            if not self._may_verify_optional():
                return
            self._optional_verified = True
            try:
                self._verify_backup(path)
            except Exception as error:
                self.log(f"Maintenance: backup {path.name} failed its check ({error})")

    def _ensure_backup(self, path):
        """Resume a completed staging copy or replace an invalid target safely."""
        pending = path.with_name(f".{path.name}.pending")
        for candidate in (path, pending):
            if not candidate.exists() and not candidate.is_symlink():
                continue
            try:
                self._verify_backup(candidate)
            except Exception as error:
                saved = quarantine(candidate)
                self._forget(candidate)
                self.log(f"Maintenance: kept invalid backup {saved.name} ({error})")
            else:
                if candidate == path:
                    return
                self._publish_pending(pending, path)
                self.log(f"Maintenance: recovered completed backup {path.name}")
                return
        size = self.db.backup_to(pending)
        self._verify_backup(pending)
        self._publish_pending(pending, path)
        self.log(f"Maintenance: backed up the database to {path.name} "
                 f"({size / 1024:.0f} KiB)")

    def _recover_older_pending(self, current):
        for pending in sorted(self.backup_dir.glob(f".{BACKUP_PREFIX}*{BACKUP_SUFFIX}.pending")):
            target = pending.with_name(pending.name[1:-len(".pending")])
            if target == current:
                continue
            try:
                self._verify_backup(pending)
                if target.exists():
                    raise ValueError("completed target already exists")
            except Exception as error:
                saved = quarantine(pending)
                self._forget(pending)
                self.log(f"Maintenance: kept interrupted backup {saved.name} ({error})")
            else:
                self._publish_pending(pending, target)
                self.log(f"Maintenance: recovered completed backup {target.name}")

    def _publish_pending(self, pending, target):
        # Completed files are never overwritten, including by a retry.
        # Hard-link publication is atomic and refuses an existing target.
        flush_file(pending)
        target.hardlink_to(pending)
        pending.unlink()
        # The same verified bytes under the published name. Linking can
        # change the inode's ctime, so record the identity as it is now.
        with self._checks_lock:
            verified = self._backup_checks.pop(pending, None) is not None
            self._backup_failures.pop(pending, None)
            if verified:
                self._backup_checks[target] = self._identity(target)
        if verified:
            self._save_checks()

    def _prune_closings(self):
        """Fetch rows first, so the bodies only they used go in the same
        pass."""
        if self.closings_store is None:
            return
        try:
            fetches = self.closings_store.prune_old_fetches()
            bodies = self.closings_store.prune_old_bodies()
        except Exception as e:
            self.log(f"Maintenance: closings prune failed ({e})")
            return
        if fetches or bodies:
            self.log(f"Maintenance: pruned {fetches} closings fetch row(s) "
                     f"older than {CLOSINGS_FETCH_RETENTION_DAYS} days and "
                     f"{bodies} raw page(s) older than "
                     f"{CLOSINGS_BODY_RETENTION_DAYS} days")

    def _maybe_check_paused(self, now):
        """Once a day, after PAUSED_RECHECK_HOUR, ping the paused rooms and
        resume any that answer. The marker is persisted and set before the
        sweep: a failed sweep waits until tomorrow."""
        if self.paused_check_fn is None:
            return
        today = now.strftime("%Y-%m-%d")
        if self._paused_checked_date is None:
            self._paused_checked_date = self.db.get_setting(
                LAST_PAUSED_CHECK_SETTING)
        if self._paused_checked_date == today or now.hour < self.paused_check_hour:
            return
        self._paused_checked_date = today
        self.db.set_setting(LAST_PAUSED_CHECK_SETTING, today)
        try:
            self.paused_check_fn()
        except Exception as e:
            self.log(f"Maintenance: paused-device recheck failed ({e})")

    def _maybe_check_feedback(self, now):
        """Every FEEDBACK_CHECK_INTERVAL_SEC, sweep the fleet's HttpFeedback
        slots and raise/resolve alerts. The last-run marker is persisted and
        set before the sweep."""
        if self.feedback_check_fn is None:
            return
        mono = self.monotonic()
        if self._feedback_checked_at is None:
            stored = self.db.get_setting(LAST_FEEDBACK_CHECK_SETTING)
            age = age_seconds(stored, now)
            if age is not None:
                self._feedback_checked_at = mono - age
        last = self._feedback_checked_at
        if last is not None and mono - last < self.feedback_interval_sec:
            return
        self._feedback_checked_at = mono
        self.db.set_setting(LAST_FEEDBACK_CHECK_SETTING,
                            now.astimezone(timezone.utc).isoformat())
        try:
            self.feedback_check_fn()
        except Exception as e:
            self.log(f"Maintenance: HTTP feedback health check failed ({e})")

    def _maybe_check_configs(self, now):
        if self.config_check_fn is None:
            return
        try:
            self.config_check_fn(now)
        except Exception as e:
            self.log(f"Maintenance: nightly codec config check failed ({e})")

    def _maybe_weekly_report(self, local):
        # Read back from settings so a restart does not resend it.
        if self._reported_date is None:
            self._reported_date = self.db.get_setting(LAST_WEEKLY_REPORT_SETTING)
        date_str = local.strftime("%Y-%m-%d")
        if local.weekday() != WEEKLY_REPORT_WEEKDAY or self._reported_date == date_str:
            return
        if local.strftime("%H:%M") < WEEKLY_REPORT_TIME:
            return
        self._reported_date = date_str
        self.db.set_setting(LAST_WEEKLY_REPORT_SETTING, date_str)
        write_weekly_report(self.db, self.alerter, self.config, local,
                            log_fn=self.log, reports_dir=self.reports_dir)

    def _maybe_monthly_report(self, local):
        """On MONTHLY_REPORT_DAY, report the month just ended."""
        if self._monthly_reported_month is None:
            self._monthly_reported_month = self.db.get_setting(
                LAST_MONTHLY_REPORT_SETTING)
        month_str = local.strftime("%Y-%m")
        if local.day != MONTHLY_REPORT_DAY or self._monthly_reported_month == month_str:
            return
        if local.strftime("%H:%M") < MONTHLY_REPORT_TIME:
            return
        self._monthly_reported_month = month_str
        self.db.set_setting(LAST_MONTHLY_REPORT_SETTING, month_str)
        write_monthly_report(self.db, self.alerter, self.config, local,
                             log_fn=self.log, reports_dir=self.reports_dir)

    def _prune_backups(self, current=None):
        """Keep the newest `keep` backups, touching only files this module
        named."""
        try:
            existing = sorted(
                p for p in self.backup_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_SUFFIX}")
                if p.is_file() and not p.is_symlink()
            )
        except OSError as e:
            self.log(f"Maintenance: could not list backups ({e})")
            return False

        # Newest first: within the pass's budget, the restore points most
        # likely to be needed are checked first. A file not yet checked
        # counts as unverified: kept, and never a reason to delete another.
        valid = []
        for path in reversed(existing):
            try:
                identity = self._identity(path)
            except OSError:
                continue
            if self._known_good(path, identity):
                valid.append(path)
                continue
            if self._known_bad(path, identity) or not self._may_verify_optional():
                continue
            self._optional_verified = True
            try:
                self._verify_backup(path)
            except Exception as error:
                self.log(f"Maintenance: keeping unverified backup {path.name} ({error})")
            else:
                valid.append(path)
        valid.sort()
        # Always keep this pass's restore point, even after a clock correction.
        others = [path for path in valid if path != current]
        slots = max(0, self.keep - (current in valid))
        complete = True
        for stale in others[:max(0, len(others) - slots)]:
            try:
                stale.unlink()
                self._forget(stale)
                self.log(f"Maintenance: removed old backup {stale.name}")
            except OSError as e:
                self.log(f"Maintenance: could not remove {stale.name} ({e})")
                complete = False
        return complete

    def latest_backup(self):
        """(name, iso timestamp, bytes) of the most recent backup, or None."""
        try:
            existing = sorted(
                p for p in self.backup_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_SUFFIX}")
                if p.is_file()
            )
        except OSError:
            return None
        if not existing:
            return None
        # Called by /healthz: never reads a backup's pages here (2.17.2 did,
        # and four request threads re-reading an 806 MB file froze the web
        # server for minutes). The newest backup whose integrity check
        # passed and whose file is unchanged since; before any has been
        # checked (a fresh start), the newest not known to be bad.
        # Maintenance checks them in its own thread.
        fallback = None
        for newest in reversed(existing):
            try:
                if newest.is_symlink():
                    continue
                stat = newest.stat()
                identity = self._identity(newest)
            except OSError:
                continue
            if self._known_good(newest, identity):
                return (newest.name,
                        datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                        stat.st_size)
            if fallback is None and not self._known_bad(newest, identity):
                fallback = (newest, stat)
        if fallback is not None:
            newest, stat = fallback
            return (newest.name,
                    datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    stat.st_size)
        return None

    def _alert(self, title, message):
        if self.alerter and not self.db.alerts.active_service_alerts(title):
            self.alerter.notify(title, message)

    def _resolve_alert(self, title):
        ids = [a["id"] for a in self.db.alerts.active_service_alerts(title)]
        resolved = self.db.alerts.resolve_alerts(ids, how="recovered")
        if resolved:
            self.log(f"Maintenance: resolved {title} ({resolved} alert(s))")
