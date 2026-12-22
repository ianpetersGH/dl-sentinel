"""Observed call times retain instants; legacy local records stay uncertain."""
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fixtures import make_config, make_service, seed_session
from sentinel import reports
from sentinel.db import DB
from sentinel.timeutil import get_zone, observation_date, observation_order_key, parse_observed_utc


class CallHistoryClockTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(':memory:'))
        self.addCleanup(self.db.close)
        self.config = make_config(timezone='America/New_York')

    def leg(self, sid, stamp, connected=None, disconnected=None):
        seed_session(self.db, sid, 'example.org', stamp, 'disconnected', None)
        self.db.calls.record_leg(sid, 'Room A', 'connected')
        self.db.calls.update_leg(sid, 'Room A', connected_at=connected,
                                 disconnected_at=disconnected)

    def test_inclusive_configured_dates_and_explicit_legacy_basis(self):
        stamps = ['2026-11-01T03:59:59+00:00', '2026-11-01T04:00:00+00:00',
                  '2026-11-02T04:59:59+00:00', '2026-11-02T05:00:00+00:00',
                  '2026-11-01T01:30:00', '2026-11-01-invalid']
        for sid, stamp in enumerate(stamps, 1):
            self.leg(sid, stamp)
        rows = self.db.calls.legs_in_range('2026-11-01', '2026-11-01',
                                          get_zone('America/New_York'))
        self.assertEqual([r['session_id'] for r in rows], [5, 2, 3])
        self.assertEqual({r['session_date'] for r in rows}, {'2026-11-01'})
        self.assertEqual(rows[0]['session_time_basis'], 'legacy_local_unknown')
        self.assertEqual(rows[1]['session_time_basis'], 'offset_recorded')
        self.assertEqual(rows[0]['session_created_at'], stamps[4])

    def test_opposite_offsets_can_span_two_recorded_dates(self):
        self.leg(1, '2026-01-02T00:30:00+14:00')
        rows = self.db.calls.legs_in_range('2025-12-31', '2025-12-31',
                                          timezone(timedelta(hours=-12)))
        self.assertEqual([r['session_id'] for r in rows], [1])
        self.assertEqual(rows[0]['session_date'], '2025-12-31')

    def test_utc_day_does_not_choose_room_report_day(self):
        self.leg(1, '2026-01-06T02:00:00+00:00', '2026-01-06T02:00:10+00:00',
                 '2026-01-06T02:10:10+00:00')
        selected = reports.usage_minutes(self.db, self.config, '2026-01-05', '2026-01-05')
        excluded = reports.usage_minutes(self.db, self.config, '2026-01-06', '2026-01-06')
        self.assertEqual(selected['summary']['delivered_total_minutes'], 10)
        self.assertEqual(excluded['rows'], [])

    def test_room_history_keeps_snapshot_timezone_when_live_config_changes(self):
        self.leg(1, '2026-01-06T02:00:00+00:00')
        service = make_service(self.config, self.db)
        original = service.device_detail

        def changed_after_snapshot(*args, **kwargs):
            result = original(*args, **kwargs)
            service.config.timezone = 'UTC'
            return result

        with patch('sentinel.service.local_today', return_value='2026-01-05'), \
                patch.object(service, 'device_detail', side_effect=changed_after_snapshot):
            detail = service.room_detail('Room A', days=1)
        self.assertEqual(detail['timezone'], 'America/New_York')
        self.assertEqual([leg['session_id'] for leg in detail['legs']], [1])
        self.assertEqual(detail['legs'][0]['session_date'], '2026-01-05')

    def test_legacy_connected_evidence_is_not_a_missing_connection(self):
        occurrence = {'occurrence_id': 7, 'date': '2026-11-01', 'name': 'Class',
                      'starts_at_utc': '2026-11-01T05:00:00+00:00'}
        result = reports._connect_timing(occurrence, [{'connected_at': '2026-11-01T01:30:00'}],
                                         get_zone('America/New_York'))
        self.assertTrue(result['timing_unknown'])
        self.assertFalse(result['never_completed_the_set'])
        self.assertIsNone(result['seconds_to_all_connected'])
        self.leg(1, '2026-11-01T01:00:00', '2026-11-01T01:30:00', '2026-11-01T01:45:00')
        usage = reports.usage_minutes(self.db, self.config, '2026-11-01', '2026-11-01')
        self.assertEqual(usage['summary']['delivered_legs_unknown'], 1)
        self.assertEqual(usage['summary']['delivered_legs_estimated'], '0 of 0')
        self.assertEqual(usage['rows'], [])

    def test_duration_across_both_dst_transitions_uses_instants(self):
        for connected, disconnected in [
            ('2026-03-08T01:59:30-05:00', '2026-03-08T03:00:30-04:00'),
            ('2026-11-01T01:59:30-04:00', '2026-11-01T01:00:30-05:00'),
        ]:
            with self.subTest(connected=connected):
                self.assertEqual(reports._leg_duration_minutes(
                    {'connected_at': connected, 'disconnected_at': disconnected},
                    get_zone('America/New_York')), (1, False))
        self.assertEqual(reports._leg_duration_minutes(
            {'connected_at': '2026-11-01T06:00:00+00:00',
             'disconnected_at': '2026-11-01T05:00:00+00:00'}, get_zone()), (None, False))

    def test_legacy_fold_never_acquires_an_offset(self):
        self.assertIsNone(parse_observed_utc('2026-11-01T01:30:00'))
        self.assertEqual(observation_date('2026-11-01T01:30:00', get_zone('Pacific/Honolulu')),
                         ('2026-11-01', 'legacy_local_unknown'))
        self.assertEqual(parse_observed_utc('2026-11-01T01:30:00-05:00'),
                         datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc))

    def test_mixed_offsets_sort_by_instant_and_legacy_stays_in_its_date_group(self):
        stamps = ['2026-11-01T01:55:00-04:00', '2026-11-01T01:10:00-05:00',
                  '2026-11-01T02:00:00']
        self.assertEqual(sorted(stamps, key=lambda stamp: observation_order_key(stamp, get_zone()),
                                reverse=True), [stamps[1], stamps[0], stamps[2]])

    def test_new_call_lifecycle_persists_utc_offsets(self):
        from test_orchestrator import make_orchestrator
        orch, codec, db, _log = make_orchestrator()
        codec.set("Room A")
        self.addCleanup(db.close)
        sid = orch.connect_now(['Room A'], 'example.org', background=False)
        self.assertEqual(orch.teardown(sid), [])
        saved = db.calls.session_detail(sid)
        stamps = [saved['created_at'], saved['ended_at'], saved['legs'][0]['connected_at'],
                  saved['legs'][0]['disconnected_at']]
        for stamp in stamps:
            self.assertIsNotNone(stamp)
            self.assertEqual(datetime.fromisoformat(stamp).utcoffset(), timedelta(0))

    def test_date_envelope_is_bounded_at_supported_calendar_edges(self):
        for sid, day in enumerate(('0001-01-01', '9999-12-31'), 1):
            self.leg(sid, day + 'T12:00:00+00:00')
            selected = self.db.calls.legs_in_range(day, day, timezone.utc)
            self.assertEqual([row['session_id'] for row in selected], [sid])
        self.assertIsNone(parse_observed_utc('0001-01-01T00:00:00+14:00'))
        self.assertEqual(observation_date('0001-01-01T00:00:00+00:00', get_zone()),
                         (None, 'invalid'))
