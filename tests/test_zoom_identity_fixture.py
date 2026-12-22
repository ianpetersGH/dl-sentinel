import json
import unittest

from tools.zoom_identity_fixture import sanitize_capture


class SanitizedIdentityTests(unittest.TestCase):
    def test_only_minimized_pseudonyms_and_status_leave_the_tool(self):
        result = sanitize_capture({
            'rooms': [{'name': 'Private classroom', 'sip_uri': '18115@private.invalid',
                       'remote_number': '81234567890.1298..123456@zoomcrc.com'}],
            'participants': [
                {'device': 'H.323/SIP', 'status': 'in_waiting_room',
                 'sip_uri': '18115@private.invalid', 'user_name': 'Private classroom',
                 'email': 'secret@example.invalid', 'ip_address': '203.0.113.123'},
                {'device': 'Windows', 'user_name': 'Student canary',
                 'email': 'student@example.invalid'},
            ]})
        raw = json.dumps(result)
        for secret in ('Private classroom', '18115', 'private.invalid', '1298',
                       '123456', 'secret@example.invalid', '203.0.113.123',
                       'Student canary', 'student@example.invalid'):
            self.assertNotIn(secret, raw)
        self.assertEqual(len(result['participants']), 1)
        self.assertEqual(result['rooms'][0]['sip_uri'], result['participants'][0]['sip_uri'])
        self.assertEqual(result['rooms'][0]['name'], result['participants'][0]['user_name'])

    def test_unsupported_shapes_and_fields_are_not_echoed(self):
        result = sanitize_capture({'rooms': [{'remote_number': 'sensitive opaque value'}],
                                   'participants': [{'device': 'SIP', 'status': 'secret-status',
                                                     'sip_uri': 'sensitive-value'}],
                                   'extra': 'secret'})
        self.assertNotIn('sensitive', repr(result))
        self.assertNotIn('secret', repr(result))
        self.assertEqual(result['participants'][0]['status'], 'unknown')


class ReplayDepartureTests(unittest.TestCase):
    def test_departed_sip_caller_stays_departed_after_sanitizing(self):
        from sentinel.farend import sip_participants
        raw = {'device': 'H.323/SIP', 'status': 'in_meeting',
               'sip_uri': 'private@rooms.invalid', 'leave_time': '2026-12-04T12:30:00Z'}
        result = sanitize_capture({'rooms': [], 'participants': [raw]})
        self.assertEqual(sip_participants(result['participants']), [])
        self.assertNotIn('2026-12-04', repr(result))

    def test_unknown_device_is_retained_without_personal_fields(self):
        from sentinel.farend import sip_participants
        from sentinel.zoom import ZoomIncomplete
        result = sanitize_capture({'rooms': [], 'participants': [
            {'device': 'Future private endpoint', 'email': 'secret@example.invalid'}]})
        self.assertEqual(result['participants'], [{'device': 'Unknown'}])
        with self.assertRaises(ZoomIncomplete):
            sip_participants(result['participants'])
