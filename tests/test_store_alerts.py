"""stores.alerts against an in-memory SQLite."""

import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

from sentinel.db import DB


class AlertStoreTests(unittest.TestCase):
    """The durable alert store behind the dashboard panel (in-app
    alerting spec §3)."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def _insert(self, **overrides):
        args = {"ts": datetime.now().isoformat(), "severity": "warning",
                "title": "Test Alert", "message": "something happened"}
        args.update(overrides)
        return self.db.alerts.insert_alert(**args)

    def test_insert_and_active(self):
        alert_id = self._insert(severity="critical", device_name="Highview DL",
                                occurrence_id=7)
        rows = self.db.alerts.active_alerts()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], alert_id)
        self.assertEqual(row["severity"], "critical")
        self.assertEqual(row["device_name"], "Highview DL")
        self.assertEqual(row["occurrence_id"], 7)
        self.assertIsNone(row["resolved_at"])

    def test_active_is_newest_first(self):
        now = datetime.now()
        self._insert(ts=(now - timedelta(minutes=5)).isoformat(), title="older")
        self._insert(ts=now.isoformat(), title="newer")
        self.assertEqual([r["title"] for r in self.db.alerts.active_alerts()],
                         ["newer", "older"])

    def test_ack_resolves_and_is_idempotent(self):
        alert_id = self._insert()
        self.assertEqual(self.db.alerts.resolve_alerts([alert_id]), 1)
        # Second ack, unknown id, empty list: all quiet no-ops.
        self.assertEqual(self.db.alerts.resolve_alerts([alert_id]), 0)
        self.assertEqual(self.db.alerts.resolve_alerts([9999]), 0)
        self.assertEqual(self.db.alerts.resolve_alerts([]), 0)
        self.assertEqual(self.db.alerts.active_alerts(), [])
        resolved = self.db.alerts.recent_resolved_alerts()
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["resolved_how"], "ack")

    def test_resolve_device_alerts_closes_only_that_device(self):
        self._insert(device_name="Highview DL", title="Device DOWN")
        self._insert(device_name="Highview DL", title="Unregistered")
        self._insert(device_name="Brookside DL", title="Device DOWN")
        self._insert(title="Database Backup Failed")   # unscoped
        self.assertEqual(self.db.alerts.resolve_device_alerts("Highview DL"), 2)
        remaining = {r["title"]: r["device_name"] for r in self.db.alerts.active_alerts()}
        self.assertEqual(remaining, {"Device DOWN": "Brookside DL",
                                     "Database Backup Failed": None})
        for row in self.db.alerts.recent_resolved_alerts():
            self.assertEqual(row["resolved_how"], "recovered")

    def test_recent_resolved_window(self):
        alert_id = self._insert()
        stale = (datetime.now() - timedelta(hours=48)).isoformat()
        self.db.alerts.resolve_alerts([alert_id], ts=stale)
        self.assertEqual(self.db.alerts.recent_resolved_alerts(hours=24), [])
        self.assertEqual(len(self.db.alerts.recent_resolved_alerts(hours=72)), 1)

    def test_prune_drops_old_rows_open_or_not(self):
        old_ts = (datetime.now() - timedelta(days=40)).isoformat()
        self._insert(ts=old_ts, title="stale open")
        kept = self._insert(title="fresh")
        self.assertEqual(self.db.alerts.prune_old_alerts(retention_days=30), 1)
        rows = self.db.alerts.active_alerts()
        self.assertEqual([r["id"] for r in rows], [kept])


if __name__ == "__main__":
    unittest.main()
