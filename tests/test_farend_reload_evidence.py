"""Reload must retire Zoom evidence, even while an old roster read is in flight."""

import threading
from dataclasses import replace
from unittest.mock import patch

from helpers import FakeAlerter
from sentinel.farend import FarEndMonitor, TITLES, WAITING_ROOM
from test_config_reload import ReloadTestCase
from test_farend import (FarEndTestCase, ROOM_A, T0, FakeOrchestrator, FakeZoom,
                         sip)


class FarEndEvidenceTests(FarEndTestCase):
    def test_disabled_readers_hide_success_and_warnings_without_another_tick(self):
        for status in ('in_meeting', 'in_waiting_room'):
            with self.subTest(status=status):
                self.config.far_end = replace(self.config.far_end, enabled=True)
                self.direct_session(ROOM_A)
                self.fake.live(sip(status=status, sip_uri=ROOM_A.sip_uri))
                self.tick(2)
                self.assertTrue(self.monitor.findings(1, ROOM_A.name))
                self.config.far_end = replace(self.config.far_end, enabled=False)
                self.assertEqual(self.monitor.findings(1, ROOM_A.name), [])
                self.orch._sessions.clear()
                self.assertEqual(self.monitor.room_findings(), {})
                self.monitor.invalidate_evidence()


class ReloadFarEndEvidenceTests(ReloadTestCase):
    def setUp(self):
        super().setUp()
        self.edit(lambda raw: raw.update(
            zoom={'account_id': 'fake', 'client_id': 'fake', 'client_secret': 'fake'},
            far_end={'enabled': True, 'first_check_sec': 0, 'alert_after_min': 1}))
        self.service.reload_config()
        self.fake = FakeZoom()
        self.alerter = FakeAlerter()
        self.orch = FakeOrchestrator()
        self.monitor = FarEndMonitor(
            self.orch, self.service.config, self.alerter, lambda _: None,
            client_factory=lambda _: self.fake)
        self.service.far_end_monitor = self.monitor
        # Reuse the real Session/Leg fixture with this service's room identity.
        self.room = self.service.config.devices[0]
        FarEndTestCase.direct_session(self, self.room)
        self.fake.live(sip(status='in_waiting_room', sip_uri=self.room.sip_uri))

    def test_reload_retires_warning_and_reenable_requires_new_evidence(self):
        with patch.object(self.monitor, 'monotonic', return_value=0):
            self.monitor.tick(T0)
        with patch.object(self.monitor, 'monotonic', return_value=120):
            self.monitor.tick(T0)
        self.assertIn(TITLES[WAITING_ROOM], self.alerter.titles())
        self.edit(lambda raw: raw['far_end'].update(enabled=False))
        self.service.reload_config()
        self.assertEqual(self.monitor.room_findings(), {})
        self.assertEqual(self.monitor.status()['legs_watched'], 0)
        self.assertTrue(any('disabled or reconfigured' in row['why']
                            for row in self.alerter.resolved))
        self.edit(lambda raw: raw['far_end'].update(enabled=True))
        self.service.reload_config()
        self.assertEqual(self.monitor.findings(1, self.room.name), [])
        self.monitor.tick(T0)
        self.assertTrue(self.monitor.findings(1, self.room.name))

    def test_old_roster_cannot_publish_after_disable_then_reenable(self):
        entered, release = threading.Event(), threading.Event()
        original = self.fake.live_sip_participants
        errors = []

        def blocked(meeting):
            entered.set()
            if not release.wait(5):
                raise AssertionError('roster was not released')
            return original(meeting)

        def tick():
            try:
                self.monitor.tick(T0)
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.fake, 'live_sip_participants', side_effect=blocked):
            worker = threading.Thread(target=tick)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.edit(lambda raw: raw['far_end'].update(enabled=False))
                self.service.reload_config()
                self.edit(lambda raw: raw['far_end'].update(enabled=True))
                self.service.reload_config()
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.monitor.findings(1, self.room.name), [])
        self.assertEqual(self.alerter.raised, [])
        self.monitor.tick(T0)
        self.assertTrue(self.monitor.findings(1, self.room.name))
