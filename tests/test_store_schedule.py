"""stores.schedule against SQLite: VMRs, the bridged-alias claim,
occurrence claims, pausing, source keys, cancellations and external
destinations."""

import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from sentinel.db import DB
from sentinel.destinations import DestinationError


class VmrTableTests(unittest.TestCase):
    """The `vmr` table from platform spec §2, finally built (#34)."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_a_new_vmr_starts_pending_and_managed(self):
        vid = self.db.schedule.insert_vmr("Spanish II", "60001")
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["provision_state"], "pending")
        self.assertNotIn("lifecycle", row)
        self.assertEqual(row["managed_by_sentinel"], 1)
        self.assertEqual(row["active"], 1)
        self.assertTrue(row["created_at"])

    def test_upgrade_removes_lifecycle_without_changing_vmr_records(self):
        """The old column can be dropped without losing ids or provisioning (#480)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "upgrade.db"
            old = DB(path)
            try:
                managed = old.schedule.insert_vmr(
                    "Spanish Room", "60001", pin="4821",
                    host_view="one_main_zero", guest_view="four_mains_zero")
                old.schedule.set_vmr_provision_state(
                    managed, "created", conference_id=42)
                retired = old.schedule.insert_vmr(
                    "Retired Room", "60002", managed_by_sentinel=False)
                old.schedule.set_vmr_provision_state(retired, "error", "offline")
                old.schedule.retire_vmr(retired)
                expected = old.schedule.list_vmrs(include_retired=True)
                old.conn.execute("ALTER TABLE vmrs ADD COLUMN lifecycle "
                                 "TEXT NOT NULL DEFAULT 'always_on'")
                old.conn.commit()
            finally:
                old.close()

            for _ in range(2):
                upgraded = DB(path)
                try:
                    self.assertEqual(
                        upgraded.schedule.list_vmrs(include_retired=True), expected)
                finally:
                    upgraded.close()
            upgraded = DB(path)
            try:
                self.assertGreater(
                    upgraded.schedule.insert_vmr("New Room", "60003"), retired)
            finally:
                upgraded.close()

    def test_alias_is_unique(self):
        self.db.schedule.insert_vmr("Spanish II", "60001")
        with self.assertRaises(Exception):  # noqa: B017 -- any refusal passes
            self.db.schedule.insert_vmr("Something Else", "60001")

    def test_get_by_alias_sees_retired_rows(self):
        # The alias is UNIQUE, so "is this free" has to count retired rows.
        vid = self.db.schedule.insert_vmr("Spanish II", "60001")
        self.db.schedule.retire_vmr(vid)
        self.assertEqual(self.db.schedule.list_vmrs(), [])
        self.assertEqual(self.db.schedule.get_vmr_by_alias("60001")["id"], vid)
        self.assertEqual(len(self.db.schedule.list_vmrs(include_retired=True)), 1)

    def test_update_leaves_unmentioned_fields_alone(self):
        vid = self.db.schedule.insert_vmr("Spanish II", "60001", pin="4821",
                                 host_view="nine_mains_zero_pips")
        self.db.schedule.update_vmr(vid, "Spanish III")
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["name"], "Spanish III")
        self.assertEqual(row["pin"], "4821")
        self.assertEqual(row["host_view"], "nine_mains_zero_pips")

    def test_update_can_clear_a_pin(self):
        vid = self.db.schedule.insert_vmr("Spanish II", "60001", pin="4821")
        self.db.schedule.update_vmr(vid, "Spanish II", pin=None)
        self.assertIsNone(self.db.schedule.get_vmr(vid)["pin"])

    def test_provision_state_records_the_error_and_conference_id(self):
        vid = self.db.schedule.insert_vmr("Spanish II", "60001")
        self.db.schedule.set_vmr_provision_state(vid, "error", error="409 in use")
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["provision_state"], "error")
        self.assertEqual(row["provision_error"], "409 in use")
        self.assertIsNone(row["pexip_conference_id"])

        self.db.schedule.set_vmr_provision_state(vid, "created", conference_id=7)
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["provision_state"], "created")
        self.assertEqual(row["pexip_conference_id"], "7")
        self.assertIsNone(row["provision_error"])

    def test_series_using_alias_ignores_retired_classes(self):
        self.db.schedule.insert_series("Algebra", "60001", "09:00", "10:00", "0",
                              "2026-01-01", "2026-06-01", '["Room A"]')
        self.assertEqual(len(self.db.schedule.series_using_alias("60001")), 1)
        self.db.schedule.deactivate_series(1, today="2026-01-01")
        self.assertEqual(self.db.schedule.series_using_alias("60001"), [])
        self.assertEqual(
            len(self.db.schedule.series_using_alias("60001", include_inactive=True)), 1)


class BridgedAliasClaimTests(unittest.TestCase):
    """The allocate-and-claim every bridged class goes through (#291).

    One place, because the series endpoint and the CSV importer both create
    bridged classes and a second copy of this rule would drift into two
    courses sharing a conference.
    """

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def test_taken_counts_declared_vmrs_and_series_alike(self):
        self.db.schedule.insert_vmr("Panel room", "60001")
        self.db.schedule.insert_series("Algebra", "60002", "09:00", "10:00", "0",
                              "2026-01-01", "2026-06-01", '["Room A"]')
        self.assertEqual(self.db.schedule.taken_vmr_aliases(), {"60001", "60002"})
        self.assertEqual(self.db.schedule.next_free_vmr_alias(), "60000")
        self.db.schedule.insert_vmr("Another", "60000")
        self.assertEqual(self.db.schedule.next_free_vmr_alias(), "60003")

    def test_claiming_declares_the_conference(self):
        vid = self.db.schedule.claim_bridged_alias("HCC Sociology 101", "60001")
        row = self.db.schedule.get_vmr(vid)
        self.assertEqual(row["name"], "HCC Sociology 101")
        self.assertEqual(row["alias"], "60001")
        self.assertEqual(row["provision_state"], "pending")

    def test_a_claimed_alias_is_never_handed_out_again(self):
        # Even once the class that claimed it is gone: the conference is
        # still standing on Pexip, so the number stays spent.
        self.db.schedule.claim_bridged_alias("HCC Sociology 101", "60000")
        self.db.schedule.retire_vmr(self.db.schedule.get_vmr_by_alias("60000")["id"])
        self.assertEqual(self.db.schedule.next_free_vmr_alias(), "60001")

    def test_an_alias_the_caller_supplied_is_adopted(self):
        """The series endpoint's case: the alias came from the body — an
        existing VMR class being converted — so a row already sitting on it
        is the conference the class is held in, and adopting is the point."""
        vid = self.db.schedule.insert_vmr("Shared room", "60001")
        self.assertEqual(
            self.db.schedule.claim_bridged_alias("A class", "60001"), vid)
        self.assertEqual(len(self.db.schedule.list_vmrs()), 1)

    def test_an_alias_chosen_as_free_and_found_claimed_is_refused(self):
        """The importer's case, and the opposite answer. The number was
        allocated as free a whole validation pass ago; a row on it means
        the allocation lost a race, and adopting it would put the imported
        course in somebody else's conference."""
        self.db.schedule.insert_vmr("Someone else's course", "700000")
        with self.assertRaises(DestinationError) as caught:
            self.db.schedule.claim_bridged_alias("Spanish II", "700000", adopt=False)
        self.assertIn("chosen as free", str(caught.exception))
        # And nothing was rewritten on the way past.
        self.assertEqual(self.db.schedule.get_vmr_by_alias("700000")["name"],
                         "Someone else's course")

    def test_the_room_follows_the_name_of_the_class_that_named_it(self):
        self.db.schedule.claim_bridged_alias("HCC Sociology 101", "60001")
        self.db.schedule.claim_bridged_alias("HCC Sociology 101 (spring)", "60001",
                                    previous_name="HCC Sociology 101")
        self.assertEqual(self.db.schedule.get_vmr_by_alias("60001")["name"],
                         "HCC Sociology 101 (spring)")

    def test_a_room_somebody_else_named_is_left_alone(self):
        self.db.schedule.insert_vmr("Shared room", "60001")
        self.db.schedule.claim_bridged_alias("Renamed class", "60001",
                                    previous_name="Old class name")
        self.assertEqual(self.db.schedule.get_vmr_by_alias("60001")["name"],
                         "Shared room")

    def test_a_racing_claim_is_refused_in_words(self):
        """The window between reading and inserting. Callers turn this into
        a 409 rather than letting sqlite's UNIQUE message escape."""
        real_insert = self.db.schedule.insert_vmr

        def steal(name, alias, **kwargs):
            real_insert("Racer", alias)
            return real_insert(name, alias, **kwargs)

        self.db.schedule.insert_vmr = steal
        with self.assertRaises(DestinationError) as caught:
            self.db.schedule.claim_bridged_alias("HCC Sociology 101", "60001")
        self.assertIn("claimed by something else", str(caught.exception))


class TestClaimOccurrence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = DB(self.db_path)
        series_id = self.db.schedule.insert_series(
            "Math 101", "1001@x", "09:00", "10:00", "4", "2026-01-15", "2026-01-15", json.dumps(["Room A"])
        )
        self.db.schedule.add_occurrence(series_id, "2026-01-15")
        self.occ = self.db.schedule.get_pending_occurrences_for_day("2026-01-15")[0]

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_claim_occurrence_success(self):
        occ_id = self.occ["occurrence_id"]
        res = self.db.schedule.claim_occurrence(occ_id, expect="pending", to="starting")
        self.assertTrue(res)
        cur_occ = self.db.schedule.get_pending_occurrences_for_day("2026-01-15")[0]
        self.assertEqual(cur_occ["status"], "starting")

    def test_claim_occurrence_mismatch(self):
        occ_id = self.occ["occurrence_id"]
        res1 = self.db.schedule.claim_occurrence(occ_id, expect="pending", to="starting")
        self.assertTrue(res1)
        res2 = self.db.schedule.claim_occurrence(occ_id, expect="pending", to="starting")
        self.assertFalse(res2)


class SeriesPauseTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")

    def tearDown(self):
        self.db.close()

    def _create_series(self, name="Math 101", paused=False):
        return self.db.schedule.insert_series(
            name=name,
            vmr_alias="12345",
            start_time="09:00",
            end_time="10:00",
            days_of_week="0,2,4",
            start_date="2026-09-01",
            end_date="2026-09-30",
            participants='["Room A", "Room B"]',
            paused=paused,
        )

    def test_insert_series_with_paused_flag(self):
        s1 = self._create_series(name="Active Class", paused=False)
        s2 = self._create_series(name="Paused Class", paused=True)
        row1 = self.db.schedule.get_series(s1)
        row2 = self.db.schedule.get_series(s2)
        self.assertEqual(row1["paused"], 0)
        self.assertEqual(row2["paused"], 1)

    def test_set_series_paused_transitions_future_pending_occurrences(self):
        sid = self._create_series(paused=False)
        # Add a past, a today, and a future occurrence
        self.db.schedule.add_occurrence(sid, "2026-09-01")
        self.db.schedule.add_occurrence(sid, "2026-09-05")
        self.db.schedule.add_occurrence(sid, "2026-09-10")

        # Today is 2026-09-05
        res = self.db.schedule.set_series_paused(sid, True, today="2026-09-05")
        self.assertIsNotNone(res)
        affected, live = res
        self.assertEqual(affected, 2)  # 2026-09-05 and 2026-09-10
        self.assertFalse(live)

        series = self.db.schedule.get_series(sid)
        self.assertEqual(series["paused"], 1)

        occs = {o["date"]: o["status"] for o in self.db.schedule.get_occurrences("2026-09-01", "2026-09-30")}
        self.assertEqual(occs["2026-09-01"], "pending")  # in the past, untouched
        self.assertEqual(occs["2026-09-05"], "paused")
        self.assertEqual(occs["2026-09-10"], "paused")

    def test_set_series_paused_resume_restores_future_occurrences(self):
        sid = self._create_series(paused=True)
        self.db.schedule.add_occurrence(sid, "2026-09-05", status="paused")
        self.db.schedule.add_occurrence(sid, "2026-09-10", status="paused")

        res = self.db.schedule.set_series_paused(sid, False, today="2026-09-05")
        self.assertIsNotNone(res)
        affected, live = res
        self.assertEqual(affected, 2)
        self.assertFalse(live)

        series = self.db.schedule.get_series(sid)
        self.assertEqual(series["paused"], 0)

        occs = {o["date"]: o["status"] for o in self.db.schedule.get_occurrences("2026-09-01", "2026-09-30")}
        self.assertEqual(occs["2026-09-05"], "pending")
        self.assertEqual(occs["2026-09-10"], "pending")

    def test_set_series_paused_preserves_live_occurrence(self):
        sid = self._create_series(paused=False)
        self.db.schedule.add_occurrence(sid, "2026-09-05")
        occ = self.db.schedule.get_occurrences("2026-09-05", "2026-09-05")[0]
        self.db.schedule.update_occurrence_status(occ["occurrence_id"], "active")

        # Future occurrence too
        self.db.schedule.add_occurrence(sid, "2026-09-10")

        res = self.db.schedule.set_series_paused(sid, True, today="2026-09-05")
        affected, live = res
        self.assertEqual(affected, 1)  # only the pending one
        self.assertTrue(live)          # noticed active call

        occs = {o["date"]: o["status"] for o in self.db.schedule.get_occurrences("2026-09-01", "2026-09-30")}
        self.assertEqual(occs["2026-09-05"], "active")  # undisturbed
        self.assertEqual(occs["2026-09-10"], "paused")

    def test_set_series_paused_unknown_or_retired_is_none(self):
        self.assertIsNone(self.db.schedule.set_series_paused(999, True, today="2026-09-05"))
        sid = self._create_series()
        self.db.schedule.deactivate_series(sid, today="2026-09-05")
        self.assertIsNone(self.db.schedule.set_series_paused(sid, True, today="2026-09-05"))

    def test_deactivate_series_clears_paused_future_occurrences(self):
        sid = self._create_series(paused=True)
        self.db.schedule.add_occurrence(sid, "2026-09-05", status="paused")
        self.db.schedule.add_occurrence(sid, "2026-09-10", status="paused")

        cancelled, _ = self.db.schedule.deactivate_series(sid, today="2026-09-05")
        self.assertEqual(cancelled, 2)
        occs = self.db.schedule.get_occurrences("2026-09-01", "2026-09-30")
        self.assertEqual(occs, [])

    def test_exception_day_clears_paused_occurrences(self):
        sid = self._create_series(paused=True)
        self.db.schedule.add_occurrence(sid, "2026-09-05", status="paused")

        cancelled = self.db.schedule.add_exception_day("2026-09-05", "Snow Day")
        self.assertEqual(cancelled, 1)
        occs = self.db.schedule.get_occurrences("2026-09-05", "2026-09-05")
        self.assertEqual(occs, [])

    def test_occ_select_projects_series_paused(self):
        sid = self._create_series(paused=True)
        self.db.schedule.add_occurrence(sid, "2026-09-05", status="paused")
        occ = self.db.schedule.get_occurrences("2026-09-05", "2026-09-05")[0]
        self.assertEqual(occ["paused"], 1)


class SourceKeyTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")

    def tearDown(self):
        self.db.close()

    def _series(self, name):
        return self.db.schedule.insert_series(
            name=name, vmr_alias="60001", start_time="09:00",
            end_time="10:00", days_of_week="0", start_date="2026-09-01",
            end_date="2026-09-30", participants='["Riverbend HS"]')

    def test_a_new_series_has_no_key_until_an_export_mints_one(self):
        sid = self._series("Spanish II")
        self.assertIsNone(self.db.schedule.get_series(sid)["source_key"])
        self.db.schedule.set_series_source_key(sid, "spanish-ii")
        self.assertEqual(self.db.schedule.get_series(sid)["source_key"], "spanish-ii")

    def test_many_series_may_be_unkeyed_at_once(self):
        """SQLite treats NULLs as distinct under a UNIQUE index, which is
        what lets a database sit un-exported."""
        for name in ("A", "B", "C"):
            self._series(name)
        self.assertEqual(
            [s["source_key"] for s in self.db.schedule.list_series()],
            [None, None, None])

    def test_two_series_cannot_share_a_key(self):
        first = self._series("Spanish II")
        second = self._series("Spanish II")
        self.db.schedule.set_series_source_key(first, "spanish-ii")
        with self.assertRaises(Exception):  # noqa: B017 -- any refusal passes
            self.db.schedule.set_series_source_key(second, "spanish-ii")

    def test_reactivate_series_clears_the_retirement_date(self):
        """A key that matches a retired class means 'bring this one back',
        so the date reports use to exclude it has to go with it."""
        sid = self._series("Spanish II")
        self.db.schedule.deactivate_series(sid, today="2026-09-05")
        self.db.schedule.reactivate_series(sid)
        row = self.db.schedule.get_series(sid)
        self.assertEqual(row["active"], 1)
        self.assertIsNone(row["deactivated_at"])
        self.assertEqual([s["id"] for s in self.db.schedule.list_series()], [sid])


class CancellationTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.sid = self.db.schedule.insert_series(
            name="Spanish II", vmr_alias="60001", start_time="09:00",
            end_time="10:00", days_of_week="0,2,4", start_date="2026-09-01",
            end_date="2026-09-30", participants='["Riverbend HS"]')

    def tearDown(self):
        self.db.close()

    def _status(self, date_str):
        occs = self.db.schedule.get_occurrences(date_str, date_str)
        return occs[0]["status"] if occs else None

    def test_cancelling_flips_the_pending_occurrence(self):
        self.db.schedule.add_occurrence(self.sid, "2026-09-14")
        flipped = self.db.schedule.add_cancellation(self.sid, "2026-09-14", "Field trip")
        self.assertEqual(flipped, 1)
        self.assertEqual(self._status("2026-09-14"), "cancelled")

    def test_a_paused_occurrence_is_cancelled_too(self):
        self.db.schedule.add_occurrence(self.sid, "2026-09-14", status="paused")
        self.assertEqual(
            self.db.schedule.add_cancellation(self.sid, "2026-09-14"), 1)
        self.assertEqual(self._status("2026-09-14"), "cancelled")

    def test_a_live_occurrence_is_left_alone(self):
        """Ending a class in progress is what the board's End button is
        for; this method must not reach into one."""
        self.db.schedule.add_occurrence(self.sid, "2026-09-14", status="active")
        self.assertEqual(
            self.db.schedule.add_cancellation(self.sid, "2026-09-14"), 0)
        self.assertEqual(self._status("2026-09-14"), "active")

    def test_the_rule_stands_without_an_occurrence(self):
        """The rule is the truth: cancelling a date the materializer has
        not reached yet still has to stick."""
        self.assertEqual(
            self.db.schedule.add_cancellation(self.sid, "2026-11-02", "Snow"), 0)
        rules = self.db.schedule.get_cancellations()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["date"], "2026-11-02")

    def test_cancelling_twice_updates_the_reason_and_keeps_the_first_time(self):
        self.db.schedule.add_occurrence(self.sid, "2026-09-14")
        self.db.schedule.add_cancellation(self.sid, "2026-09-14", "Field trip",
                                 cancelled_at="2026-09-01T08:00:00")
        self.db.schedule.add_cancellation(self.sid, "2026-09-14", "Snow day",
                                 cancelled_at="2026-09-10T08:00:00")
        rules = self.db.schedule.get_cancellations()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["reason"], "Snow day")
        self.assertEqual(rules[0]["cancelled_at"], "2026-09-01T08:00:00")
        self.assertEqual(self._status("2026-09-14"), "cancelled")

    def test_removing_restores_the_occurrence(self):
        self.db.schedule.add_occurrence(self.sid, "2026-09-14")
        self.db.schedule.add_cancellation(self.sid, "2026-09-14")
        self.assertTrue(self.db.schedule.remove_cancellation(self.sid, "2026-09-14"))
        self.assertEqual(self._status("2026-09-14"), "pending")
        self.assertEqual(self.db.schedule.get_cancellations(), [])

    def test_a_paused_series_restores_to_paused(self):
        """DB has no opinion about which of pending/paused a restored class
        belongs in — the caller knows whether the series is paused."""
        self.db.schedule.add_occurrence(self.sid, "2026-09-14", status="paused")
        self.db.schedule.add_cancellation(self.sid, "2026-09-14")
        self.db.schedule.remove_cancellation(self.sid, "2026-09-14",
                                    restore_status="paused")
        self.assertEqual(self._status("2026-09-14"), "paused")

    def test_removing_a_rule_that_was_never_there(self):
        self.assertFalse(self.db.schedule.remove_cancellation(self.sid, "2026-09-14"))

    def test_get_cancellations_filters_by_series_and_date(self):
        other = self.db.schedule.insert_series(
            name="Art I", vmr_alias="60002", start_time="11:00",
            end_time="12:00", days_of_week="1", start_date="2026-09-01",
            end_date="2026-09-30", participants='["Hillcrest HS"]')
        self.db.schedule.add_cancellation(self.sid, "2026-09-14")
        self.db.schedule.add_cancellation(self.sid, "2026-09-21")
        self.db.schedule.add_cancellation(other, "2026-09-15")

        self.assertEqual(
            [(c["series_id"], c["date"]) for c in self.db.schedule.get_cancellations()],
            [(self.sid, "2026-09-14"), (other, "2026-09-15"),
             (self.sid, "2026-09-21")])
        self.assertEqual(
            [c["date"] for c in self.db.schedule.get_cancellations(series_id=self.sid)],
            ["2026-09-14", "2026-09-21"])
        self.assertEqual(
            [c["date"] for c in
             self.db.schedule.get_cancellations(since_date="2026-09-15")],
            ["2026-09-15", "2026-09-21"])

    def test_the_reason_rides_along_with_every_occurrence_read(self):
        """One projection, so the calendar and the board do not each issue
        a second query per row to find out why a class is off."""
        self.db.schedule.add_occurrence(self.sid, "2026-09-14")
        self.db.schedule.add_occurrence(self.sid, "2026-09-16")
        self.db.schedule.add_cancellation(self.sid, "2026-09-14", "Field trip")
        occs = {o["date"]: o["cancel_reason"]
                for o in self.db.schedule.get_occurrences("2026-09-01", "2026-09-30")}
        self.assertEqual(occs["2026-09-14"], "Field trip")
        self.assertIsNone(occs["2026-09-16"])

    def test_occurrence_detail_carries_the_reason(self):
        self.db.schedule.add_occurrence(self.sid, "2026-09-14")
        self.db.schedule.add_cancellation(self.sid, "2026-09-14", "Field trip")
        occ = self.db.schedule.get_occurrences("2026-09-14", "2026-09-14")[0]
        detail = self.db.calls.occurrence_detail(occ["occurrence_id"])
        self.assertEqual(detail["cancel_reason"], "Field trip")


class ExternalDestinationUpdateTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.dest_id = self.db.schedule.create_external_destination(
            "HCC SOC 150A", "1234@zoomcrc.com")

    def tearDown(self):
        self.db.close()

    def test_repointing_keeps_the_name(self):
        """The name is the identity every class resolves by; a room that
        moved to a new link is still the same room."""
        self.db.schedule.update_external_destination(self.dest_id, " 5678@zoomcrc.com ")
        row = self.db.schedule.get_external_destination(self.dest_id)
        self.assertEqual(row["name"], "HCC SOC 150A")
        self.assertEqual(row["destination"], "5678@zoomcrc.com")

    def test_a_blank_dial_string_is_refused(self):
        with self.assertRaises(DestinationError):
            self.db.schedule.update_external_destination(self.dest_id, "   ")
        self.assertEqual(
            self.db.schedule.get_external_destination(self.dest_id)["destination"],
            "1234@zoomcrc.com")


if __name__ == "__main__":
    unittest.main()
