"""The in-app alerts table: what the dashboard's alert panel shows."""

from datetime import datetime, timedelta

from ..constants import ALERT_RETENTION_DAYS, SEV_CRITICAL, SEV_INFO, SEV_WARNING
from . import Store


class AlertStore(Store):
    """`alerts`; "active" is resolved_at IS NULL."""

    def insert_alert(self, ts, severity, title, message,
                     device_name=None, occurrence_id=None):
        with self.db.locked():
            cur = self.conn.execute(
                "INSERT INTO alerts (ts, severity, title, message, "
                "device_name, occurrence_id) VALUES (?, ?, ?, ?, ?, ?)",
                (ts, severity, title, message, device_name, occurrence_id),
            )
            self.db.commit()
            return cur.lastrowid

    def active_alerts(self, limit=200):
        """Open alerts, newest first."""
        with self.db.locked():
            cur = self._dict_cursor()
            rows = cur.execute(
                "SELECT * FROM alerts WHERE resolved_at IS NULL "
                "ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def active_alert_counts(self):
        """Open alert counts by severity, all three keys always present."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT severity, COUNT(*) FROM alerts "
                "WHERE resolved_at IS NULL GROUP BY severity")
            counts = {SEV_CRITICAL: 0, SEV_WARNING: 0, SEV_INFO: 0}
            for severity, n in cur.fetchall():
                if severity in counts:
                    counts[severity] = n
            return counts

    def recent_resolved_alerts(self, hours=24, limit=100):
        """Alerts resolved in the last `hours`."""
        with self.db.locked():
            cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
            cur = self._dict_cursor()
            rows = cur.execute(
                "SELECT * FROM alerts WHERE resolved_at IS NOT NULL "
                "AND resolved_at >= ? ORDER BY resolved_at DESC, id DESC "
                "LIMIT ?", (cutoff, limit)).fetchall()
            return [dict(r) for r in rows]

    def resolve_alerts(self, ids, how="ack", ts=None):
        """Resolve the given alerts; already-resolved and unknown ids are
        ignored. Returns how many rows changed."""
        if not ids:
            return 0
        with self.db.locked():
            ts = ts or datetime.now().isoformat()
            marks = ",".join("?" for _ in ids)
            cur = self.conn.execute(
                f"UPDATE alerts SET resolved_at = ?, resolved_how = ? "
                f"WHERE id IN ({marks}) AND resolved_at IS NULL",
                (ts, how, *ids))
            self.db.commit()
            return cur.rowcount

    def resolve_device_alerts(self, device_name, how="recovered", ts=None):
        """Auto-resolve every open alert for one device; returns how many."""
        with self.db.locked():
            ts = ts or datetime.now().isoformat()
            cur = self.conn.execute(
                "UPDATE alerts SET resolved_at = ?, resolved_how = ? "
                "WHERE device_name = ? AND resolved_at IS NULL",
                (ts, how, device_name))
            self.db.commit()
            return cur.rowcount

    def active_alerts_for_device(self, device_name):
        """Open alerts for one device, newest first."""
        with self.db.locked():
            cur = self._dict_cursor()
            rows = cur.execute(
                "SELECT * FROM alerts WHERE device_name = ? "
                "AND resolved_at IS NULL "
                "ORDER BY ts DESC, id DESC", (device_name,)).fetchall()
            return [dict(r) for r in rows]

    def active_service_alerts(self, title):
        """Open alerts for one exact service title, excluding room/classes."""
        with self.db.locked():
            cur = self._dict_cursor()
            rows = cur.execute(
                "SELECT * FROM alerts WHERE title = ? AND device_name IS NULL "
                "AND occurrence_id IS NULL AND resolved_at IS NULL "
                "ORDER BY ts DESC, id DESC", (title,)).fetchall()
            return [dict(r) for r in rows]

    def last_alert_for_device(self, device_name):
        """Newest alert row for one device, open or resolved, or None."""
        with self.db.locked():
            cur = self._dict_cursor()
            row = cur.execute(
                "SELECT * FROM alerts WHERE device_name = ? "
                "ORDER BY ts DESC, id DESC LIMIT 1", (device_name,)).fetchone()
            return dict(row) if row else None

    def prune_old_alerts(self, retention_days=ALERT_RETENTION_DAYS):
        """Drop alert rows past the retention window, open or not. Returns
        the row count."""
        with self.db.locked():
            cutoff = (datetime.now() - timedelta(days=retention_days)).isoformat()
            cur = self.conn.execute("DELETE FROM alerts WHERE ts < ?", (cutoff,))
            self.db.commit()
            return cur.rowcount
