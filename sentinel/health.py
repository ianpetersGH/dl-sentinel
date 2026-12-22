"""The service's self-report for /healthz: are the threads that dial
classes still ticking, and is there a recent database backup?"""

import time
from datetime import datetime, timedelta, timezone

from .build import build_info
from .constants import (
    HEARTBEAT_MAINTENANCE,
    HEARTBEAT_POLLER,
    HEARTBEAT_SCHEDULER,
    MAINTENANCE_TICK_SEC,
    SCHEDULER_TICK_SEC,
)
from .timeutil import format_age
from .timeutil import age_seconds as _age_seconds

BACKUP_STALE_SEC = 48 * 3600      # two missed nights is a fault, not a blip
HEARTBEAT_STALE_FACTOR = 4        # stale after this many of its own periods
HEARTBEAT_STALE_FLOOR_SEC = 120   # ...but never trip on a fast-ticking thread
STARTUP_GRACE_SEC = 120           # nothing is stale before it has had a turn


def service_health(service):
    """What /healthz reports: are the background threads still working?

    Compares each thread's heartbeat with its expected cadence. Returns
    (payload, ok); a missing or unreadable heartbeat is never healthy.
    """
    now = datetime.now(timezone.utc)
    uptime = max(0.0, time.monotonic() - service.started_monotonic)
    beats = service.db.get_heartbeats()
    problems = []

    def component(name, period_sec, expected, alive):
        beat = beats.get(name) or {}
        age = service.db.heartbeat_age(name)
        limit = max(period_sec * HEARTBEAT_STALE_FACTOR,
                    HEARTBEAT_STALE_FLOOR_SEC)
        # Grace window off started_at: a heartbeat from the previous run
        # is no evidence about this one.
        stale = bool(expected and uptime > STARTUP_GRACE_SEC
                     and (age is None or age > limit))
        if expected and not alive:
            problems.append(f"{name} thread is not running")
        elif stale:
            since = (f"in {format_age(timedelta(seconds=age))}"
                     if age is not None else "since this service started")
            problems.append(f"{name} has not completed a pass {since} "
                            f"(expected every {period_sec}s)")
        return {
            "expected": expected,
            "alive": alive,
            "period_sec": period_sec,
            "stale_after_sec": limit,
            "last_ok": beat.get("ts"),
            "age_sec": round(age, 1) if age is not None else None,
            "detail": beat.get("detail"),
            "stale": stale,
        }

    scheduler_on = bool(service.config.scheduling_enabled)
    components = {
        HEARTBEAT_POLLER: component(
            HEARTBEAT_POLLER, service.config.poll_interval_sec, True,
            bool(service.poller.thread and service.poller.thread.is_alive())),
        HEARTBEAT_SCHEDULER: component(
            HEARTBEAT_SCHEDULER, SCHEDULER_TICK_SEC, scheduler_on,
            service.scheduler_thread.is_alive()),
        HEARTBEAT_MAINTENANCE: component(
            HEARTBEAT_MAINTENANCE, MAINTENANCE_TICK_SEC, True,
            service.maintenance_thread.is_alive()),
    }

    backup = _backup_health(service, now, uptime, problems)
    # Open alerts are reported, not `problems`: the status code means
    # "the threads that dial classes are ticking".
    alerting = {"mode": "in-app", "active": service.db.alerts.active_alert_counts()}
    return {
        "ok": not problems,
        # Reported, never a `problem`.
        "dial_direction": service.dial_direction_state(),
        # Reported, never a `problem`.
        "build": build_info(),
        "started_at": service.started_at.isoformat(),
        "uptime_sec": round(uptime, 1),
        "generated_at": now.isoformat(),
        "devices": len(service.config.devices),
        "seconds_since_last_poll_outcome": (
            max(0.0, time.monotonic() - service.last_outcome_monotonic)
            if service.last_outcome_monotonic is not None else None),
        "components": components,
        "config": service.config_file_status(),
        "backup": backup,
        "alerting": alerting,
        "problems": problems,
    }, not problems


def _backup_health(service, now, uptime, problems):
    latest = service.maintenance_thread.latest_backup()
    if latest is None:
        # Before the first backup hour is fine; days with none is not.
        if uptime > BACKUP_STALE_SEC:
            problems.append("no database backup has ever been written")
        return {"last": None, "name": None, "age_sec": None,
                "bytes": None, "stale": uptime > BACKUP_STALE_SEC}
    name, ts, size = latest
    age = _age_seconds(ts, now)
    stale = age is None or age > BACKUP_STALE_SEC
    if age is None:
        problems.append(f"the newest database backup has an unknown age ({name})")
    elif stale:
        problems.append(
            f"the newest database backup is "
            f"{format_age(timedelta(seconds=age))} old ({name})")
    return {"last": ts, "name": name,
            "age_sec": round(age, 1) if age is not None else None,
            "bytes": size, "stale": stale,
            # False until maintenance has run its integrity check; /healthz
            # itself never reads a backup's pages.
            "verified": service.maintenance_thread.backup_verified(name)}
