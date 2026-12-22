"""PeriodicThread: the start/stop/wake lifecycle the long-lived loops share."""

import threading


class PeriodicThread:
    """A daemon thread that calls tick() every `interval` seconds (a number,
    or a callable read after each pass) until stop().

    start() and stop() share a lock, and a stop that times out keeps the
    handle with the stop event set, so a restart never runs a second loop
    beside a stuck one. wake() runs the next pass now. Subclasses provide
    tick() and self.log; `label` names them in the log.
    """

    label = ""
    log_lifecycle = True     # False: only loop errors reach the log

    def __init__(self, name, interval):
        self.thread_name = name
        self.interval = interval
        self._stop_event = threading.Event()
        # Ends the wait between passes early; stop() sets it too.
        self._wake_event = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._thread = None
        self._restart_requested = False

    def start(self):
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                if self._stop_event.is_set():
                    self._restart_requested = True
                return False
            self._start_locked()
            return True

    def _start_locked(self):
        previous = self._thread
        self._stop_event.clear()
        self._wake_event.clear()
        thread = threading.Thread(target=self._run, daemon=True,
                                  name=self.thread_name)
        self._thread = thread
        try:
            thread.start()
        except BaseException:
            self._thread = previous
            self._stop_event.set()
            raise
        self._restart_requested = False
        self._note(f"started{self.start_note()}.")

    def _run(self):
        try:
            self._loop()
        finally:
            # Subclass finally blocks (including worker-pool shutdown) have
            # finished before the replacement may enter its loop.
            with self._lifecycle_lock:
                if self._restart_requested:
                    try:
                        self._start_locked()
                    except Exception as exc:
                        self.log(f"{self.label} deferred restart failed: {exc}")

    def start_note(self):
        """Extra words for the "started" log line."""
        return ""

    def stop(self, timeout=2):
        """Request a stop; return whether the loop exited within `timeout`.
        If not, the handle and the stop event are kept."""
        with self._lifecycle_lock:
            self._restart_requested = False
            thread = self._thread
            if thread is None:
                return True
            self._stop_event.set()
            self._wake_event.set()
        # A loop may need this lock to complete its final cleanup. Joining
        # while holding it would turn every stop into a timeout.
        if thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lifecycle_lock:
            if thread.is_alive():
                self._note(f"did not stop within {timeout:g}s; it remains "
                           "alive and restart is deferred.")
                return False
            if self._thread is thread:
                self._thread = None
            elif self._thread is not None and self._thread.is_alive():
                # A later start requested a replacement while we joined.
                return False
            self._note("stopped.")
            return True

    def is_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def wake(self):
        """Run the next pass now rather than at the end of the interval."""
        self._wake_event.set()

    def _note(self, message):
        if self.log_lifecycle:
            self.log(f"{self.label} {message}")

    def _loop(self):
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as e:
                self.log(f"{self.label} loop error: {e}")
            interval = self.interval
            self._wake_event.wait(interval() if callable(interval) else interval)
            self._wake_event.clear()
