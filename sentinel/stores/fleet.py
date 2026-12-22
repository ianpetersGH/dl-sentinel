"""Fleet history: polls, transitions and call events, last-seen, dial-out
probes, and the daily room rollup the reports read."""

from datetime import datetime, timedelta

from ..constants import (
    FLAP_REASON,
    POLL_HISTORY_RETENTION_DAYS,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_PAUSED,
    STATUS_WARN,
    UP_STATUSES,
)
from . import Store, next_day_str

FLAP_BOOT_RECOVERY_MIN = 10       # a recovery after a DOWN this long is a reboot, not a flap
FLAP_LOOKBACK_ROWS = 100


def _minutes_between(start_ts, end_ts):
    """Minutes between two ISO timestamps, or None if either will not parse
    (callers read None as a sustained outage, the conservative direction)."""
    try:
        start = datetime.fromisoformat(start_ts)
        end = datetime.fromisoformat(end_ts)
    except (TypeError, ValueError):
        return None
    return (end - start).total_seconds() / 60.0


class FleetStore(Store):
    """`polls`, `events`, `devices_seen`, `dialout_probes` and
    `daily_room_stats`."""

    def record_poll(self, device_name, ts, status, latency_ms):
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO polls (device_name, ts, status, latency_ms) VALUES (?, ?, ?, ?)",
                (device_name, ts, status, latency_ms),
            )
            self.db.commit()

    def record_event(self, device_name, ts, kind, from_status=None, to_status=None, detail=None):
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO events (device_name, ts, kind, from_status, to_status, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (device_name, ts, kind, from_status, to_status, detail),
            )
            self.db.commit()

    def record_dialout_probe(self, device_name, ts, outcome,
                             participant_id=None, destination=None, detail=None):
        """Record what happened when Pexip was asked to dial a room."""
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO dialout_probes "
                "(device_name, ts, outcome, participant_id, destination, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (device_name, ts, outcome, participant_id, destination, detail),
            )
            self.db.commit()

    def latest_dialout_probes(self):
        """Newest probe per room, as {device_name: row dict}; rooms never
        probed are absent."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT device_name, ts, outcome, participant_id, destination, detail "
                "FROM dialout_probes WHERE id IN "
                "(SELECT MAX(id) FROM dialout_probes GROUP BY device_name)"
            )
            cols = [c[0] for c in cur.description]
            return {r[0]: dict(zip(cols, r, strict=True))
                    for r in cur.fetchall()}

    def upsert_seen(self, device_name, ts, status):
        """Record that we polled `device_name` at `ts` and found `status`.
        Only an up status advances last_seen; last_polled always does."""
        seen = ts if status in UP_STATUSES else None
        with self.db.locked():
            # An existence check only.
            cur = self.conn.execute(
                "SELECT 1 FROM devices_seen WHERE device_name = ?", (device_name,)
            )
            row = cur.fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO devices_seen (device_name, first_seen, "
                    "last_seen, last_polled) VALUES (?, ?, ?, ?)",
                    (device_name, ts, seen, ts),
                )
            else:
                # COALESCE: a down poll keeps the last time it was up.
                self.conn.execute(
                    "UPDATE devices_seen SET last_seen = COALESCE(?, last_seen), "
                    "last_polled = ? WHERE device_name = ?",
                    (seen, ts, device_name),
                )
            self.db.commit()

    def prune_old_polls(self, retention_days=POLL_HISTORY_RETENTION_DAYS):
        """Drop poll rows past the retention window. Returns the row count."""
        with self.db.locked():
            cutoff = (datetime.now() - timedelta(days=retention_days)).isoformat()
            cur = self.conn.execute("DELETE FROM polls WHERE ts < ?", (cutoff,))
            self.db.commit()
            return cur.rowcount

    def prune_old_events(self, retention_days):
        """Drop event rows past the retention window. Run only after the
        daily rollup has counted the days being dropped. Returns the row
        count."""
        with self.db.locked():
            cutoff = (datetime.now() - timedelta(days=retention_days)).isoformat()
            cur = self.conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self.db.commit()
            return cur.rowcount

    # -- rollup support ----------------------------------------------------

    def device_names_with_history(self):
        """Every device name that has ever polled or called, including ones
        since removed from config."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT DISTINCT device_name FROM polls "
                "UNION SELECT DISTINCT device_name FROM devices_seen")
            return sorted(r[0] for r in cur.fetchall())

    def earliest_poll_date(self):
        """The calendar date of the oldest poll on record, or None."""
        with self.db.locked():
            cur = self.conn.execute("SELECT MIN(ts) FROM polls")
            row = cur.fetchone()
            if not row or not row[0]:
                return None
            return row[0][:10]

    def polls_in_range(self, device_name, start_ts, end_ts):
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT ts, status FROM polls WHERE device_name = ? "
                "AND ts >= ? AND ts < ? ORDER BY ts ASC",
                (device_name, start_ts, end_ts),
            )
            return cur.fetchall()

    def events_in_range(self, device_name, start_ts, end_ts, kind=None):
        with self.db.locked():
            if kind:
                cur = self.conn.execute(
                    "SELECT ts, kind, from_status, to_status, detail FROM events "
                    "WHERE device_name = ? AND kind = ? AND ts >= ? AND ts < ? "
                    "ORDER BY ts ASC",
                    (device_name, kind, start_ts, end_ts),
                )
            else:
                cur = self.conn.execute(
                    "SELECT ts, kind, from_status, to_status, detail FROM events "
                    "WHERE device_name = ? AND ts >= ? AND ts < ? ORDER BY ts ASC",
                    (device_name, start_ts, end_ts),
                )
            return cur.fetchall()

    def last_transition_before(self, device_name, ts):
        """The most recent transition event strictly before `ts`: the state a
        device was in when its day started."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT ts, from_status, to_status, detail FROM events "
                "WHERE device_name = ? AND kind = 'transition' AND ts < ? "
                "ORDER BY ts DESC LIMIT 1",
                (device_name, ts),
            )
            return cur.fetchone()

    def last_call_event_before(self, device_name, ts):
        """The most recent call_start/call_end before `ts`."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT ts, kind FROM events WHERE device_name = ? "
                "AND kind IN ('call_start', 'call_end') AND ts < ? "
                "ORDER BY ts DESC LIMIT 1",
                (device_name, ts),
            )
            return cur.fetchone()

    def upsert_daily_room_stats(self, date_str, device_name, school, polls,
                                up_polls, hours_polls, hours_up_polls,
                                in_call_minutes, outages, longest_outage_sec,
                                transitions, unregistered_polls):
        """Idempotent per (date, device): a re-run overwrites the day."""
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO daily_room_stats (date, device_name, school, "
                "polls, up_polls, hours_polls, hours_up_polls, "
                "in_call_minutes, outages, longest_outage_sec, transitions, "
                "unregistered_polls) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date, device_name) DO UPDATE SET "
                "school = excluded.school, polls = excluded.polls, "
                "up_polls = excluded.up_polls, hours_polls = excluded.hours_polls, "
                "hours_up_polls = excluded.hours_up_polls, "
                "in_call_minutes = excluded.in_call_minutes, "
                "outages = excluded.outages, "
                "longest_outage_sec = excluded.longest_outage_sec, "
                "transitions = excluded.transitions, "
                "unregistered_polls = excluded.unregistered_polls",
                (date_str, device_name, school, polls, up_polls, hours_polls,
                 hours_up_polls, in_call_minutes, outages, longest_outage_sec,
                 transitions, unregistered_polls),
            )
            self.db.commit()

    def daily_room_stats_range(self, from_date, to_date, device_name=None):
        with self.db.locked():
            cur = self._dict_cursor()
            if device_name:
                cur.execute(
                    "SELECT * FROM daily_room_stats WHERE date >= ? AND "
                    "date <= ? AND device_name = ? ORDER BY date",
                    (from_date, to_date, device_name),
                )
            else:
                cur.execute(
                    "SELECT * FROM daily_room_stats WHERE date >= ? AND "
                    "date <= ? ORDER BY device_name, date",
                    (from_date, to_date),
                )
            return [dict(r) for r in cur.fetchall()]

    def flap_transitions(self, device_name, since_minutes,
                         include_recoveries=False):
        """Timestamps of the transitions in the trailing `since_minutes` that
        count as flap evidence, oldest first.

        Discounted: flap detection's own WARN transitions, anything involving
        PAUSED, OK<->IN_CALL (IN_CALL folds into OK), and recovery from a DOWN
        of at least FLAP_BOOT_RECOVERY_MIN (a reboot). `include_recoveries`
        keeps that last kind, for the hysteresis check that asks whether a
        device is quiet. Reads back past the window to recognise a
        flap-imposed WARN whose opening transition has aged out.
        """
        cutoff = (datetime.now() - timedelta(minutes=since_minutes)).isoformat()
        with self.db.locked():
            rows = self.conn.execute(
                "SELECT ts, from_status, to_status, detail FROM events "
                "WHERE device_name = ? AND kind = 'transition' "
                "ORDER BY ts DESC LIMIT ?",
                (device_name, FLAP_LOOKBACK_ROWS),
            ).fetchall()

        times = []
        flap_warn_open = False
        down_since = None
        for ts, from_status, to_status, detail in reversed(rows):
            # Bookkeeping first, so it sees every row. Capture `sustained`
            # before down_since is cleared.
            recovery = (from_status == STATUS_DOWN
                        and to_status in (STATUS_OK, STATUS_IN_CALL))
            down_for = (_minutes_between(down_since, ts)
                        if recovery and down_since is not None else None)
            sustained = recovery and (down_for is None
                                      or down_for >= FLAP_BOOT_RECOVERY_MIN)
            if to_status == STATUS_DOWN:
                down_since = ts
            elif recovery:
                down_since = None
            if detail == FLAP_REASON:
                flap_warn_open = True
                continue
            if flap_warn_open and from_status == STATUS_WARN:
                # Leaving the WARN flap detection imposed. Recovering is not
                # evidence; dying is, so only the recovery is discounted.
                flap_warn_open = False
                if to_status in (STATUS_OK, STATUS_IN_CALL):
                    continue
            if STATUS_PAUSED in (from_status, to_status):
                continue
            if recovery and sustained and not include_recoveries:
                continue
            a = STATUS_OK if from_status == STATUS_IN_CALL else from_status
            b = STATUS_OK if to_status == STATUS_IN_CALL else to_status
            if a == b:
                continue
            if ts >= cutoff:
                times.append(ts)
        return times

    def uptime_pct(self, device_name, hours):
        with self.db.locked():
            cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
            cur = self.conn.execute(
                "SELECT status FROM polls WHERE device_name = ? AND ts >= ?",
                (device_name, cutoff),
            )
            rows = [r[0] for r in cur.fetchall()]
        if not rows:
            return None
        up = sum(1 for s in rows if s in UP_STATUSES)
        return round(100.0 * up / len(rows), 1)

    def sparkline_24h(self, device_name, buckets=24):
        """Block-character sparkline over the trailing 24h."""
        blocks = " ▁▂▃▄▅▆▇█"
        now = datetime.now()
        start = now - timedelta(hours=buckets)
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT ts, status FROM polls WHERE device_name = ? AND ts >= ? ORDER BY ts ASC",
                (device_name, start.isoformat()),
            )
            rows = cur.fetchall()
        if not rows:
            return blocks[0] * buckets
        bucket_vals = []
        for i in range(buckets):
            b_start = start + timedelta(hours=i)
            b_end = b_start + timedelta(hours=1)
            in_bucket = [s for ts, s in rows if b_start.isoformat() <= ts < b_end.isoformat()]
            if not in_bucket:
                bucket_vals.append(None)
                continue
            up = sum(1 for s in in_bucket if s in UP_STATUSES)
            bucket_vals.append(up / len(in_bucket))
        out = []
        for v in bucket_vals:
            if v is None:
                out.append(blocks[0])
            else:
                idx = min(len(blocks) - 1, int(v * (len(blocks) - 1)) + (1 if v > 0 else 0))
                idx = max(1 if v > 0 else 0, min(idx, len(blocks) - 1))
                out.append(blocks[idx])
        return "".join(out)

    def device_events(self, device_name, limit=25):
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT ts, kind, from_status, to_status, detail FROM events "
                "WHERE device_name = ? ORDER BY ts DESC LIMIT ?",
                (device_name, limit),
            )
            return cur.fetchall()

    def last_seen(self, device_name):
        """When this device last answered, or None if never within the poll
        history. last_polled is the last attempt."""
        return self._seen_column(device_name, "last_seen")

    def last_polled(self, device_name):
        """When this device was last contacted, up or down."""
        return self._seen_column(device_name, "last_polled")

    def _seen_column(self, device_name, column):
        with self.db.locked():
            cur = self.conn.execute(
                f"SELECT {column} FROM devices_seen WHERE device_name = ?",
                (device_name,))
            row = cur.fetchone()
            return row[0] if row else None

    def event_counts_by_kind(self, from_date, to_date, kinds):
        """{kind: count} over [from_date, to_date] for the given event kinds."""
        with self.db.locked():
            placeholders = ", ".join("?" for _ in kinds)
            cur = self.conn.execute(
                f"SELECT kind, COUNT(*) FROM events WHERE kind IN "
                f"({placeholders}) AND ts >= ? AND ts < ? GROUP BY kind",
                (*kinds, f"{from_date}T00:00:00", f"{next_day_str(to_date)}T00:00:00"),
            )
            counts = {k: 0 for k in kinds}
            counts.update({row[0]: row[1] for row in cur.fetchall()})
            return counts
