"""Deterministic reload/pause, poll publication and cache generation regressions."""

import json
import threading
from dataclasses import asdict
from unittest.mock import Mock, patch

from sentinel.config import load_config
from sentinel.status import PollResult
from sentinel.web import create_app
from test_config_reload import ReloadTestCase
from helpers import authenticated_client, make_test_web_config


class SignallingLock:
    """Report an acquire that actually contends with the existing owner."""

    def __init__(self, lock):
        self.lock = lock
        self.blocked = threading.Event()

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.blocked.set()
            self.lock.acquire()
        return self

    def __exit__(self, *_exc):
        self.lock.release()


class RuntimeRaceTests(ReloadTestCase):
    def worker(self, fn):
        errors = []
        done = threading.Event()

        def run():
            try:
                fn()
            except BaseException as exc:
                errors.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(lambda: thread.join(5))
        return thread, done, errors

    def test_reload_cannot_read_before_previous_writer_finishes(self):
        read = threading.Event()
        original = load_config
        writer = SignallingLock(self.service._config_write_lock)

        def load(path):
            read.set()
            return original(path)

        with patch.object(self.service, '_config_write_lock', writer), \
                patch('sentinel.config_reload.load_config', side_effect=load):
            with self.service._config_write_lock:
                thread, done, errors = self.worker(self.service.reload_config)
                self.assertTrue(writer.blocked.wait(5), 'reload never reached the writer lock')
                self.assertFalse(read.is_set(), 'reload read outside the writer lock')
                self.service.set_device_monitor('WDV Room 1', False)
            self.assertTrue(done.wait(5))
            thread.join()
        self.assertEqual(errors, [])
        self.assertFalse(self.service.config.devices[1].monitor)
        self.assertFalse(json.loads(self.path.read_text())['devices'][1]['monitor'])

    def test_pause_lookup_waits_for_reload_then_uses_replacement_device(self):
        loaded, release = threading.Event(), threading.Event()
        original = load_config
        writer = SignallingLock(self.service._config_write_lock)
        self.edit(lambda raw: raw['devices'][1].update(password='replacement-secret'))

        def load(path):
            cfg = original(path)
            loaded.set()
            self.assertTrue(release.wait(5))
            return cfg

        with patch.object(self.service, '_config_write_lock', writer), \
                patch('sentinel.config_reload.load_config', side_effect=load):
            reload_thread, reload_done, reload_errors = self.worker(self.service.reload_config)
            self.assertTrue(loaded.wait(5))
            pause_thread, pause_done, pause_errors = self.worker(
                lambda: self.service.set_device_monitor('WDV Room 1', False))
            self.assertTrue(writer.blocked.wait(5), 'pause never reached the writer lock')
            self.assertFalse(pause_done.is_set())
            release.set()
            self.assertTrue(reload_done.wait(5))
            self.assertTrue(pause_done.wait(5))
            reload_thread.join()
            pause_thread.join()
        self.assertEqual(reload_errors + pause_errors, [])
        self.assertFalse(self.service.config.devices[1].monitor)
        self.assertEqual(self.service.config.devices[1].password, 'replacement-secret')
        self.assertFalse(self.service.snapshot()['devices'][1]['monitor'])

    def test_reload_cannot_remove_engine_state_between_apply_and_publish(self):
        applied, release = threading.Event(), threading.Event()
        original = self.service.engine.apply
        dev = self.service.config.devices[1]
        pipeline = SignallingLock(self.service._pipeline_lock)

        def apply(*args):
            result = original(*args)
            applied.set()
            self.assertTrue(release.wait(5))
            return result

        with patch.object(self.service, '_pipeline_lock', pipeline), \
                patch.object(self.service.engine, 'apply', side_effect=apply):
            poll, poll_done, poll_errors = self.worker(
                lambda: self.service.process_result(PollResult(dev, reachable=False)))
            self.assertTrue(applied.wait(5))
            self.edit(lambda raw: raw.update(devices=raw['devices'][:1]))
            reload, reload_done, reload_errors = self.worker(self.service.reload_config)
            self.assertTrue(pipeline.blocked.wait(5), 'reload never reached the pipeline lock')
            self.assertFalse(reload_done.is_set())
            release.set()
            self.assertTrue(poll_done.wait(5))
            self.assertTrue(reload_done.wait(5))
            poll.join()
            reload.join()
        self.assertEqual(poll_errors + reload_errors, [])
        self.assertNotIn(dev.name, self.service.engine.states)
        self.assertNotIn(dev.name, self.service.fleet_snapshot())
        self.assertEqual(self.service.db.alerts.active_alerts_for_device(dev.name), [])

    def test_pause_discards_old_poll_before_history_or_alert_writes(self):
        dev = self.service.config.devices[0]
        self.service.set_device_monitor(dev.name, False)
        with patch.object(self.service.engine, 'apply') as apply:
            self.service.process_result(PollResult(dev, reachable=False))
        apply.assert_not_called()
        self.assertEqual(self.service.db.conn.execute('SELECT COUNT(*) FROM polls').fetchone()[0], 0)
        self.assertEqual(self.service.db.alerts.active_alerts_for_device(dev.name), [])

    def test_unchanged_device_keeps_inflight_result_on_unrelated_reload(self):
        dev = self.service.config.devices[0]
        self.edit(lambda raw: raw.update(poll_interval_sec=90))
        self.service.reload_config()
        self.service.process_result(PollResult(dev, reachable=True, parsed={'calls': []}))
        self.assertEqual(self.service.fleet_snapshot()[dev.name]['status'], 'OK')

    def test_old_registration_response_cannot_repopulate_new_node_cache(self):
        entered, release = threading.Event(), threading.Event()
        old = Mock()

        def aliases():
            entered.set()
            self.assertTrue(release.wait(5))
            return {'old-node-alias'}

        old.live_registered_aliases.side_effect = aliases
        self.service.orchestrator.pexip = old
        worker, done, errors = self.worker(self.service._refresh_registered_aliases)
        self.assertTrue(entered.wait(5))
        self.edit(lambda raw: raw.update(pexip={'address': 'https://new-node.invalid'}))
        self.service.reload_config()
        release.set()
        self.assertTrue(done.wait(5))
        worker.join()
        self.assertEqual(errors, [])
        self.assertIsNone(self.service.registered_aliases)
        self.assertIsNone(self.service._registered_aliases_at)

    def test_detached_snapshot_nested_data_and_config_are_not_live_references(self):
        name = self.service.config.devices[0].name
        self.service._latest[name]['call_info'] = {'calls': [{'call_id': '1'}]}
        fleet = self.service.fleet_snapshot()
        runtime = self.service.runtime_snapshot()
        fleet[name]['call_info']['calls'][0]['call_id'] = 'changed'
        runtime.config.devices[0].password = 'changed'
        runtime.fleet[name]['call_info']['calls'].clear()
        self.assertEqual(self.service.fleet_snapshot()[name]['call_info']['calls'], [{'call_id': '1'}])
        self.assertEqual(self.service.config.devices[0].password, 'old-pw')
        self.service.set_device_monitor(name, False)
        self.assertTrue(runtime.config.devices[0].monitor)
        self.assertGreater(self.service.runtime_snapshot().generation, runtime.generation)

    def test_config_client_snapshot_is_published_only_after_client_construction(self):
        entered, release = threading.Event(), threading.Event()
        before = self.service.runtime_snapshot()
        new_client = Mock()

        def construct(config):
            entered.set()
            self.assertTrue(release.wait(5))
            new_client.address = config.address
            return new_client

        self.edit(lambda raw: raw.update(pexip={'address': 'https://new-node.invalid'}, poll_interval_sec=90))
        with patch('sentinel.pexip.PexipClient', side_effect=construct):
            worker, done, errors = self.worker(self.service.reload_config)
            self.assertTrue(entered.wait(5))
            waiting = self.service.runtime_snapshot()
            self.assertEqual(waiting.generation, before.generation)
            self.assertEqual(waiting.config.poll_interval_sec, 60)
            self.assertIsNone(waiting.pexip)
            release.set()
            self.assertTrue(done.wait(5))
            worker.join()
        self.assertEqual(errors, [])
        after = self.service.runtime_snapshot()
        self.assertEqual(after.config.poll_interval_sec, 90)
        self.assertEqual(after.config.pexip.address, after.pexip.address)

    def test_baseline_reads_are_cached_until_reload_and_protocol_cache_invalidates(self):
        dev = self.service.config.devices[0]
        self.service._baseline_sip.clear()
        with patch('sentinel.service.read_snapshot_sip', return_value='baseline@example.org') as read:
            for _ in range(2):
                self.service.process_result(PollResult(dev, reachable=True, parsed={'calls': []}))
            self.assertEqual(read.call_count, 1)
            self.service.client._protocol_cache[dev.ip] = 'http'
            self.edit(lambda raw: raw['devices'][0].update(password='new-pw'))
            self.service.reload_config()
            self.service.process_result(PollResult(self.service.config.devices[0], reachable=True, parsed={'calls': []}))
            self.assertEqual(read.call_count, 2)
        self.assertEqual(self.service.client._protocol_cache, {})

    def test_reload_never_starts_unstarted_service_and_timezone_stays_effective(self):
        self.edit(lambda raw: raw.update(scheduling_enabled=False))
        self.service.reload_config()
        old_zone = self.service.config.timezone
        self.edit(lambda raw: raw.update(scheduling_enabled=True, timezone='America/Chicago'))
        with patch.object(self.service.scheduler_thread, 'start') as start:
            summary = self.service.reload_config()
        start.assert_not_called()
        self.assertEqual(summary['needs_restart'], ['timezone'])
        self.assertEqual(self.service.config.timezone, old_zone)
        self.assertEqual(str(self.service.scheduler_thread.tz), old_zone)
        self.assertEqual(load_config(self.path).timezone, 'America/Chicago')
        self.assertEqual(self.service.config_file_status()['needs_restart'], ['timezone'])

    def test_web_runtime_guards_auth_but_offline_service_can_reload(self):
        self.edit(lambda raw: raw.pop('web'))
        self.service.reload_config()
        self.assertEqual(self.service.config.web.api_token, '')
        self.edit(lambda raw: raw.update(web=asdict(make_test_web_config())))
        self.service.reload_config()
        app = create_app(self.service)
        previous = self.service.config.web.secret_key
        self.edit(lambda raw: raw['web'].update(secret_key='new-signer-value'))
        summary = self.service.reload_config()
        self.assertEqual(summary['needs_restart'], ['web.secret_key'])
        self.assertEqual(self.service.config.web.secret_key, previous)
        self.assertEqual(app.secret_key, previous)

    def test_daily_sweep_does_not_resume_a_replaced_room_from_an_old_ping(self):
        name = self.service.config.devices[0].name
        self.service.set_device_monitor(name, False)

        def ping(ip, port):
            self.edit(lambda raw: raw['devices'][0].update(ip='192.0.2.50'))
            self.service.reload_config()
            return True

        self.assertEqual(self.service.check_paused_devices(ping), [])
        self.assertFalse(self.service.config.devices[0].monitor)

    def test_job_queued_before_reload_refuses_before_any_network_work(self):
        app = create_app(self.service)
        client = authenticated_client(app, csrf_token="s3cret")
        controller = dict(asset_id='synthetic', school='School', room='Room',
                          model='test', ip=self.service.config.devices[0].ip)
        with patch.object(self.service.agent_jobs, 'start', return_value={'id': 'queued'}) as start:
            response = client.post('/api/agent/crestron/probe', json={'controllers': [controller]},
                                   headers={'X-CSRF-Token': 's3cret'})
        self.assertEqual(response.status_code, 202)
        self.edit(lambda raw: raw.update(poll_interval_sec=90))
        self.service.reload_config()
        with patch('sentinel.crestron.probe_controllers') as probe:
            with self.assertRaisesRegex(RuntimeError, 'Configuration changed'):
                start.call_args.args[1]()
        probe.assert_not_called()

    def test_old_transport_response_cannot_fill_replaced_protocol_cache(self):
        entered, release = threading.Event(), threading.Event()
        dev = self.service.config.devices[0]

        def fetch(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return b'<Status/>'

        with patch('sentinel.codec.socket.create_connection'), patch.object(
                self.service.client, '_request_once', side_effect=fetch):
            worker, done, errors = self.worker(lambda: self.service.client._request(dev, '/getxml'))
            self.assertTrue(entered.wait(5))
            self.service.client.invalidate_protocol_cache()
            release.set()
            self.assertTrue(done.wait(5))
            worker.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.service.client._protocol_cache, {})

    def test_delayed_vmr_sync_does_not_repopulate_reloaded_generation(self):
        runtime = self.service.runtime_snapshot()
        self.edit(lambda raw: raw.update(pexip={'address': 'https://new-node.invalid'}))
        self.service.reload_config()
        self.service._publish_vmr_aliases(runtime, {'old-node-vmr'})
        self.assertIsNone(self.service.known_vmr_aliases)

    def test_loop_start_failure_is_reported_and_noop_reload_can_retry(self):
        loops = [self.service.scheduler_thread, self.service.tutoring_monitor,
                 self.service.far_end_monitor, self.service.closings_watcher,
                 self.service.zoom_status_watcher]
        self.service._started = True
        self.addCleanup(setattr, self.service, '_started', False)
        mocks = [self.enterContext(patch.object(loop, 'start', return_value=True)) for loop in loops]
        mocks[0].side_effect = RuntimeError('synthetic thread creation failure')
        first = self.service.reload_config()
        self.assertTrue(any('Scheduler could not start' in warning for warning in first['warnings']))
        mocks[0].side_effect = None
        second = self.service.reload_config()
        self.assertFalse(any('could not start' in warning for warning in second['warnings']))
        self.assertEqual(mocks[0].call_count, 2)
