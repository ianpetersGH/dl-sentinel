"""stores.fleet against an in-memory SQLite: polls, last seen, flap
evidence, events and the sparkline."""

import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

from sentinel.db import DB


class FleetStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_uptime_pct(self):
        now = datetime.now()
        for i, status in enumerate(["OK", "OK", "DOWN", "IN_CALL"]):
            self.db.fleet.record_poll("dev", (now - timedelta(minutes=i)).isoformat(), status, 50)
        # OK/IN_CALL/WARN count as up: 3 of 4
        self.assertEqual(self.db.fleet.uptime_pct("dev", 24), 75.0)

    def test_uptime_pct_no_data_is_none(self):
        self.assertIsNone(self.db.fleet.uptime_pct("ghost", 24))

    def test_upsert_seen_insert_then_update(self):
        self.db.fleet.upsert_seen("dev", "2026-01-01T08:00:00", "OK")
        self.db.fleet.upsert_seen("dev", "2026-01-02T08:00:00", "OK")
        self.assertEqual(self.db.fleet.last_seen("dev"), "2026-01-02T08:00:00")
        self.assertEqual(self.db.fleet.last_polled("dev"), "2026-01-02T08:00:00")

    def test_a_down_poll_does_not_count_as_being_seen(self):
        """#212: last_seen used to advance on every poll whatever the
        outcome, so a room dead for a week reported being seen a minute
        ago — in the Morning Sweep text that gets pasted into a ticket."""
        self.db.fleet.upsert_seen("dev", "2026-01-01T08:00:00", "OK")
        self.db.fleet.upsert_seen("dev", "2026-01-08T08:00:00", "DOWN")
        self.assertEqual(self.db.fleet.last_seen("dev"), "2026-01-01T08:00:00")
        self.assertEqual(self.db.fleet.last_polled("dev"), "2026-01-08T08:00:00")

    def test_a_device_that_has_never_answered_has_no_last_seen(self):
        self.db.fleet.upsert_seen("dev", "2026-01-01T08:00:00", "DOWN")
        self.assertIsNone(self.db.fleet.last_seen("dev"))
        self.assertEqual(self.db.fleet.last_polled("dev"), "2026-01-01T08:00:00")

    def test_warn_counts_as_seen(self):
        """A codec that is unregistered or slow still answered — and most
        of this fleet runs unregistered as a matter of course."""
        self.db.fleet.upsert_seen("dev", "2026-01-01T08:00:00", "WARN")
        self.assertEqual(self.db.fleet.last_seen("dev"), "2026-01-01T08:00:00")

    def test_paused_is_not_seen_but_is_polled(self):
        """A paused device is never actually contacted (poller.poll_one
        returns early), so it cannot have been seen."""
        self.db.fleet.upsert_seen("dev", "2026-01-01T08:00:00", "PAUSED")
        self.assertIsNone(self.db.fleet.last_seen("dev"))
        self.assertEqual(self.db.fleet.last_polled("dev"), "2026-01-01T08:00:00")

    def test_recovery_advances_last_seen_again(self):
        for ts, status in [("2026-01-01T08:00:00", "OK"),
                           ("2026-01-02T08:00:00", "DOWN"),
                           ("2026-01-03T08:00:00", "IN_CALL")]:
            self.db.fleet.upsert_seen("dev", ts, status)
        self.assertEqual(self.db.fleet.last_seen("dev"), "2026-01-03T08:00:00")

    def test_unknown_device_reads_as_never(self):
        self.assertIsNone(self.db.fleet.last_seen("ghost"))
        self.assertIsNone(self.db.fleet.last_polled("ghost"))

    def test_prune_old_polls(self):
        old = (datetime.now() - timedelta(days=120)).isoformat()
        self.db.fleet.record_poll("dev", old, "OK", 50)
        self.db.fleet.record_poll("dev", datetime.now().isoformat(), "OK", 50)
        self.db.fleet.prune_old_polls(retention_days=90)
        with self.db.locked():
            kept = self.db.conn.execute(
                "SELECT ts FROM polls WHERE device_name = 'dev'").fetchall()
        self.assertEqual(len(kept), 1)

    def test_flap_transitions_filters_kind_and_window(self):
        now = datetime.now()
        self.db.fleet.record_event("dev", now.isoformat(), "transition", "OK", "DOWN")
        self.db.fleet.record_event("dev", now.isoformat(), "call_start", None, None, "x")
        old = (now - timedelta(minutes=120)).isoformat()
        self.db.fleet.record_event("dev", old, "transition", "DOWN", "OK")
        self.assertEqual(len(self.db.fleet.flap_transitions("dev", 60)), 1)

    def _tr(self, minutes_ago, from_status, to_status, detail=None):
        ts = (datetime.now() - timedelta(minutes=minutes_ago)).isoformat()
        self.db.fleet.record_event("dev", ts, "transition",
                             from_status, to_status, detail)

    def test_flap_transitions_discounts_recovery_from_a_sustained_down(self):
        # #278: a DOWN that lasted 20 minutes is an outage or a reboot, and
        # the recovery ending it is not evidence of instability. The death
        # that opened it still counts.
        self._tr(40, "OK", "DOWN")
        self._tr(20, "DOWN", "OK")
        self.assertEqual(len(self.db.fleet.flap_transitions("dev", 60)), 1)

    def test_flap_transitions_counts_recovery_from_a_brief_down(self):
        # The other side of the discriminator: a room that drops for a
        # minute and comes back is flapping, and both edges are evidence.
        self._tr(5, "OK", "DOWN")
        self._tr(4, "DOWN", "OK")
        self.assertEqual(len(self.db.fleet.flap_transitions("dev", 60)), 2)

    def test_flap_transitions_treats_an_unseen_down_as_sustained(self):
        # A codec that was already DOWN before the lookback has no entry
        # transition to measure. Unknown reads as sustained, which is the
        # conservative direction — a room had been down for seven days
        # when it came back.
        self._tr(5, "DOWN", "OK")
        self.assertEqual(self.db.fleet.flap_transitions("dev", 60), [])

    def test_flap_transitions_include_recoveries_restores_them(self):
        # The hysteresis caller asks whether the device has been quiet, and
        # a room that just came back is still moving.
        self._tr(40, "OK", "DOWN")
        self._tr(20, "DOWN", "OK")
        self.assertEqual(
            len(self.db.fleet.flap_transitions("dev", 60, include_recoveries=True)), 2)

    def test_device_events_ordering_and_limit(self):
        now = datetime.now()
        for i in range(30):
            self.db.fleet.record_event("dev", (now + timedelta(seconds=i)).isoformat(),
                                 "transition", "OK", "DOWN")
        events = self.db.fleet.device_events("dev", limit=25)
        self.assertEqual(len(events), 25)
        # Newest first
        self.assertGreater(events[0][0], events[-1][0])

    def test_sparkline_empty_and_nonempty(self):
        self.assertEqual(self.db.fleet.sparkline_24h("ghost"), " " * 24)
        # Keep the sample inside the final bucket even on Windows, where two
        # datetime.now() calls can return the same coarse clock tick and the
        # bucket's exclusive upper bound would otherwise equal this sample.
        sample_time = datetime.now() - timedelta(minutes=1)
        self.db.fleet.record_poll("dev", sample_time.isoformat(), "OK", 50)
        spark = self.db.fleet.sparkline_24h("dev")
        self.assertEqual(len(spark), 24)
        self.assertNotEqual(spark, " " * 24)


if __name__ == "__main__":
    unittest.main()
