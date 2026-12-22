"""First End and normal call admission must not cross command ownership."""

import threading
import unittest
from unittest.mock import patch

from fixtures import make_config, make_service
from helpers import CallListCodec, FakePexip, SignallingLock, fast_clock


class NormalEndOwnershipTests(unittest.TestCase):
    DEST = 'class@example.org'

    def setUp(self):
        self.service = make_service(make_config(sip=True, dial_direction='codec'))
        self.orch = self.service.orchestrator
        self.codec = CallListCodec()
        self.pexip = FakePexip()
        self.orch.codec, self.orch.pexip = self.codec, self.pexip
        self.orch.sleep, self.orch.monotonic = fast_clock()
        self.addCleanup(self.service.db.close)
        self.addCleanup(self.orch.join_workers)

    def worker(self, fn):
        results, errors = [], []
        done = threading.Event()

        def run():
            try:
                results.append(fn())
            except BaseException as exc:
                errors.append(exc)
            finally:
                done.set()
        thread = threading.Thread(target=run)
        thread.start()
        return thread, done, results, errors

    def test_old_end_queued_behind_recovery_cannot_end_new_pending_same_alias_owner(self):
        old = self.orch.connect_now(['Room A'], self.DEST, background=False)
        session = self.orch.session(old)
        blocked = threading.Event()
        session._recovery_lock = SignallingLock(threading.RLock(), blocked)
        dialed, release = threading.Event(), threading.Event()
        original = self.codec.dial

        def dial(*args, **kwargs):
            result = original(*args, **kwargs)
            dialed.set()
            self.assertTrue(release.wait(5))
            return result

        with patch.object(self.codec, 'dial', side_effect=dial):
            with session._recovery_lock:
                thread, done, results, errors = self.worker(lambda: self.orch.teardown(old))
                try:
                    self.assertTrue(blocked.wait(5), 'End never contended for recovery')
                    newer = self.orch.connect_now(['Room A'], self.DEST)
                    self.assertTrue(dialed.wait(5))
                    self.assertIsNone(self.orch.session(newer).legs[0].codec_call_id)
                except BaseException:
                    release.set()
                    raise
            try:
                self.assertTrue(done.wait(5))
                self.assertEqual(errors, [])
                self.assertTrue(results[0], 'unknown pending owner must keep cleanup unconfirmed')
                self.assertEqual(self.codec.disconnected, [])
                self.assertEqual(self.pexip.conference_disconnects, [])
            finally:
                release.set()
                thread.join(5)
                self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(self.orch.session_state(newer), 'active')
        self.assertEqual(self.orch.teardown(old), [])
        self.assertEqual(self.codec.disconnected, [])
        self.assertEqual(self.pexip.conference_disconnects, [])

    def test_new_owner_is_refused_during_exact_hangup_dispatch_then_can_retry(self):
        old = self.orch.connect_now(['Room A'], self.DEST, background=False)
        entered, release = threading.Event(), threading.Event()
        original = self.codec.disconnect_call

        def disconnect(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original(*args, **kwargs)

        with patch.object(self.codec, 'disconnect_call', side_effect=disconnect):
            thread, done, results, errors = self.worker(lambda: self.orch.teardown(old))
            try:
                self.assertTrue(entered.wait(5))
                before = self.service.db.calls.load_open_sessions()
                for rooms, destination in ((['Room A'], 'other@example.org'),
                                           (['Room B'], self.DEST)):
                    with self.assertRaisesRegex(ValueError, 'cleanup is in progress'):
                        self.orch.connect_now(rooms, destination)
                self.assertEqual(self.service.db.calls.load_open_sessions(), before)
                self.assertFalse(done.is_set())
            finally:
                release.set()
                thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(results, [[]])
        newer = self.orch.connect_now(['Room A'], self.DEST, background=False)
        self.assertEqual(self.orch.session_state(newer), 'active')
        self.assertEqual(self.codec.disconnected, [('Room A', '1')])
        self.assertEqual(self.pexip.conference_disconnects, ['class'])
        self.assertEqual(self.orch._owner_commands, {})
        self.assertEqual(self.orch._owner_users, {})

    def test_first_end_never_widens_a_failed_exact_hangup_to_disconnect_all(self):
        old = self.orch.connect_now(['Room A'], self.DEST, background=False)
        with patch.object(self.codec, 'disconnect_call', side_effect=OSError('synthetic failure')) as hangup:
            failures = self.orch.teardown(old)
        self.assertTrue(failures)
        self.assertEqual([call.args[1] for call in hangup.call_args_list], ['1'])
        self.assertEqual(self.service.db.calls.session_detail(old)['state'], 'disconnect_failed')

    def test_legacy_cleanup_with_only_destination_evidence_stays_unconfirmed(self):
        failures = self.orch.force_disconnect([], self.DEST, destination_kind='vmr')
        self.assertEqual(failures[0][0], 'destination')
        self.assertIn('no recorded owner', failures[0][1])
        self.assertEqual(self.pexip.conference_disconnects, [])
