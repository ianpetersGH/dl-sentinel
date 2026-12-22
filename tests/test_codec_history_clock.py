"""Manifest offsets are evidence; imported legacy wall times stay ambiguous."""

import unittest
from datetime import datetime, timedelta, timezone

from sentinel.codec_history.history import CodecHistory, _attempt_failed, _iso, stamp


class ManifestClockTests(unittest.TestCase):
    def test_offsets_normalize_to_utc_without_changing_the_instant(self):
        self.assertEqual(_iso("2026-03-08T01:59:30.123-05:00"),
                         "2026-03-08T06:59:30+00:00")
        self.assertEqual(_iso("2026-11-01T01:30:00-04:00"),
                         "2026-11-01T05:30:00+00:00")
        self.assertEqual(_iso("2026-11-01T01:30:00-05:00"),
                         "2026-11-01T06:30:00+00:00")

    def test_naive_legacy_is_preserved_without_inventing_an_offset(self):
        self.assertEqual(_iso("2026-11-01T01:30:00.123"), "2026-11-01T01:30:00")
        self.assertEqual(_iso("2026-03-08T02:30:00"), "2026-03-08T02:30:00")
        self.assertIsNone(_iso("not a date"))
        self.assertEqual(datetime.fromisoformat(stamp()).utcoffset(), timedelta(0))

    def test_manifest_forward_order_is_by_instant(self):
        fields = CodecHistory._manifest_dates(
            {"last_verified": "2026-12-04T11:00:00+00:00",
             "last_attempt": "2026-12-04T13:00:00+03:00", "last_error": "old failure"},
            {"last_read_ok": "2026-12-04T12:00:00+02:00"}, 7)
        self.assertEqual(fields["last_read_ok"], "2026-12-04T11:00:00+00:00")
        self.assertEqual(fields["last_attempt"], "2026-12-04T11:00:00+00:00")
        self.assertIsNone(fields["last_error"])

    def test_mixed_bases_do_not_replace_existing_observations(self):
        fields = CodecHistory._manifest_dates(
            {"last_verified": "2026-12-04T12:00:00+00:00",
             "last_attempt": "2026-12-04T12:00:00+00:00"},
            {"last_read_ok": "2026-12-04T07:00:00",
             "last_attempt": "2026-12-04T07:00:00"}, 7)
        self.assertEqual(fields, {})

    def test_equal_instants_and_truncated_subseconds_keep_explicit_failure(self):
        for verified, attempted in (
                ("2026-12-04T07:00:00-05:00", "2026-12-04T12:00:00+00:00"),
                ("2026-12-04T12:00:00.1+00:00", "2026-12-04T12:00:00.9+00:00")):
            for state in ({}, {"last_attempt": "2026-12-04T12:00:00+00:00",
                               "last_read_ok": "2026-12-04T12:00:00+00:00"}):
                with self.subTest(verified=verified, state=state):
                    fields = CodecHistory._manifest_dates(
                        {"last_verified": verified, "last_attempt": attempted,
                         "last_error": "connection refused"}, state, 7)
                    self.assertEqual(fields["last_error"], "connection refused")
                    self.assertTrue(_attempt_failed({**state, **fields}))

    def test_same_second_success_import_does_not_erase_existing_failure(self):
        stamp = "2026-12-04T12:00:00+00:00"
        state = {"last_attempt": stamp, "last_read_ok": stamp,
                 "last_error": "connection refused"}
        fields = CodecHistory._manifest_dates(
            {"last_verified": stamp, "last_attempt": stamp, "last_error": None}, state, 7)
        self.assertTrue(_attempt_failed({**state, **fields}))

    def test_an_actual_failed_read_remains_unread_across_legacy_boundary(self):
        self.assertTrue(_attempt_failed({"last_attempt": "2026-12-04T12:00:00+00:00",
                                        "last_read_ok": "2026-12-04T07:00:00",
                                        "last_error": "no response"}))
        self.assertFalse(_attempt_failed({"last_attempt": "2026-12-04T12:00:00+00:00",
                                         "last_read_ok": "2026-12-04T12:00:00+00:00"}))

    def test_new_aware_stamp_is_utc_while_explicit_legacy_stays_naive(self):
        self.assertEqual(stamp(datetime(2026, 12, 4, 7, tzinfo=timezone(timedelta(hours=-5)))),
                         "2026-12-04T12:00:00+00:00")
        self.assertEqual(stamp(datetime(2026, 12, 4, 7)), "2026-12-04T07:00:00")
