"""Poller: worker pool, staggered launches, conditional single retry."""

import contextlib
import random
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

from .codec import CodecClient
from .config import DeviceConfig, SentinelConfig
from .constants import CONNECT_TIMEOUT_SEC, STATUS_DOWN
from .periodic import PeriodicThread
from .status import PollResult

MAX_CONCURRENT_POLLS = 4
POLL_STAGGER_SEC = 0.1            # 100ms between task launches within a cycle


class Poller(PeriodicThread):
    """Polls the fleet each cycle with MAX_CONCURRENT_POLLS workers,
    launching POLL_STAGGER_SEC apart so traffic never bursts.

    Each worker runs the whole per-device pipeline through process_fn;
    nothing is handed back.
    """

    label = "Poller"
    log_lifecycle = False

    def __init__(self, config: SentinelConfig, client: CodecClient,
                 process_fn, get_prev_status_fn, log_fn, on_cycle_end=None):
        super().__init__("SentinelPoller", self._until_next_cycle)
        self.config = config
        self.client = client
        self.log = log_fn
        self.process_fn = process_fn                    # (PollResult) -> None; runs on worker thread
        self.get_prev_status_fn = get_prev_status_fn     # (device_name) -> status str
        # Called once per completed cycle, on the poller thread.
        self.on_cycle_end = on_cycle_end                 # (device_count) -> None
        self._executor = None
        self._last_thread = None
        self._cycle_start = time.monotonic()

    @property
    def thread(self):
        """The loop's thread; stop() leaves it in place for callers to join."""
        return self._thread or self._last_thread

    @thread.setter
    def thread(self, value):
        self._thread = value

    def stop(self, timeout=5):
        """Signal the loop and wait for it to finish, so a caller can close
        the DB afterwards. Completes within one wave of connect timeouts."""
        thread = self._thread
        stopped = super().stop(timeout)
        if thread is not None:
            self._last_thread = thread
        return stopped

    @staticmethod
    def _tcp_check(ip, port, timeout):
        """(reachable, error): the OSError is kept because refused and timed
        out point at different faults. It carries no credentials."""
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return True, None
        except OSError as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def poll_one(self, device: DeviceConfig, prev_status: str) -> PollResult:
        """Poll one device: a TCP check, then a codec's status document."""
        if not device.monitor:
            # PAUSED is switched off, not failing: no error message.
            return PollResult(device=device, reachable=False)

        # Plain TCP connect, never ICMP. Retry once unless already DOWN.
        reachable, error = self._tcp_check(device.ip, device.port, CONNECT_TIMEOUT_SEC)
        if not reachable and prev_status != STATUS_DOWN:
            reachable, error = self._tcp_check(device.ip, device.port, CONNECT_TIMEOUT_SEC)

        if not reachable:
            return PollResult(device=device, reachable=False, error=error)

        if device.type != "codec":
            return PollResult(device=device, reachable=True, latency_ms=0)

        # Status fetch: try once, retry once on failure (max one retry).
        last_exc = None
        for attempt in range(2):
            try:
                xml_bytes, proto, latency_ms = self.client.fetch_status_xml(device)
                parsed = CodecClient.parse_status(xml_bytes)
                return PollResult(device=device, reachable=True, latency_ms=latency_ms, parsed=parsed)
            except HTTPError as e:
                if e.code in (401, 403):
                    return PollResult(device=device, reachable=True, auth_failed=True, error=str(e))
                last_exc = e
            except Exception as e:
                last_exc = e
            # brief pause before the single retry
            if attempt == 0:
                time.sleep(0.3)

        return PollResult(device=device, reachable=True, error=str(last_exc) if last_exc else "unknown error")

    def _run_one_task(self, device: DeviceConfig):
        """Entire per-device pipeline, run on a worker thread."""
        prev_status = self.get_prev_status_fn(device.name)
        result = self.poll_one(device, prev_status)
        self.process_fn(result)

    def _loop(self):
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_POLLS, thread_name_prefix="SentinelWorker"
        )
        try:
            super()._loop()
        finally:
            self._executor.shutdown(wait=True)

    def tick(self):
        """One cycle: launch every device POLL_STAGGER_SEC apart, wait for
        them all, then report the cycle."""
        self._cycle_start = time.monotonic()
        devices = list(self.config.devices)
        futures = []
        for device in devices:
            if self._stop_event.is_set():
                break
            futures.append((device.name,
                            self._executor.submit(self._run_one_task, device)))
            # Stagger launches; bail out fast if stopping.
            if self._stop_event.wait(POLL_STAGGER_SEC):
                break

        # Wait for this cycle's in-flight polls before ending it.
        for name, fut in futures:
            try:
                fut.result()
            except Exception as e:
                self.log(f"Poller: processing {name} failed ({e})")

        if self._stop_event.is_set():
            return

        if self.on_cycle_end is not None:
            # Bookkeeping must never stop the polling.
            with contextlib.suppress(Exception):
                self.on_cycle_end(len(devices))

    def _until_next_cycle(self):
        """poll_interval_sec with ±10% jitter, counted from the cycle's start."""
        base = self.config.poll_interval_sec
        target = max(1.0, base + base * random.uniform(-0.10, 0.10))
        return max(0.0, target - (time.monotonic() - self._cycle_start))
