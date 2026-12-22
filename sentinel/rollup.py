"""RollupJob: nightly per-room daily stats.

Polls are pruned to 30 days, so each day becomes one daily_room_stats row
per device, kept forever, with school-hours and 24-hour availability apart.
Driven by MaintenanceThread.tick().
"""

from datetime import datetime, timedelta

from .constants import (
    POLL_HISTORY_RETENTION_DAYS,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_WARN,
)

LAST_ROLLUP_SETTING = "last_rollup_date"
# The first attempted day must survive a failure before any day completed.
# Otherwise a moving retention floor can skip that day after a restart.
ROLLUP_START_SETTING = "rollup_start_date"

_UP_STATUSES = (STATUS_OK, STATUS_IN_CALL, STATUS_WARN)


def _next_day(date_str):
    return (datetime.strptime(date_str, "%Y-%m-%d")
            + timedelta(days=1)).strftime("%Y-%m-%d")


class RollupJob:
    def __init__(self, db, config):
        self.db = db
        self.config = config

    def catch_up(self, through_date):
        """Roll up every day not yet done through `through_date` inclusive.
        The first run walks back to the oldest poll within retention, then
        persists that starting point. Return the date covered only after
        every required day completes; a failed day is retried in full."""
        last = self.db.get_setting(LAST_ROLLUP_SETTING)
        if last:
            date = _next_day(last)
        else:
            date = self.db.get_setting(ROLLUP_START_SETTING)
            if date is None:
                earliest = self.db.fleet.earliest_poll_date()
                if earliest is None:
                    return through_date
                # Anchored to through_date, not the wall clock. The first
                # attempt fixes this floor even if it fails before a row.
                floor = (datetime.strptime(_next_day(through_date), "%Y-%m-%d")
                         - timedelta(days=POLL_HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%d")
                date = max(earliest, floor)
                self.db.set_setting(ROLLUP_START_SETTING, date)

        while date <= through_date:
            self.run_for_date(date)
            self.db.set_setting(LAST_ROLLUP_SETTING, date)
            date = _next_day(date)
        return through_date

    def run_for_date(self, date_str):
        """Compute and upsert daily_room_stats for every known device for
        one calendar date. Idempotent: re-running a date overwrites it."""
        schools = {d.name: d.school for d in self.config.devices}
        for device_name in self.db.fleet.device_names_with_history():
            self._rollup_device_day(device_name, date_str,
                                    schools.get(device_name))

    def _rollup_device_day(self, device_name, date_str, school):
        day_start = f"{date_str}T00:00:00"
        day_end = f"{_next_day(date_str)}T00:00:00"

        polls = self.db.fleet.polls_in_range(device_name, day_start, day_end)
        if not polls:
            # No polls this day: no row, rather than a fake full outage.
            return

        hours_start, hours_end = self.config.school_hours_range()

        total = len(polls)
        up = 0
        hours_total = 0
        hours_up = 0
        outages = 0
        longest_outage = 0.0
        in_down_run = False
        run_start = run_last = None

        for ts, status in polls:
            when = datetime.fromisoformat(ts)
            is_up = status in _UP_STATUSES
            if is_up:
                up += 1
            if hours_start <= when.time() <= hours_end:
                hours_total += 1
                if is_up:
                    hours_up += 1

            if status == STATUS_DOWN:
                if not in_down_run:
                    in_down_run = True
                    outages += 1
                    run_start = when
                run_last = when
            elif in_down_run:
                longest_outage = max(longest_outage,
                                     (run_last - run_start).total_seconds())
                in_down_run = False
        if in_down_run:
            longest_outage = max(longest_outage,
                                 (run_last - run_start).total_seconds())

        transitions = len(self.db.fleet.events_in_range(
            device_name, day_start, day_end, kind="transition"))
        unregistered = self._count_unregistered(
            device_name, day_start, day_end, [ts for ts, _ in polls])
        in_call_minutes = self._in_call_minutes(device_name, day_start, day_end)

        self.db.fleet.upsert_daily_room_stats(
            date_str, device_name, school, total, up, hours_total, hours_up,
            in_call_minutes, outages, int(longest_outage), transitions,
            unregistered)

    def _count_unregistered(self, device_name, day_start, day_end,
                            poll_timestamps):
        """How many of this day's polls landed while the device's last known
        transition said it was unregistered (replays transition events, since
        polls hold only the status enum)."""
        events = self.db.fleet.events_in_range(device_name, day_start, day_end,
                                               kind="transition")
        prior = self.db.fleet.last_transition_before(device_name, day_start)
        status = prior[2] if prior else None
        detail = prior[3] if prior else None
        idx = 0
        count = 0
        for ts in poll_timestamps:
            while idx < len(events) and events[idx][0] <= ts:
                status = events[idx][3]
                detail = events[idx][4]
                idx += 1
            if status == STATUS_WARN and detail == "unregistered":
                count += 1
        return count

    def _in_call_minutes(self, device_name, day_start, day_end):
        """Poller-observed in-call minutes from call_start/call_end pairs,
        clipped to the day; includes calls the call log never sees."""
        events = self.db.fleet.events_in_range(device_name, day_start, day_end)
        call_events = [(ts, kind) for ts, kind, *_ in events
                       if kind in ("call_start", "call_end")]
        prior = self.db.fleet.last_call_event_before(device_name, day_start)
        in_call = bool(prior and prior[1] == "call_start")

        cursor = datetime.fromisoformat(day_start)
        day_end_dt = datetime.fromisoformat(day_end)
        seconds = 0.0
        for ts, kind in call_events:
            when = datetime.fromisoformat(ts)
            if in_call:
                seconds += (when - cursor).total_seconds()
            cursor = when
            in_call = (kind == "call_start")
        if in_call:
            seconds += (day_end_dt - cursor).total_seconds()
        return round(seconds / 60.0, 1)
