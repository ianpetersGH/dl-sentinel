"""A fake Zoom response must not manufacture identity, absence or success."""
import unittest
from unittest.mock import patch

from sentinel.farend import (ABSENT, ACCOUNT_EXTERNAL, IN_CLASS, NOT_LIVE,
                             UNAUTHORIZED, UNKNOWN, WAITING_ROOM,
                             FarEndZoomClient, match_legs, sip_participants)
from sentinel.sip_identity import zoom_call_matches, zoom_meeting_id
from sentinel.tutoring.monitor import _Pass
from sentinel.tutoring.zoom import TutoringZoomClient
from sentinel.zoom import ZoomError, ZoomIncomplete, ZoomNotFound, ZoomNotLive
from test_farend import (MEETING, ROOM_A, ROOM_B, T0, FarEndTestCase, sip,
                        target)
from test_tutoring_monitor import MonitorTestCase, TUTOR_ONE
from test_tutoring_zoom import Clock, FakeZoom


class CRCIdentityTests(unittest.TestCase):
    def test_only_exact_meeting_ids_in_supported_crc_forms_match(self):
        destination = '81234567890.1234..123456@zoomcrc.com'
        for remote in ('81234567890@zoomcrc.com',
                       'sips:81234567890.1234@us.zoomcrc.com:5061;transport=tls',
                       '"Zoom" <sip:81234567890@zoomcrc.com>',
                       '<81234567890...654321@eu.zoomcrc.com>'):
            with self.subTest(remote=remote):
                self.assertTrue(zoom_call_matches(remote, destination))
        for remote in ('8123456789@zoomcrc.com', '812345678901@zoomcrc.com',
                       '81234567890@evil.example', '81234567890@evilzoomcrc.com',
                       '81234567890@zoomcrc.com.evil.example', '81234567890',
                       '81234567890foo@zoomcrc.com', '81234567890..1234@zoomcrc.com',
                       '81234567890@zoomcrc.com:99999',
                       '81234567890@zoomcrc.com;unknown=1',
                       '１２３４５６７８９０@zoomcrc.com',
                       'sip:81234567890@zoomcrc.com\nignored', None):
            with self.subTest(remote=remote):
                self.assertFalse(zoom_call_matches(remote, destination))
        self.assertIsNone(zoom_meeting_id('not-a-CRC'))
        self.assertFalse(zoom_call_matches(destination, 'bad@zoomcrc.com'))


class IdentityAmbiguityTests(unittest.TestCase):
    def test_duplicate_identity_mixed_status_is_order_independent_unknown(self):
        records = sip_participants([
            sip(sip_uri='a@rooms.invalid', status='in_meeting'),
            sip(sip_uri='a@rooms.invalid', status='in_waiting_room')])
        for ordered in (records, list(reversed(records))):
            result = match_legs([target('A', 'a@rooms.invalid')], ordered)
            self.assertEqual(result['A'][0], UNKNOWN)

    def test_one_caller_cannot_satisfy_two_rooms_with_the_same_hint(self):
        result = match_legs([target('A', 'a@rooms.invalid'),
                             target('B', 'a@rooms.invalid')],
                            sip_participants([sip(sip_uri='a@rooms.invalid')]))
        self.assertEqual([result[key][0] for key in ('A', 'B')], [UNKNOWN] * 2)

    def test_missing_unknown_and_future_status_do_not_become_in_class(self):
        for status in (None, '', 'unknown', 'new_zoom_state'):
            with self.subTest(status=status):
                result = match_legs([target('A', 'a@rooms.invalid')],
                                    sip_participants([sip(sip_uri='a@rooms.invalid',
                                                          status=status)]))
                self.assertEqual(result['A'][0], UNKNOWN)

    def test_malformed_unknown_device_cannot_prove_absence(self):
        for record in ('not-an-object', {'device': 'Unknown'}, {'device': 'New endpoint'}, {}):
            with self.subTest(record=record), self.assertRaises(ZoomIncomplete):
                sip_participants([record])

    def test_waiting_joined_and_absent_are_separate_observations(self):
        result = match_legs([target('A', 'a@rooms.invalid'),
                             target('B', 'b@rooms.invalid'),
                             target('C', 'c@rooms.invalid')], sip_participants([
            sip(sip_uri='a@rooms.invalid'),
            sip(sip_uri='b@rooms.invalid', status='in_waiting_room')]))
        self.assertEqual([result[key][0] for key in ('A', 'B', 'C')],
                         [IN_CLASS, WAITING_ROOM, ABSENT])


class ObservationTests(FarEndTestCase):
    def test_lost_authorization_clears_a_previous_success(self):
        self.fake.live(sip(sip_uri=ROOM_A.sip_uri))
        self.direct_session(ROOM_A)
        self.tick(3)
        self.assertEqual(self.state(), IN_CLASS)
        self.fake.raise_next = ZoomError('missing Dashboard scope', status=403)
        self.tick(6)
        self.assertEqual(self.state(), UNAUTHORIZED)
        self.assertEqual(self.monitor.findings(1, ROOM_A.name)[0]['severity'], 'info')
        self.assertEqual(self.alerter.raised, [])

    def test_unavailable_roster_clears_warning_without_asserting_recovery(self):
        self.fake.live(sip(sip_uri=ROOM_A.sip_uri, status='in_waiting_room'))
        self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(9)
        self.assertEqual(len(self.alerter.raised), 1)
        self.fake.raise_next = ZoomIncomplete('pagination incomplete')
        self.tick(12)
        self.assertEqual(self.state(), UNKNOWN)
        self.assertIn('no longer provides evidence', self.alerter.resolved[0]['why'])

    def test_meeting_disappearing_between_reads_is_not_absence(self):
        self.fake.live(sip(sip_uri=ROOM_A.sip_uri))
        self.direct_session(ROOM_A)
        with patch.object(self.fake, 'live_sip_participants',
                          side_effect=ZoomNotLive('meeting ended during roster read')):
            self.tick(3)
        self.assertEqual(self.state(), NOT_LIVE)
        self.assertEqual(self.alerter.raised, [])

    def test_previously_live_meeting_is_not_labelled_never_started(self):
        self.fake.live(sip(sip_uri=ROOM_A.sip_uri))
        self.direct_session(ROOM_A)
        self.tick(3)
        self.fake.idle()
        self.tick(6)
        self.assertEqual(self.state(), NOT_LIVE)

    def test_room_pair_fallback_is_not_a_zoom_call(self):
        session = self.direct_session(ROOM_A, ROOM_B)
        session.transport = 'room_pair'
        self.tick(3)
        self.assertEqual(self.fake.calls, [])
        self.assertIsNone(self.state())

    def test_external_ownership_is_explicit_and_never_alerts(self):
        self.direct_session(ROOM_A)
        self.tick(3)
        self.tick(30)
        self.assertEqual(self.state(), ACCOUNT_EXTERNAL)
        self.assertEqual(self.alerter.raised, [])


class OwnershipContractTests(unittest.TestCase):
    def test_both_adapters_require_matching_meeting_identity(self):
        for adapter in (FarEndZoomClient, TutoringZoomClient):
            for body in ({}, {'id': 'different'}):
                with self.subTest(adapter=adapter, body=body):
                    fake = FakeZoom()
                    fake.answer(f'/meetings/{MEETING}', 200, body)
                    client = adapter('a', 'b', 'c', transport=fake, clock=Clock())
                    with self.assertRaises(ZoomIncomplete):
                        client.on_account(MEETING)

    def test_tutoring_past_instances_are_not_proof_of_ownership(self):
        fake = FakeZoom()
        fake.answer(f'/meetings/{MEETING}', 404, {'code': 3001})
        fake.answer(f'/past_meetings/{MEETING}/instances', 200,
                    {'meetings': [{'uuid': 'external-instance'}]})
        client = TutoringZoomClient('a', 'b', 'c', transport=fake, clock=Clock())
        with self.assertRaises(ZoomNotFound):
            client.on_account(MEETING)
        self.assertEqual(len(fake.api_requests()), 1)

    def test_live_success_without_start_is_unavailable(self):
        fake = FakeZoom()
        fake.answer(f'/metrics/meetings/{MEETING}', 200, {})
        client = FarEndZoomClient('a', 'b', 'c', transport=fake, clock=Clock())
        with self.assertRaises(ZoomIncomplete):
            client.meeting_live(MEETING)


class TutoringOwnershipTests(MonitorTestCase):
    def test_report_path_checks_ownership_before_instances(self):
        self.fake.not_ours.add(TUTOR_ONE)
        self.fake.instances[TUTOR_ONE] = [{'uuid': 'external', 'start': T0}]
        context = _Pass(self.monitor, self.fake, T0)
        with self.assertRaises(ZoomNotFound):
            context.instances(TUTOR_ONE)
        self.assertEqual(self.fake.calls, [('on_account', TUTOR_ONE)])

    def test_unauthorized_ownership_never_falls_through_to_roster(self):
        self.fake.fail = ZoomError('scope unavailable', status=403)
        self.tick(5, '18:10')
        self.assertGreater(len(self.fake.calls), 0)
        self.assertTrue(all(name[0] == 'on_account' for name in self.fake.calls))
        self.assertEqual(self.math()['state'], 'unknown')


class IncompleteTutoringEvidenceTests(unittest.TestCase):
    def test_malformed_live_and_report_times_cannot_be_not_started(self):
        from test_tutoring_zoom import FakeZoom, client
        for body in ({}, {'start_time': 'bad'},
                     {'start_time': '2026-12-04T12:00:00Z', 'end_time': 'bad'}):
            for route, operation in (('/metrics/meetings/123', 'live_meeting'),
                                     ('/report/meetings/123', 'report_meeting')):
                fake = FakeZoom()
                fake.answer(route, 200, body)
                zoom = client(fake)
                with self.subTest(body=body, operation=operation), self.assertRaises(ZoomIncomplete):
                    getattr(zoom, operation)('123')

    def test_malformed_instance_cannot_be_no_meeting(self):
        from test_tutoring_zoom import FakeZoom, client
        for record in ({}, 'bad', {'uuid': 'a', 'start_time': 'bad'},
                       {'uuid': {}, 'start_time': '2026-12-04T12:00:00Z'}):
            fake = FakeZoom()
            fake.answer('/past_meetings/123/instances', 200, {'meetings': [record]})
            with self.subTest(record=record), self.assertRaises(ZoomIncomplete):
                client(fake).past_instances('123')

    def test_malformed_roster_cannot_shrink_together_time(self):
        from sentinel.tutoring.zoom import ParticipantKeys
        from test_tutoring_zoom import FakeZoom, client
        for record in ({}, 'bad', {'join_time': 'bad'},
                       {'join_time': '2026-12-04T12:00:00Z', 'leave_time': 'bad'},
                       {'join_time': '2026-12-04T12:00:00Z', 'status': 'future_status'}):
            fake = FakeZoom()
            fake.answer('/metrics/meetings/123/participants', 200, {'participants': [record]})
            with self.subTest(record=record), self.assertRaises(ZoomIncomplete):
                client(fake).live_participants('123', ParticipantKeys())

    def test_live_requires_explicit_join_state_but_report_may_omit_it(self):
        from sentinel.tutoring.zoom import ParticipantKeys
        from test_tutoring_zoom import FakeZoom, client
        for status in (None, ''):
            fake = FakeZoom()
            record = {'join_time': '2026-12-04T12:00:00Z', 'status': status}
            fake.answer('/metrics/meetings/123/participants', 200, {'participants': [record]})
            fake.answer('/report/meetings/123/participants', 200, {'participants': [record]})
            zoom = client(fake)
            with self.subTest(status=status), self.assertRaises(ZoomIncomplete):
                zoom.live_participants('123', ParticipantKeys())
            self.assertEqual(len(zoom.report_participants('123', ParticipantKeys())), 1)
