"""Poller worker-pool behaviour (#177).

The poller had no test file at all — 26% coverage on the component the
whole product stands on. These tests pin the per-device pipeline
(poll_one: retry-once, the skip-retry-when-already-DOWN rule, the 401/403
auth short-circuit, the non-codec TCP-only path) and the cycle loop
(every device polled, the cycle-end hook fires, stop is prompt).

_tcp_check is patched at the class so no real sockets are opened, and
module-level time.sleep is patched where a test would otherwise pay the
real between-attempts pause.
"""

import threading
import unittest
from unittest import mock
from urllib.error import HTTPError

from sentinel.config import DeviceConfig
from sentinel.constants import STATUS_DOWN, STATUS_OK
from sentinel.poller import Poller
from sentinel.status import PollResult

from fixtures import make_config, make_service

IDLE_XML = b"""<Status>
  <SIP><Registration item="1"><Status>Registered</Status></Registration></SIP>
</Status>"""


class FakeClient:
    """Scriptable fetch_status_xml: a list of outcomes consumed per call —
    an Exception instance raises, anything else is returned as the body."""

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.calls = 0

    def fetch_status_xml(self, device):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else IDLE_XML
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, "https", 12


def make_device(**kw):
    defaults = dict(name="Room A", school="Brookside", ip="10.0.0.1")
    defaults.update(kw)
    return DeviceConfig(**defaults)


def make_poller(devices, client=None, process_fn=None, on_cycle_end=None,
                prev_status=STATUS_OK, log=None):
    config = make_config(devices=devices, poll_interval_sec=5)
    return Poller(config, client or FakeClient(),
                  process_fn or (lambda result: None),
                  lambda name: prev_status,
                  (log if log is not None else []).append,
                  on_cycle_end=on_cycle_end)


def http_error(code):
    return HTTPError("http://x", code, "denied", hdrs=None, fp=None)


class PollOneTests(unittest.TestCase):
    def test_wrong_root_status_is_retried_then_reported_unavailable(self):
        device = make_device()
        client = FakeClient([b"<html/>", b"<Configuration/>"])
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)), \
                mock.patch("sentinel.poller.time.sleep"):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertIsNone(result.parsed)
        self.assertEqual(client.calls, 2)
        self.assertIn("Status document", result.error)

    def test_unmonitored_device_is_never_contacted(self):
        device = make_device(monitor=False)
        poller = make_poller([device])
        with mock.patch.object(Poller, "_tcp_check") as tcp:
            result = poller.poll_one(device, STATUS_OK)
        self.assertFalse(result.reachable)
        tcp.assert_not_called()

    def test_tcp_failure_retries_once_when_device_was_up(self):
        device = make_device()
        poller = make_poller([device])
        with mock.patch.object(Poller, "_tcp_check",
                               side_effect=[(False, None), (False, None)]) as tcp:
            result = poller.poll_one(device, STATUS_OK)
        self.assertFalse(result.reachable)
        self.assertEqual(tcp.call_count, 2)

    def test_tcp_retry_is_skipped_for_a_device_already_down(self):
        # A known-down unit must not have its connect timeout doubled every
        # cycle (spec change 2c).
        device = make_device()
        poller = make_poller([device])
        with mock.patch.object(Poller, "_tcp_check",
                               side_effect=[(False, None)]) as tcp:
            result = poller.poll_one(device, STATUS_DOWN)
        self.assertFalse(result.reachable)
        self.assertEqual(tcp.call_count, 1)

    def test_tcp_retry_can_rescue_a_blip(self):
        device = make_device()
        client = FakeClient()
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check",
                               side_effect=[(False, None), (True, None)]):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertIsNotNone(result.parsed)

    def test_generic_device_stops_at_reachability(self):
        device = make_device(type="generic")
        client = FakeClient()
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertEqual(result.latency_ms, 0)
        self.assertEqual(client.calls, 0)

    def test_auth_failure_short_circuits_without_a_retry(self):
        device = make_device()
        client = FakeClient([http_error(401)])
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertTrue(result.auth_failed)
        self.assertEqual(client.calls, 1)

    def test_status_fetch_retries_once_and_succeeds(self):
        device = make_device()
        client = FakeClient([RuntimeError("first try flaked"), IDLE_XML])
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)), \
                mock.patch("sentinel.poller.time.sleep"):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertIsNotNone(result.parsed)
        self.assertEqual(client.calls, 2)

    def test_status_fetch_gives_up_after_the_single_retry(self):
        device = make_device()
        client = FakeClient([RuntimeError("one"), RuntimeError("two"),
                             IDLE_XML])
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)), \
                mock.patch("sentinel.poller.time.sleep"):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertIsNone(result.parsed)
        self.assertEqual(result.error, "two")
        self.assertEqual(client.calls, 2)

    def test_a_500_is_retried_like_any_transport_error(self):
        device = make_device()
        client = FakeClient([http_error(500), IDLE_XML])
        poller = make_poller([device], client=client)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)), \
                mock.patch("sentinel.poller.time.sleep"):
            result = poller.poll_one(device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertFalse(result.auth_failed)
        self.assertIsNotNone(result.parsed)


class CycleLoopTests(unittest.TestCase):
    def test_one_cycle_polls_every_device_then_reports_the_cycle(self):
        devices = [make_device(name="Room A", ip="10.0.0.1"),
                   make_device(name="Room B", ip="10.0.0.2")]
        processed = []
        cycle_done = threading.Event()
        counts = []

        def on_cycle_end(device_count):
            counts.append(device_count)
            cycle_done.set()

        poller = make_poller(devices, process_fn=lambda r: processed.append(r),
                             on_cycle_end=on_cycle_end)
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            poller.start()
            self.assertTrue(cycle_done.wait(timeout=5),
                            "cycle never completed")
            poller.stop()
            poller.thread.join(timeout=5)

        self.assertFalse(poller.thread.is_alive())
        self.assertEqual(counts[0], 2)
        names = {r.device.name for r in processed}
        self.assertEqual(names, {"Room A", "Room B"})
        self.assertTrue(all(isinstance(r, PollResult) for r in processed))

    def test_a_device_whose_processing_raises_is_reported_and_the_cycle_ends(self):
        devices = [make_device(name="Room A", ip="10.0.0.1"),
                   make_device(name="Room B", ip="10.0.0.2")]
        processed, log = [], []
        cycle_done = threading.Event()

        def process(result):
            if result.device.name == "Room A":
                raise RuntimeError("store unavailable")
            processed.append(result.device.name)

        poller = make_poller(devices, process_fn=process, log=log,
                             on_cycle_end=lambda count: cycle_done.set())
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            poller.start()
            self.assertTrue(cycle_done.wait(timeout=5),
                            "cycle never completed")
            poller.stop()
            poller.thread.join(timeout=5)
        self.assertEqual(processed, ["Room B"])
        self.assertEqual(len(log), 1)

    def test_a_cycle_end_hook_that_raises_does_not_kill_the_loop(self):
        device = make_device()
        cycles = []
        done = threading.Event()

        def on_cycle_end(count):
            cycles.append(count)
            if len(cycles) >= 2:
                done.set()
            raise RuntimeError("bookkeeping exploded")

        # Interval floor is 1s in the loop (max(1.0, ...)), so two cycles
        # complete comfortably inside the join budget.
        poller = make_poller([device], on_cycle_end=on_cycle_end)
        poller.config.poll_interval_sec = 1
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            poller.start()
            self.assertTrue(done.wait(timeout=10),
                            "loop died after the hook raised")
            poller.stop()
            poller.thread.join(timeout=5)
        self.assertGreaterEqual(len(cycles), 2)

    def test_stop_joins_the_loop_thread(self):
        # #171: stop() used to only set the event, so a caller that stopped
        # the service and then closed the database raced its own poller.
        poller = make_poller([make_device()])
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            poller.start()
            poller.stop()
        self.assertFalse(poller.thread.is_alive())

    def test_start_is_idempotent_while_running(self):
        poller = make_poller([make_device()])
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            poller.start()
            first = poller.thread
            poller.start()
            self.assertIs(poller.thread, first)
            poller.stop()
            poller.thread.join(timeout=5)


class TcpCheckErrorDetailTests(unittest.TestCase):
    """_tcp_check returns the OSError's diagnosis, poll_one attaches it to
    the unreachable PollResult (#282). A DOWN device used to sit on the
    dashboard with error:null; refused vs timed out answers most of what a
    site visit was needed to establish."""

    def setUp(self):
        self.device = make_device()
        self.poller = make_poller([self.device])

    def _poll(self, **kw):
        exc = kw.pop("exception")
        with mock.patch("sentinel.poller.socket.create_connection",
                        side_effect=exc):
            return self.poller.poll_one(self.device, kw.pop("prev_status",
                                                             STATUS_OK))

    def test_timeout_is_recorded_with_its_class_name(self):
        result = self._poll(exception=TimeoutError("timed out"))
        self.assertFalse(result.reachable)
        self.assertEqual(result.error, "TimeoutError: timed out")

    def test_connection_refused_records_class_name_and_errno_text(self):
        # The case that earns the feature: refused means something is
        # answering at that address, which separates a wrong IP from dead
        # hardware.
        result = self._poll(
            exception=ConnectionRefusedError(61, "Connection refused"))
        self.assertFalse(result.reachable)
        self.assertEqual(result.error,
                         "ConnectionRefusedError: [Errno 61] Connection refused")

    def test_paused_device_is_unreachable_with_no_error(self):
        # monitor:False is switched off, not failing — a message here would
        # make paused rooms look broken.
        device = make_device(monitor=False)
        result = self.poller.poll_one(device, STATUS_OK)
        self.assertFalse(result.reachable)
        self.assertIsNone(result.error)

    def test_retry_records_the_second_exception(self):
        # The first failure triggers the retry; the second is the one the
        # device actually ends the cycle with.
        with mock.patch("sentinel.poller.socket.create_connection",
                        side_effect=[TimeoutError("first"),
                                     ConnectionRefusedError(61, "second")]):
            result = self.poller.poll_one(self.device, STATUS_OK)
        self.assertFalse(result.reachable)
        self.assertEqual(result.error,
                         "ConnectionRefusedError: [Errno 61] second")

    def test_reachable_device_has_no_error(self):
        with mock.patch.object(Poller, "_tcp_check", return_value=(True, None)):
            result = self.poller.poll_one(self.device, STATUS_OK)
        self.assertTrue(result.reachable)
        self.assertIsNone(result.error)

    def test_error_reaches_the_device_row_through_process_result(self):
        # Locks in the plumbing at service.process_result ("error":
        # result.error) that carries the message to /api/status, /api/device
        # and the Details popup.
        from pathlib import Path

        from sentinel.db import DB

        config = make_config(devices=[self.device])
        db = DB(Path(":memory:"))
        try:
            service = make_service(config, db)
            service.config.in_school_hours = lambda *a, **kw: True
            result = self.poller.poll_one(self.device, STATUS_OK)
            service.process_result(result)
            row = service.snapshot()["devices"][0]
            self.assertEqual(row["status"], STATUS_DOWN)
            self.assertEqual(row["error"], result.error)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
