"""A lost dial response must not revive a call at an inferred origin."""

import json
import threading
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from fixtures import add_occurrence
from helpers import CallListCodec, FakePexip, restart_orchestrator
from sentinel.call_origin import capture_origin
from sentinel.config import PexipConfig
from test_orchestrator import make_orchestrator


class RestartOriginAdmissionTests(unittest.TestCase):
    def seed(self, state, origin_case, *, site=False, pexip_room=False, ad_hoc=False):
        orch, _, db, _ = make_orchestrator()
        self.addCleanup(db.close)
        orch.codec = CallListCodec()
        if site or pexip_room:
            orch.config.pexip = PexipConfig('https://original.invalid')
            orch.pexip = FakePexip()
        origin = json.dumps(capture_origin(orch.config, orch.config.devices))
        if origin_case == 'unknown':
            origin = None
        elif origin_case == 'malformed':
            origin = '{invalid'
        elif origin_case == 'changed':
            if site or pexip_room:
                orch.config.pexip = PexipConfig('https://replacement.invalid')
            else:
                orch.config.devices[0].ip = '192.0.2.200'
        name = 'College' if site else 'Room A'
        destination = ('12345@example.org' if site or pexip_room
                       else '81234567890@zoomcrc.com')
        date = '2026-01-15'
        series = db.schedule.insert_series(
            'Interrupted class', destination, '09:00', '10:00', '3', date, date,
            json.dumps(['Room A']))
        add_occurrence(db, series, date)
        occurrence = db.schedule.get_occurrences(date, date)[0]['occurrence_id']
        leg = {'device_name': name, 'state': state,
               'dial_direction': 'pexip' if site or pexip_room else 'codec'}
        if site:
            leg['external_destination'] = 'college@example.org'
        sid = db.calls.record_owned_session(
            destination, '2026-01-15T14:00:00+00:00', [leg],
            destination_kind='vmr' if site or pexip_room else 'external',
            dial_direction=leg['dial_direction'], occurrence_id=None if ad_hoc else occurrence,
            origin_runtime=origin)
        return orch, sid, name, origin

    def test_unknown_or_changed_origin_without_id_stays_cleanup_only(self):
        for site in (False, True):
            for state in ('pending', 'dialing', 'retrying', 'failed'):
                for origin_case in ('unknown', 'malformed', 'changed'):
                    with self.subTest(site=site, state=state, origin=origin_case):
                        orch, sid, name, origin = self.seed(state, origin_case, site=site)
                        with ExitStack() as stack:
                            targets = [(orch.codec, method) for method in
                                       ('dial', 'fetch_status_xml', 'disconnect_call')]
                            if site:
                                targets += [(orch.pexip, method) for method in (
                                    'dial_out', 'find_participant', 'get_participant',
                                    'participants', 'disconnect_participant', 'disconnect_conference')]
                            guards = [stack.enter_context(patch.object(
                                obj, method, side_effect=AssertionError('origin must be verified')))
                                for obj, method in targets]
                            for _ in range(2):
                                orch = restart_orchestrator(orch)
                                self.assertEqual(orch.restore_sessions(), [sid])
                                session = orch.session(sid)
                                self.assertTrue(session.closing)
                                self.assertEqual(session.state, 'disconnect_failed')
                                self.assertEqual(orch.live_class_states(), [])
                                self.assertEqual(orch.monitor_session(
                                    sid, background=False, ends_in_sec=3600),
                                    {'recovered': [], 'lost': []})
                                orch.redial_leg(sid, name, background=False)
                                failures = orch.teardown_owned(sid)
                                self.assertTrue(any('manual cleanup' in error
                                                    for _, error in failures))
                                saved = orch.db.calls.session_detail(sid)
                                self.assertEqual(saved['origin_runtime'], origin)
                                self.assertEqual(saved['state'], 'disconnect_failed')
                                self.assertIsNone(saved['ended_at'])
                            for guard in guards:
                                guard.assert_not_called()

    def test_matching_origin_still_adopts_a_call_whose_dial_response_was_lost(self):
        orch, sid, name, _ = self.seed('dialing', 'matching')
        orch.codec.calls[name] = [('77', '81234567890@zoomcrc.com', 'Connected')]
        restored = restart_orchestrator(orch)
        self.assertEqual(restored.restore_sessions(), [sid])
        self.assertFalse(restored.session(sid).closing)
        self.assertEqual(restored.monitor_session(sid, background=False, ends_in_sec=3600),
                         {'recovered': [name], 'lost': []})
        self.assertEqual(orch.codec.dialed, [])
        self.assertEqual(restored.session(sid).legs[0].codec_call_id, '77')
        self.assertEqual(restored.session_state(sid), 'active')

    def test_fresh_empty_codec_read_allows_recovery(self):
        orch, sid, name, _ = self.seed('dialing', 'matching')
        restored = restart_orchestrator(orch)
        restored.restore_sessions()
        restored.monitor_session(sid, background=False, ends_in_sec=3600)
        self.assertEqual(orch.codec.dialed, [(name, '81234567890@zoomcrc.com')])
        self.assertEqual(restored.session_state(sid), 'active')

    def test_uncertain_read_cannot_redial_even_manually_or_after_another_restart(self):
        observations = [
            OSError('offline'), b'<html/>', b'<Status>',
            b'<Status><Call item="7"><Status>Connected</Status></Call></Status>',
            b'<Status><Call item="7"><RemoteNumber>81234567890@zoomcrc.com</RemoteNumber>'
            b'<Status>Dialling</Status></Call></Status>',
            b'<Status><Call item="7"><RemoteNumber>81234567890@zoomcrc.com</RemoteNumber>'
            b'<Status>Connected</Status></Call><Call item="8">'
            b'<RemoteNumber>81234567890@zoomcrc.com</RemoteNumber>'
            b'<Status>Connected</Status></Call></Status>',
        ]
        for observation in observations:
            for state in ('pending', 'dialing', 'retrying', 'failed'):
                with self.subTest(observation=observation, state=state):
                    orch, sid, name, _ = self.seed(state, 'matching')
                    result = ({'side_effect': observation} if isinstance(observation, Exception)
                              else {'return_value': (observation, 'http', 1)})
                    with patch.object(orch.codec, 'fetch_status_xml', **result):
                        for _ in range(2):
                            orch = restart_orchestrator(orch)
                            orch.restore_sessions()
                            self.assertEqual(orch.monitor_session(
                                sid, background=False, ends_in_sec=3600),
                                {'recovered': [], 'lost': []})
                            orch.redial_leg(sid, name, background=False)
                            self.assertIn('interrupted dial held', orch.session(sid).legs[0].error)
                            self.assertEqual(orch.codec.dialed, [])
                            self.assertIsNone(orch.db.calls.session_detail(sid)['ended_at'])
                    # A later complete observation can settle the uncertainty.
                    orch.codec.calls[name] = [('77', '81234567890@zoomcrc.com', 'Connected')]
                    orch.redial_leg(sid, name, background=False)
                    self.assertEqual(orch.codec.dialed, [])
                    self.assertEqual(orch.session(sid).legs[0].codec_call_id, '77')

    def test_pexip_owns_restart_proof_without_codec_http(self):
        for site in (False, True):
            for manual in (False, True):
                with self.subTest(site=site, manual=manual):
                    orch, sid, name, _ = self.seed('dialing', 'matching',
                                                  site=site, pexip_room=not site)
                    destination = ('college@example.org' if site
                                   else orch.config.devices[0].sip_uri)
                    participant = {'id': 'owned', 'remote_alias': destination,
                                   'connect_time': '2026-01-15T14:00:00Z'}
                    with patch.object(orch.pexip, 'participants', return_value=[participant]), \
                            patch.object(orch.codec, 'fetch_status_xml',
                                         side_effect=AssertionError('codec must not be read')) as read:
                        restored = restart_orchestrator(orch)
                        restored.restore_sessions()
                        if manual:
                            restored.redial_leg(sid, name, background=False)
                        else:
                            restored.monitor_session(sid, background=False, ends_in_sec=3600)
                        read.assert_not_called()
                    self.assertEqual(orch.pexip.dialouts, [])
                    self.assertEqual(orch.codec.dialed, [])
                    self.assertEqual(restored.session(sid).legs[0].pexip_participant_id, 'owned')
                    self.assertEqual(restored.session_state(sid), 'active')

    def test_pending_ambiguous_or_unreadable_pexip_cannot_duplicate_an_interrupted_dial(self):
        for site in (False, True):
            for case in ('pending', 'ambiguous', 'unreadable', 'incomplete'):
                with self.subTest(site=site, case=case):
                    orch, sid, name, _ = self.seed('dialing', 'matching',
                                                  site=site, pexip_room=not site)
                    destination = ('college@example.org' if site
                                   else orch.config.devices[0].sip_uri)
                    participant = {'id': 'owned', 'remote_alias': destination,
                                   'connect_time': '2026-01-15T14:00:00Z'}
                    observations = {
                        'pending': [dict(participant, connect_time=None)],
                        'ambiguous': [participant, dict(participant, id='second')],
                        'incomplete': [{'id': 'unidentified'}],
                    }
                    result = ({'side_effect': OSError('offline')} if case == 'unreadable'
                              else {'return_value': observations[case]})
                    with patch.object(orch.pexip, 'participants', **result):
                        for _ in range(2):
                            orch = restart_orchestrator(orch)
                            orch.restore_sessions()
                            orch.monitor_session(sid, background=False, ends_in_sec=3600)
                            orch.redial_leg(sid, name, background=False)
                            self.assertEqual(orch.pexip.dialouts, [])
                            self.assertEqual(orch.codec.dialed, [])
                            self.assertIn('re-dial held', orch.session(sid).legs[0].error)
                    with patch.object(orch.pexip, 'participants', return_value=[participant]):
                        orch.redial_leg(sid, name, background=False)
                    self.assertEqual(orch.pexip.dialouts, [])
                    self.assertEqual(orch.session_state(sid), 'active')

    def test_empty_pexip_observation_allows_one_dial(self):
        for site in (False, True):
            with self.subTest(site=site):
                orch, sid, name, _ = self.seed('dialing', 'matching',
                                              site=site, pexip_room=not site)
                orch.pexip.external_present = True
                restored = restart_orchestrator(orch)
                restored.restore_sessions()
                with patch.object(orch.pexip, 'participants', return_value=[]):
                    restored.monitor_session(sid, background=False, ends_in_sec=3600)
                self.assertEqual(len(orch.pexip.dialouts), 1)
                self.assertEqual(orch.codec.dialed, [])
                self.assertEqual(restored.session_state(sid), 'active')

    def test_changing_direction_cannot_bypass_the_original_owner(self):
        for original, requested in (('codec', 'pexip'), ('pexip', 'codec')):
            with self.subTest(original=original, requested=requested):
                orch, sid, name, _ = self.seed('dialing', 'matching', pexip_room=True)
                orch.db.calls.update_leg(sid, name, state='dialing', dial_direction=original)
                orch.codec.calls[name] = [('77', '12345@example.org', 'Connected')]
                with patch.object(orch.pexip, 'participants', return_value=[{
                        'id': 'original', 'remote_alias': orch.config.devices[0].sip_uri,
                        'connect_time': None}]):
                    for _ in range(2):
                        orch = restart_orchestrator(orch)
                        orch.restore_sessions()
                        with self.assertRaisesRegex(ValueError, 'interrupted call'):
                            orch.redial_leg(sid, name, background=False, direction=requested)
                        self.assertEqual(orch.session(sid).legs[0].dial_direction, original)
                        saved = orch.db.calls.session_detail(sid)['legs'][0]
                        self.assertEqual(saved['dial_direction'], original)
                        self.assertEqual(orch.pexip.dialouts, [])
                        self.assertEqual(orch.codec.dialed, [])

    def test_background_retry_is_accepted_without_waiting_for_monitor_io(self):
        orch, sid, name, _ = self.seed('dialing', 'matching')
        orch = restart_orchestrator(orch)
        orch.restore_sessions()
        session = orch.session(sid)
        accepted = threading.Event()
        errors = []

        def request():
            try:
                orch.redial_leg(sid, name, background=True)
                accepted.set()
            except BaseException as exc:
                errors.append(exc)

        with session._recovery_lock:
            worker = threading.Thread(target=request)
            worker.start()
            try:
                self.assertTrue(accepted.wait(2), 'background control blocked behind monitor')
                self.assertEqual(orch.codec.dialed, [])
            finally:
                session.closing = True
        worker.join(5)
        self.assertTrue(orch.join_workers(5))
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(orch.codec.dialed, [])

    def test_interrupted_connect_now_keeps_cleanup_ownership_without_a_saved_id(self):
        for pexip_room in (False, True):
            with self.subTest(pexip_room=pexip_room):
                orch, sid, name, _ = self.seed('dialing', 'matching',
                                              pexip_room=pexip_room, ad_hoc=True)
                if not pexip_room:
                    orch.codec.calls[name] = [('77', '81234567890@zoomcrc.com', 'Connected')]
                with ExitStack() as stack:
                    participants = []
                    if pexip_room:
                        participants.append({'id': 'pending',
                                             'remote_alias': orch.config.devices[0].sip_uri,
                                             'connect_time': None})
                        stack.enter_context(patch.object(orch.pexip, 'participants',
                                                         side_effect=lambda _, rows=participants: rows.copy()))
                    for _ in range(2):
                        orch = restart_orchestrator(orch)
                        self.assertEqual(orch.restore_sessions(), [sid])
                        self.assertTrue(orch.session(sid).closing)
                        self.assertEqual(orch.session_state(sid), 'disconnect_failed')
                        self.assertEqual(orch.monitor_session(sid, background=False),
                                         {'recovered': [], 'lost': []})
                        self.assertTrue(orch.teardown_owned(sid))
                        self.assertEqual(orch.codec.dialed, [])
                        self.assertEqual(orch.codec.disconnected, [])
                        if pexip_room:
                            self.assertEqual(orch.pexip.dialouts, [])
                            self.assertEqual(orch.pexip.participant_disconnects, [])
                        self.assertIsNone(orch.db.calls.session_detail(sid)['ended_at'])
                    # After the operator ends the call, a complete empty read
                    # can finish cleanup without issuing any hangup or dial.
                    participants.clear()
                    orch.codec.calls.clear()
                    self.assertEqual(orch.teardown_owned(sid), [])
                    self.assertIsNotNone(orch.db.calls.session_detail(sid)['ended_at'])
