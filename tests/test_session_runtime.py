"""An admitted call keeps one device/settings/client generation across reload."""

import threading
import json
from dataclasses import replace
from unittest.mock import patch

from helpers import CallListCodec, FakePexip, fast_clock, restart_orchestrator
from sentinel.call_origin import capture_origin, device_origin, endpoint, node_origin
from sentinel.config import PexipConfig
from test_config_reload import ReloadTestCase


class EndpointCodec(CallListCodec):
    """A local CallId belongs to an endpoint, independently of its room label."""
    def dial(self, device, *args, **kwargs):
        return super().dial(replace(device, name=device.ip), *args, **kwargs)

    def fetch_status_xml(self, device):
        return super().fetch_status_xml(replace(device, name=device.ip))

    def disconnect_call(self, device, *args, **kwargs):
        result = super().disconnect_call(replace(device, name=device.ip), *args, **kwargs)
        call_id = args[0] if args else kwargs.get('call_id')
        self.calls[device.ip] = [call for call in self.calls.get(device.ip, [])
                                 if call_id is not None and call[0] != call_id]
        return result


class SessionRuntimeTests(ReloadTestCase):
    def setUp(self):
        super().setUp()
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.orch.codec = self.codec
        self.orch.sleep, self.orch.monotonic = fast_clock()
        self.old = FakePexip()
        self.new = FakePexip()
        self.orch.pexip = self.old
        self.room = self.service.config.devices[0].name

    def reload(self):
        def change(raw):
            raw['devices'][0].update(ip='192.0.2.88', password='replacement',
                                     sip_uri='new-room@example.org', auto_answer=True)
            raw['pexip'] = {'address': 'https://new-node.invalid',
                            'username': 'synthetic', 'password': 'synthetic',
                            'system_location': 'synthetic'}
        self.edit(change)
        with patch('sentinel.pexip.PexipClient', return_value=self.new):
            self.service.reload_config()

    def test_reload_during_held_dial_keeps_verification_quality_and_cleanup_on_old_runtime(self):
        entered, release = threading.Event(), threading.Event()
        devices = []
        original = self.codec.dial

        def dial(dev, *args, **kwargs):
            devices.append((dev.ip, dev.password))
            result = original(dev, *args, **kwargs)
            entered.set()
            self.assertTrue(release.wait(5))
            return result

        old_config = self.service.config.devices[0]
        with patch.object(self.codec, 'dial', side_effect=dial):
            sid = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec')
            try:
                self.assertTrue(entered.wait(5))
                self.reload()
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        session = self.orch.session(sid)
        self.assertEqual(session.runtime.generation, 0)
        self.assertIs(session.runtime.pexip, self.old)
        self.assertEqual(devices, [(old_config.ip, old_config.password)])
        self.assertEqual(session.runtime.config.devices[0].ip, old_config.ip)
        self.assertNotEqual(session.runtime.config.devices[0].ip, self.service.config.devices[0].ip)
        self.assertTrue(session.legs[0].pexip_verified)
        with patch.object(self.old, 'participant_media_streams', return_value=[], create=True) as media, \
                patch.object(self.old, 'packet_loss_pct', return_value=0, create=True):
            self.orch.sample_quality(sid)
            self.assertEqual(media.call_args.args, (session.legs[0].pexip_participant_id,))
        with patch.object(self.codec, 'disconnect_call', wraps=self.codec.disconnect_call) as disconnect:
            self.assertEqual(self.orch.teardown(sid), [])
            self.assertEqual(disconnect.call_args.args[0].ip, old_config.ip)
        self.assertEqual(self.old.conference_disconnects, ['class'])
        self.assertEqual(self.new.conference_disconnects, [])
        fresh = self.orch.connect_now([self.room], 'other@example.org',
                                      dial_direction='pexip', background=False)
        self.assertIs(self.orch.session(fresh).runtime.pexip, self.new)
        self.assertEqual(self.new.dialouts, [('other', 'new-room@example.org')])
        self.orch.teardown(fresh)

    def test_late_pexip_response_is_cleaned_on_the_client_that_created_it(self):
        entered, release = threading.Event(), threading.Event()
        original = self.old.dial_out

        def dial(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            self.assertTrue(release.wait(5))
            return result

        with patch.object(self.old, 'dial_out', side_effect=dial):
            sid = self.orch.connect_now([], 'class@example.org',
                external_sites=[{'site': 'College', 'destination': 'college@example.org'}])
            try:
                self.assertTrue(entered.wait(5))
                self.orch.teardown(sid)
                self.reload()
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(self.old.participant_disconnects, ['pex-dialout-1'])
        self.assertEqual(self.new.participant_disconnects, [])
        self.assertEqual(self.new.conference_disconnects, [])

    def test_far_end_identity_stays_with_the_captured_sip_uri_after_reload(self):
        sid = self.orch.connect_now([self.room], '81234567890@zoomcrc.com',
                                   dial_direction='codec', background=False)
        monitor = self.service.far_end_monitor
        before = monitor._zoom_legs()[(sid, self.room)]
        self.reload()
        after = monitor._zoom_legs()[(sid, self.room)]
        self.assertEqual(after['uris'], before['uris'])
        self.assertIn('18101@example.org', after['uris'])
        self.assertNotIn('new-room@example.org', after['uris'])

    def test_same_room_name_and_local_id_on_a_new_endpoint_do_not_transfer_old_ownership(self):
        codec = EndpointCodec()
        self.orch.codec = codec
        original_ip = self.service.config.devices[0].ip
        old = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec', background=False)
        self.reload()
        new_ip = self.service.config.devices[0].ip
        newer = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec', background=False)
        self.assertEqual(self.orch.teardown_owned(old), [])
        self.assertEqual(codec.disconnected, [(original_ip, '1')])
        self.assertEqual(codec.calls[original_ip], [])
        self.assertEqual(codec.calls[new_ip], [('1', 'class@example.org', 'Connected')])
        self.assertEqual(self.orch.session_state(newer), 'active')

    def test_restart_refuses_changed_endpoint_even_when_local_id_and_alias_match(self):
        codec = EndpointCodec()
        self.orch.codec = codec
        old = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec', background=False)
        original_ip = self.service.config.devices[0].ip
        self.reload()
        new_ip = self.service.config.devices[0].ip
        codec.calls[new_ip] = [('1', 'class@example.org', 'Connected')]
        restored = restart_orchestrator(self.orch)
        self.assertEqual(restored.restore_sessions(), [old])
        with patch.object(codec, 'fetch_status_xml', side_effect=AssertionError('must not read a replacement endpoint')):
            self.assertTrue(restored.teardown(old))
            self.assertTrue(restored.session(old).closing)
        self.assertEqual(codec.disconnected, [])
        self.assertTrue(codec.calls[original_ip])
        self.assertTrue(codec.calls[new_ip])
        self.assertEqual(self.new.conference_disconnects, [])

    def test_unknown_legacy_origin_is_not_invented_from_current_settings(self):
        sid = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec', background=False)
        with self.service.db.transaction():
            self.service.db.conn.execute('UPDATE call_sessions SET origin_runtime = NULL WHERE id = ?', (sid,))
        restored = restart_orchestrator(self.orch)
        restored.restore_sessions()
        with patch.object(self.codec, 'fetch_status_xml', side_effect=AssertionError('unknown origin must not be read')):
            failures = restored.teardown(sid)
        self.assertTrue(any('origin is unknown' in error for _name, error in failures))
        self.assertEqual(self.codec.disconnected, [])
        self.assertIsNone(self.service.db.calls.session_detail(sid)['origin_runtime'])

    def test_origin_contains_no_credentials_and_node_comparison_preserves_endpoint(self):
        self.service.config.pexip = PexipConfig(
            'https://url-user:url-password@node.invalid:8443/api/?token=hidden#fragment',
            username='private-user', password='private-password')
        self.service.config.devices[0] = replace(self.service.config.devices[0],
            sip_uri='sip:room:sip-password@example.org?token=sip-query-token')
        origin = capture_origin(self.service.config, self.service.config.devices)
        text = json.dumps(origin)
        for secret in ('url-user', 'url-password', 'private-user', 'private-password', 'hidden', 'old-pw',
                       'sip-password', 'sip-query-token', 'sip_uri'):
            self.assertNotIn(secret, text)
        changed = replace(self.service.config.devices[0],
            sip_uri='sip:room:SIP-password@example.org?token=sip-query-token')
        self.assertNotEqual(device_origin(changed), origin['rooms'][self.room])
        self.assertEqual(node_origin(self.service.config.pexip), {
            'scheme': 'https', 'host': 'node.invalid', 'port': 8443, 'path': '/api'})

    def test_restart_cannot_reuse_participant_id_on_a_replacement_pexip_node(self):
        sid = self.orch.connect_now([], 'class@example.org', background=False,
            external_sites=[{'site': 'College', 'destination': 'college@example.org'}])
        self.reload()
        restored = restart_orchestrator(self.orch)
        restored.restore_sessions()
        with patch.object(self.new, 'get_participant', side_effect=AssertionError('replacement node must not be queried')):
            failures = restored.teardown(sid)
        self.assertTrue(any('Pexip origin changed' in error for _name, error in failures))
        self.assertEqual(self.new.participant_disconnects, [])
        self.assertEqual(self.new.conference_disconnects, [])

    def test_owned_zoom_cleanup_rejects_wrong_host_and_numeric_prefix(self):
        destination = '81234567890.123456@zoomcrc.com'
        for remote in ('81234567890@wrong.invalid', '812345678901@zoomcrc.com'):
            with self.subTest(remote=remote):
                sid = self.orch.connect_now([self.room], destination,
                    destination_kind='external', dial_direction='codec', background=False)
                self.assertIsNotNone(self.orch.session(sid))
                self.codec.calls[self.room] = [('1', remote, 'Connected')]
                self.assertEqual(self.orch.teardown(sid), [])
                self.assertEqual(self.codec.disconnected, [])
        self.assertIsNotNone(self.orch._matching_call(
            {'calls': [{'remote': 'sips:81234567890@us.zoomcrc.com:5061;transport=tls'}]}, destination))
        self.assertIsNone(self.orch._matching_call(
            {'calls': [{'remote': 'bad@wrong.invalid'}]}, 'bad@zoomcrc.com'))
        self.assertIsNone(self.orch._matching_call(
            {'calls': [{'remote': 'sips:bad@wrong.invalid'}]}, 'sips:bad@zoomcrc.com;transport=tls'))
        for suffix in ('?x=1', '#fragment', '/path', '.'):
            self.assertIsNone(self.orch._matching_call(
                {'calls': [{'remote': '81234567890@wrong.invalid'}]}, '81234567890@zoomcrc.com' + suffix))
        self.assertIsNone(self.orch._matching_call(
            {'calls': [{'remote': '81234567890@wrong.invalid'}]}, '81234567890@bad..zoomcrc.com'))

    def test_renamed_same_endpoint_cannot_admit_during_old_hangup_dispatch(self):
        codec = EndpointCodec()
        self.orch.codec = codec
        sid = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec', background=False)
        self.edit(lambda raw: raw['devices'][0].update(name='Renamed room'))
        self.service.reload_config()
        entered, release = threading.Event(), threading.Event()
        original = codec.disconnect_call
        results = []

        def disconnect(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original(*args, **kwargs)

        with patch.object(codec, 'disconnect_call', side_effect=disconnect):
            worker = threading.Thread(target=lambda: results.append(self.orch.teardown(sid)))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(ValueError, 'cleanup is in progress'):
                    self.orch.connect_now(['Renamed room'], 'different@example.org', background=False)
                self.assertEqual(len(codec.dialed), 1)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results, [[]])
        newer = self.orch.connect_now(['Renamed room'], 'different@example.org', background=False)
        self.assertEqual(self.orch.session_state(newer), 'active')
        self.assertEqual(len(codec.disconnected), 1)
        self.assertEqual(self.orch._room_commands, {})
        self.assertEqual(self.orch._owner_commands, {})

    def test_renamed_endpoint_dial_waits_for_the_previous_endpoint_command(self):
        codec = EndpointCodec()
        self.orch.codec = codec
        entered, release, contended, new_dial = (threading.Event() for _ in range(4))
        lock = threading.Lock()

        class ObservedLock:
            def acquire(self, blocking=True):
                if lock.acquire(blocking=False):
                    return True
                contended.set()
                return lock.acquire(blocking=blocking)

            def release(self):
                lock.release()

        identity = endpoint(device_origin(self.service.config.devices[0]))
        original = codec.dial

        def dial(device, *args, **kwargs):
            result = original(device, *args, **kwargs)
            if device.name == self.room:
                entered.set()
                self.assertTrue(release.wait(5))
            else:
                new_dial.set()
            return result

        with patch.object(codec, 'dial', side_effect=dial):
            old = self.orch.connect_now([self.room], 'class@example.org', dial_direction='codec')
            try:
                self.assertTrue(entered.wait(5))
                lock = self.orch._room_commands[identity]
                self.orch._room_commands[identity] = ObservedLock()
                self.assertEqual(self.orch.teardown(old), [])
                self.edit(lambda raw: raw['devices'][0].update(name='Renamed room'))
                self.service.reload_config()
                newer = self.orch.connect_now(['Renamed room'], 'different@example.org', dial_direction='codec')
                self.assertTrue(contended.wait(5), 'renamed worker never contended for the physical endpoint')
                self.assertFalse(new_dial.is_set())
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        self.assertTrue(new_dial.is_set())
        self.assertEqual(self.orch.session_state(newer), 'active')
        self.assertEqual(codec.disconnected, [])
        self.assertEqual(self.orch.teardown(old), [])
        self.assertEqual(codec.disconnected, [])

    def test_multi_endpoint_commands_order_by_endpoint_even_when_names_invert(self):
        devices = self.service.config.devices
        identities = sorted(endpoint(device_origin(dev)) for dev in devices)
        first_acquired, release, contended = (threading.Event() for _ in range(3))
        attempts, errors = [], []
        mutex = threading.Lock()

        class ObservedLock:
            def acquire(self, blocking=True):
                name = threading.current_thread().name
                attempts.append(name)
                if mutex.acquire(blocking=False):
                    if name == 'old-names':
                        first_acquired.set()
                        if not release.wait(5):
                            mutex.release()
                            raise AssertionError('first endpoint was not released')
                    return True
                contended.set()
                return mutex.acquire(blocking=blocking)

            def release(self):
                mutex.release()

        self.orch._room_commands[identities[0]] = ObservedLock()

        def acquire_group(group):
            try:
                with self.orch._room_command_group(group):
                    pass
            except BaseException as exc:
                errors.append(exc)

        # Names sort in opposite physical orders across the two generations.
        old_names = [replace(devices[0], name='Z'), replace(devices[1], name='A')]
        new_names = [replace(devices[0], name='A'), replace(devices[1], name='Z')]
        old = threading.Thread(target=acquire_group, args=(old_names,), name='old-names')
        new = threading.Thread(target=acquire_group, args=(new_names,), name='new-names')
        old.start()
        try:
            self.assertTrue(first_acquired.wait(5))
            new.start()
            self.assertTrue(contended.wait(5), 'both groups must contend on the first physical endpoint')
            # The second group has not acquired the other endpoint while
            # waiting; otherwise an inverted name order could form ABBA.
            self.assertNotIn(identities[1], self.orch._room_commands)
        finally:
            release.set()
            old.join(5)
            if new.ident is not None:
                new.join(5)
        self.assertFalse(old.is_alive())
        self.assertFalse(new.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(attempts, ['old-names', 'new-names'])
        self.assertEqual(self.orch._room_commands, {})
