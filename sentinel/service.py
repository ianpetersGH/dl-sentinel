"""SentinelService: the headless runtime.

Poller workers run process_result() and write an in-memory snapshot that
the web layer reads.
"""

import threading
from copy import deepcopy
from dataclasses import dataclass, replace
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import board, config_reload
from .alerter import Alerter
from .codec import CodecClient
from .codec_config import read_snapshot_sip
from .config import (ConfigError, SentinelConfig, load_config,
                     persist_device_monitor)
from .constants import (
    CONFIG_PATH,
    CONNECT_TIMEOUT_SEC,
    DIAL_DIRECTION_PEXIP,
    DIAL_DIRECTIONS,
    REPORTS_DIR,
    SERVICE_EVENT_DEVICE,
    HEARTBEAT_POLLER,
    STATUS_DOT,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_PAUSED,
    STATUS_WARN,
)
from .timeutil import format_age
from .db import DB
from .health import service_health
from .jobs import JobManager
from .maintenance import MaintenanceThread
from .orchestrator import Orchestrator
from .poller import Poller
from .reports import get_room_scorecard
from .scheduler import SchedulerThread
from .stacked import STACKED_NOT_IN_CLASS, STACKED_SEVERITY
from .status import (PollResult, StatusEngine, describe_calls,
                     highest_actionable_diagnostic_level, live_calls)
from .timeutil import age_seconds as _age_seconds, get_zone, local_today, observation_order_key
from .farend import FarEndMonitor
from .codec_history import CodecHistory, NightlyConfigCheck
from .tutoring import TutoringMonitor, TutoringStore
from .closings import ClosingsStore, ClosingsWatcher
from .zoom_status import ZoomStatusWatcher

ROOM_PAGE_DAYS = 30               # matches the room scorecard window
REGISTRATION_REFRESH_SEC = 300
DOWNTIME_ALERT_SEC = 900          # gap between runs worth telling staff about
# The updater finishes its journal once this build passes the health check
# (upgrade.health_timeout_sec, at most 900 s), so the result is looked for
# this often and for this long after start-up (#558).
UPGRADE_RESULT_RETRY_SEC = 5
UPGRADE_RESULT_WAIT_SEC = 1800
# Settings key for the runtime override; it wins over the config file.
DIAL_DIRECTION_OVERRIDE_KEY = "dial_direction_override"

LOG_RING_SIZE = 500


@dataclass(frozen=True)
class RuntimeSnapshot:
    """One published generation. Data is detached; the client belongs to it."""
    generation: int
    config: SentinelConfig
    pexip: object
    fleet: dict
    known_vmr_aliases: object
    registered_aliases: object


class SentinelService:
    """Headless monitoring service.

    Poller workers call process_result() concurrently, one device each.
    Snapshot state (_latest, _log) is guarded by _state_lock; DB serializes
    itself. Web handlers only read.
    """

    def __init__(self, config: SentinelConfig = None,
                 config_path: Path = CONFIG_PATH, db: DB = None):
        self.config = config if config is not None else load_config(config_path)
        self.db = db if db is not None else DB()
        # The file's dial_direction. An API override is written onto config
        # in place so every reader sees one value; this is what clearing it
        # reverts to.
        self._file_dial_direction = self.config.dial_direction
        self._apply_dial_direction_override()

        # Log state first: restore_sessions() below logs.
        self._state_lock = threading.Lock()
        # Serialises device-monitor rewrites of the config file (and a
        # reload's swap of the device list); taken before _state_lock,
        # never while holding it.
        self._config_write_lock = threading.RLock()
        # A poll's DB/state/alert pipeline must finish before removing its state.
        # Order: lifecycle -> config writer -> pipeline -> state. Network calls
        # never hold the pipeline/state locks.
        self._pipeline_lock = threading.RLock()
        self._config_generation = 0
        self._web_runtime = False
        self._needs_restart = []
        self._baseline_sip = {}
        # Devices whose pause/resume toggle failed to reach disk; a reload
        # keeps their in-memory flag. See reload_config().
        self._monitor_unpersisted = set()
        self.config_loaded_at = datetime.now()
        self._latest = {}                       # device name -> snapshot dict
        # Rooms in more than one live call outside any class, noticed this
        # episode, with the calls last seen. Guarded by _state_lock.
        self._stacked_rooms = {}
        self._log = deque(maxlen=LOG_RING_SIZE)
        self.started_at = datetime.now(timezone.utc)
        self.started_monotonic = time.monotonic()
        self.last_outcome_monotonic = None
        self.last_outcome_at = None

        self.client = CodecClient()
        # Fleet jobs are serialized and process-local; the latest 20
        # completions are kept while this process lives.
        self.agent_jobs = JobManager(retention=20)
        self.engine = StatusEngine(self.config, self.db)
        self.alerter = Alerter(self.config, self.log, db=self.db)
        self.poller = Poller(self.config, self.client,
                             self.process_result, self._get_prev_status,
                             self.log, on_cycle_end=self._record_poll_cycle)

        pexip_client = None
        if self.config.pexip is not None:
            from .pexip import PexipClient
            pexip_client = PexipClient(self.config.pexip)
        # fleet_fn: the bell guard reads a codec before dialling it only when
        # the poller last saw it in a call.
        self._known_vmr_aliases = None
        self._registered_aliases = None
        self.orchestrator = Orchestrator(self.config, self.client, self.db,
                                         self.log, self.alerter, pexip_client=pexip_client,
                                         fleet_fn=self.fleet_snapshot,
                                         runtime_snapshot_fn=self.runtime_snapshot)
        from .fallback import RoomPairFallback
        self.fallback = RoomPairFallback(self)
        # Reclaim calls that outlived the previous process before the
        # scheduler ticks; its first monitor pass checks the restored legs.
        self.orchestrator.restore_sessions()
        # Filled only by an inline materialize pass (scheduler off); the
        # scheduler's cache wins. See known_vmr_aliases.
        self._known_vmr_aliases = None
        # Refreshed off the poller's cycle-end hook; None until Pexip has
        # answered once, which readiness reads as "do not check".
        self._registered_aliases = None
        self._registered_aliases_at = None
        self.scheduler_thread = SchedulerThread(
            self.db, self.orchestrator, self.log, self.alerter,
            config=self.config, timezone_name=self.config.timezone,
            # Lock-guarded readers for the pre-bell readiness check.
            fleet_fn=self.fleet_snapshot,
            registered_aliases_fn=lambda: self.registered_aliases,
            runtime_snapshot_fn=self.runtime_snapshot,
            publish_aliases_fn=self._publish_vmr_aliases,
            runtime_current_fn=self.runtime_is_current)
        # Codec config history (#537): read-only towards codecs. The
        # nightly pass runs from the maintenance thread as an agent job.
        self.codec_history = CodecHistory(self.db, self.config, self.log,
                                          alerter=self.alerter)
        self.codec_config_nightly = NightlyConfigCheck(
            self.codec_history, self.agent_jobs.start, self.db, self.log)
        # The school-closings watcher's tables (#535); made here because
        # the nightly maintenance pass prunes them.
        self.closings_store = ClosingsStore(self.db)
        # Backups and housekeeping run whether or not scheduling is enabled.
        self.maintenance_thread = MaintenanceThread(
            self.db, self.log, self.alerter, config=self.config,
            paused_check_fn=self.check_paused_devices,
            feedback_check_fn=self.check_feedback_health,
            reports_dir=REPORTS_DIR,
            config_check_fn=self.codec_config_nightly.tick,
            closings_store=self.closings_store,
            # A start reports a maintenance heartbeat within seconds; the
            # heavy daily work follows on the next pass.
            defer_first_pass=True)
        # The tutoring monitor: its own tables and thread, sharing the DB
        # and the log. Without Zoom credentials it makes no HTTP calls.
        self.tutoring_store = TutoringStore(self.db)
        self.tutoring_monitor = TutoringMonitor(
            self.tutoring_store, self.config, self.log)
        # The Zoom far-end check (#373): reads the orchestrator's live legs,
        # asks Zoom, and only badges and alerts. No credentials, no calls.
        self.far_end_monitor = FarEndMonitor(
            self.orchestrator, self.config, self.alerter, self.log)
        self.orchestrator.far_end = self.far_end_monitor
        # The school-closings watcher (#535), shadow only: its own tables
        # and thread; it reads the schedule and never writes it.
        self.closings_watcher = ClosingsWatcher(
            self.closings_store, self.config, self.alerter, self.log,
            self.db)
        # Zoom's public status feed (#570): info alerts only, off unless
        # the config has a zoom_status block.
        self.zoom_status_watcher = ZoomStatusWatcher(
            self.config, self.alerter, self.log, self.db)
        # Whether start() has run; a reload starts tutoring only if so.
        self._started = False
        self._stopping = False
        self._lifecycle_lock = threading.RLock()
        # Set by stop(): ends the wait for the last upgrade's result.
        self._upgrade_result_stop = threading.Event()
        self._report_downtime()

        # Pre-populate rows so the dashboard shows the whole fleet (as
        # "pending") before the first cycle completes.
        for dev in self.config.devices:
            self._latest[dev.name] = self._base_row(dev)

        self.log(f"Service initialized: {len(self.config.devices)} devices.")

    # -- lifecycle ----------------------------------------------------

    def start(self):
        with self._lifecycle_lock:
            try:
                return self._start()
            except BaseException:
                # A later producer can fail after polling already began.
                # Preserve the startup error, but close all admission and
                # drain every owner before allowing a subsequent attempt.
                self.log("Start failed; stopping partially started service.")
                self._stop()
                raise

    def _start(self):
        if self._started:
            return False
        if self._stopping and any(loop.is_alive() for loop in (
                self.scheduler_thread, self.maintenance_thread, self.tutoring_monitor,
                self.far_end_monitor, self.closings_watcher,
                self.zoom_status_watcher, self.poller)):
            self.log("Start deferred: a loop from the previous run is still stopping.")
            return False
        if not self.orchestrator.resume() or not self.agent_jobs.resume():
            self.orchestrator.begin_stop()
            self.agent_jobs.begin_stop()
            self.log("Start deferred: workers from the previous run are still stopping.")
            return False
        self._started = True
        self._stopping = False
        self.poller.start()
        if self.config.scheduling_enabled:
            self.scheduler_thread.start()
        else:
            self.log("Scheduler disabled by config (scheduling_enabled=false); "
                     "polling only.")
        try:
            self.codec_history.ensure_seeded()
        except Exception as e:
            self.log(f"Codec configs: could not load the shipped baselines ({e})")
        self.maintenance_thread.start()
        if self.config.tutoring.enabled:
            self.tutoring_monitor.start()
        if self.config.far_end.enabled:
            self.far_end_monitor.start()
        if self.config.closings.mode == "shadow":
            self.closings_watcher.start()
        if self.config.zoom_status.enabled:
            self.zoom_status_watcher.start()
        self._upgrade_result_stop.clear()
        if not self._announce_upgrade_result():
            threading.Thread(target=self._await_upgrade_result,
                             name="upgrade-result", daemon=True).start()
        self.log("Polling started (headless).")
        return True

    def _announce_upgrade_result(self):
        """Say how the last upgrade ended. True when that is settled, False
        when its journal is not final yet."""
        try:
            from .web.upgrade import announce_last_result
            return announce_last_result(self)
        except Exception as e:      # never let reporting stop the service
            self.log(f"Upgrade: could not read the last upgrade's result ({e})")
            return True

    def _await_upgrade_result(self):
        """After an upgrade or a rollback this build starts before the
        updater has written how it ended, so the result is not there to
        announce at start-up (#558). Look again until it is."""
        deadline = time.monotonic() + UPGRADE_RESULT_WAIT_SEC
        while not self._upgrade_result_stop.wait(UPGRADE_RESULT_RETRY_SEC):
            if self._announce_upgrade_result():
                return
            if time.monotonic() >= deadline:
                self.log("Upgrade: the last upgrade's journal is still not "
                         "final; its result was not announced.")
                return

    def stop(self):
        with self._lifecycle_lock:
            return self._stop()

    def _stop(self):
        self._started = False
        self._stopping = True
        self._upgrade_result_stop.set()
        # Reject web submissions and new ticks before draining their workers.
        self.orchestrator.begin_stop()
        self.agent_jobs.begin_stop()
        outcomes = []
        for owner in (self.scheduler_thread, self.maintenance_thread,
                      self.tutoring_monitor, self.far_end_monitor,
                      self.closings_watcher, self.zoom_status_watcher,
                      self.poller, self.orchestrator, self.agent_jobs):
            try:
                outcomes.append(owner.stop())
            except Exception as exc:
                # One broken producer must not leave all later owners
                # running, especially when unwinding a partial start.
                outcomes.append(False)
                self.log(f"Could not stop {type(owner).__name__}: {exc}")
        stopped = all(outcome is not False for outcome in outcomes)
        self.log("Polling and scheduler stopped." if stopped else
                 "Stop incomplete: a worker is still running; new work remains blocked.")
        return stopped

    def trigger_materialize(self):
        """Trigger an immediate materialization pass on the scheduler (or inline if scheduler inactive)."""
        if self.scheduler_thread is not None and self.scheduler_thread.is_alive():
            self.scheduler_thread.trigger_materialize()
        else:
            from .materialize import Materializer
            runtime = self.runtime_snapshot()
            mat = Materializer(self.db, log_fn=self.log,
                               timezone_name=runtime.config.timezone,
                               devices=runtime.config.devices)
            mat.run()
            aliases = mat.sync_vmrs(runtime.pexip, alert_fn=self.alerter.notify)
            with self._state_lock:
                if aliases is not None and runtime.pexip is self.orchestrator.pexip:
                    self._known_vmr_aliases = aliases

    def rematerialize_now(self):
        """Rebuild occurrences in this thread, then ask the scheduler for its
        usual pass (which also syncs VMRs).

        For changes that drop unfired rows, such as a district closure, so
        the calendar is not briefly empty. The pass is idempotent.
        """
        from .materialize import Materializer
        runtime = self.runtime_snapshot()
        Materializer(self.db, log_fn=self.log,
                     timezone_name=runtime.config.timezone,
                     devices=runtime.config.devices).run()
        self.trigger_materialize()

    def _refresh_registered_aliases(self):
        """Re-read which aliases Pexip holds a live registration for.

        Runs on the poller's cycle-end hook, rate-limited. Any failure keeps
        the previous answer, including None ("unknown, do not check").
        """
        with self._state_lock:
            client = self.orchestrator.pexip
            now = time.monotonic()
            if client is None or (self._registered_aliases_at is not None
                    and now - self._registered_aliases_at < REGISTRATION_REFRESH_SEC):
                return
        try:
            aliases = client.live_registered_aliases()
        except Exception as e:
            self.log(f"Could not refresh Pexip registrations: {e}")
            return
        with self._state_lock:
            if client is self.orchestrator.pexip:
                self._registered_aliases_at = now
                self._registered_aliases = set(aliases)

    @property
    def registered_aliases(self):
        """Aliases Pexip currently holds a live registration for, or None.
        None makes readiness skip the check rather than block every room."""
        with self._state_lock:
            return deepcopy(self._registered_aliases)

    @property
    def known_vmr_aliases(self):
        """Aliases Pexip is known to carry, or None if never established.
        None makes readiness assume the VMR exists."""
        sched = getattr(self, "scheduler_thread", None)
        if sched is not None and sched.known_vmr_aliases is not None:
            return sched.known_vmr_aliases
        return self._known_vmr_aliases

    def _record_poll_cycle(self, device_count):
        """Heartbeat for a completed poll cycle (runs on the poller thread)."""
        self.db.record_heartbeat(HEARTBEAT_POLLER,
                                 detail=f"{device_count} device(s) polled")
        self._refresh_registered_aliases()

    def _report_downtime(self):
        """At startup, report how long the service was gone, from the
        heartbeat rows."""
        beats = self.db.get_heartbeats()
        now = datetime.now(timezone.utc)
        observations = [(_age_seconds(b.get("ts"), now), b.get("ts"))
                        for b in beats.values()]
        known = [(age, ts) for age, ts in observations if age is not None]
        if not known:
            if observations:
                self.log("Previous heartbeat age is unknown (legacy, invalid or future "
                         "timestamp); no downtime duration inferred.")
            return
        gap, last = min(known)
        if gap < DOWNTIME_ALERT_SEC:
            return
        if len(known) != len(observations):
            self.log("Previous heartbeat age is partly unknown; "
                     "no downtime duration inferred.")
            return
        human = format_age(timedelta(seconds=gap))
        self.log(f"Service was not running for about {human} "
                 f"(last heartbeat {last}).")
        # Durable record of the gap, for reports.
        self.db.fleet.record_event(SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                                   "service_downtime", detail=f"gap_sec={gap:.0f}")
        self.alerter.notify(
            "Sentinel Was Down",
            f"DL Sentinel has restarted after about {human} with no heartbeat "
            f"(last seen {last}). Classes scheduled in that window did not "
            f"connect; check the class list for missed classes.")

    # -- pipeline (runs on Poller worker threads) ---------------------

    def process_result(self, result: PollResult):
        with self._pipeline_lock:
            current = next((d for d in self.config.devices
                            if d.name == result.device.name), None)
            # A removed/replaced/paused device must not write history, recreate
            # engine state, publish stale credentials/identity, or raise alerts.
            if current is not result.device:
                return
            self._process_result(result)

    def _process_result(self, result: PollResult):
        device = result.device
        new_status, warn_reason, call_info, transitioned, prev_status = \
            self.engine.apply(device, result)
        uptime_pct = self.db.fleet.uptime_pct(device.name, 24)
        last_change = self.engine.states[device.name].last_change
        now = datetime.now()

        row = self._base_row(device)
        row.update({
            "status": new_status,
            "warn_reason": warn_reason,
            "call_info": call_info,
            "uptime_pct": uptime_pct,
            "latency_ms": result.latency_ms,
            "error": result.error,
            "last_change": last_change.isoformat() if last_change else None,
            "last_poll": now.isoformat(),
            # Whether an alert is open: "quiet because healthy" versus
            # "quiet because acked".
            "alerted": bool(self.db.alerts.active_alerts_for_device(device.name)),
        })
        with self._state_lock:
            row.update(self._asset_info(self._latest.get(device.name), result, now))
            self._latest[device.name] = row
            self.last_outcome_at = now.astimezone(timezone.utc)
            self.last_outcome_monotonic = time.monotonic()

        diagnostic_level = highest_actionable_diagnostic_level(
            result.parsed or {}, self.config.fleet_policy.suppressed_diagnostics)
        if transitioned:
            ts = now.strftime("%H:%M")
            arrow_symbol = STATUS_DOT.get(new_status, "?")
            self.log(f"{ts} {device.name} {arrow_symbol} {new_status} (was {prev_status})")
            self.alerter.maybe_alert_transition(
                device, prev_status, new_status, warn_reason,
                diagnostic_level=diagnostic_level)

        # Every cycle: a device that stays DOWN or WARN produces no further
        # transition to drive the re-raise, or the alert for a failure that
        # began outside school hours.
        self.alerter.maybe_alert_missed(device, new_status, warn_reason,
                                        last_change,
                                        diagnostic_level=diagnostic_level)
        self.alerter.maybe_reraise(device, new_status)
        self._notice_stacked_calls(device, result)

    def _notice_stacked_calls(self, device, result):
        """One info alert per episode for a room holding more than one live
        call while in no class.

        Rooms with a leg in a live session are left to the monitor pass. A
        poll with no parse changes nothing; the episode ends, and its alert
        resolves, once a poll shows one live call or none. Episodes are not
        remembered across a restart.
        """
        if result.parsed is None or device.type != "codec":
            return
        live = live_calls(result.parsed)
        if len(live) < 2:
            with self._state_lock:
                ended = self._stacked_rooms.pop(device.name, None)
            if ended is not None:
                self.alerter.resolve_titled(device.name,
                                            (STACKED_NOT_IN_CLASS,),
                                            why="one live call or none")
            return
        if device.name in self.orchestrator.live_session_rooms():
            return
        detail = (f"{device.name} holds {len(live)} live calls: "
                  f"{describe_calls(live)}")
        with self._state_lock:
            noticed = device.name in self._stacked_rooms
            self._stacked_rooms[device.name] = detail
        if noticed:
            return
        self.alerter.notify(
            STACKED_NOT_IN_CLASS,
            f"{detail}. It is in no class right now; "
            f"Sentinel has not hung anything up.",
            severity=STACKED_SEVERITY[STACKED_NOT_IN_CLASS],
            device_name=device.name)

    @staticmethod
    def _asset_info(prev_row, result: PollResult, now):
        """Model, firmware and codec uptime for the info panel, from the
        poll's own parse. Not written to the DB.

        Merge-only: a poll without a parse carries the last-known values
        forward, and `asset_seen_at` says when they were read.
        """
        parsed = result.parsed
        prev = prev_row or {}
        if not parsed:
            return {
                "model": prev.get("model"),
                "sw_version": prev.get("sw_version"),
                "uptime_sec": prev.get("uptime_sec"),
                "asset_seen_at": prev.get("asset_seen_at"),
                "sip_address": prev.get("sip_address"),
            }
        live_sip = parsed.get("sip_uri")
        return {
            "model": parsed.get("model"),
            "sw_version": parsed.get("sw_version"),
            "uptime_sec": parsed.get("uptime_sec"),
            "asset_seen_at": now.isoformat(),
            "sip_address": live_sip if live_sip else prev.get("sip_address"),
        }

    def _get_prev_status(self, device_name):
        state = self.engine.states.get(device_name)
        return state.status if state else STATUS_PAUSED

    def _base_row(self, device, snapshot_sip=None):
        if snapshot_sip is None and getattr(device, "type", "codec") == "codec":
            if device.name not in self._baseline_sip:
                self._baseline_sip[device.name] = read_snapshot_sip(device.name)
            snapshot_sip = self._baseline_sip[device.name]
        return {
            "name": device.name,
            "school": device.school,
            "ip": device.ip,
            "port": device.port,
            "sip_uri": device.sip_uri,
            "sip_address": snapshot_sip,
            "type": device.type,
            "monitor": device.monitor,
            "status": STATUS_PAUSED,
            "warn_reason": None,
            "call_info": None,
            "uptime_pct": None,
            "latency_ms": None,
            "error": None,
            "last_change": None,
            "last_poll": None,
            # Asset fields: always present, filled by the first parse.
            "model": None,
            "sw_version": None,
            "uptime_sec": None,
            "asset_seen_at": None,
        }

    # -- state for the web layer --------------------------------------

    def log(self, message):
        line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {message}"
        with self._state_lock:
            self._log.append(line)

    def log_lines(self, limit=100):
        with self._state_lock:
            return list(self._log)[-limit:]

    def runtime_snapshot(self):
        """Detach config and fleet together with the matching Pexip client."""
        with self._state_lock:
            return RuntimeSnapshot(self._config_generation, deepcopy(self.config),
                                   self.orchestrator.pexip, deepcopy(self._latest),
                                   deepcopy(self.known_vmr_aliases),
                                   deepcopy(self._registered_aliases))

    def runtime_is_current(self, generation):
        with self._state_lock:
            return generation == self._config_generation

    def _publish_vmr_aliases(self, runtime, aliases):
        with self._state_lock:
            if runtime.generation == self._config_generation:
                self.scheduler_thread.known_vmr_aliases = set(aliases)

    def fleet_snapshot(self):
        """Detached rows including nested call evidence, for readers to own."""
        with self._state_lock:
            return deepcopy(self._latest)

    def unalerted_failing(self):
        """Devices currently DOWN or WARN with no open alert, newest snapshot
        first."""
        alerted = {a["device_name"]
                   for a in self.db.alerts.active_alerts() if a["device_name"]}
        with self._state_lock:
            rows = deepcopy(list(self._latest.values()))
        return sorted(r["name"] for r in rows
                      if r["status"] in (STATUS_DOWN, STATUS_WARN)
                      and r["name"] not in alerted)

    def snapshot(self):
        """Full dashboard state as plain JSON-safe data."""
        with self._state_lock:
            rows = sorted(deepcopy(list(self._latest.values())),
                          key=lambda r: (r["school"].lower(), r["name"].lower()))
            config = deepcopy(self.config)
            generation = self._config_generation
            file_direction = self._file_dial_direction
            override = self._effective_override
            last_outcome = self.last_outcome_at.isoformat() if self.last_outcome_at else None
            not_in_class = dict(self._stacked_rooms)
        # The room card's stacked-call badge from data already recorded.
        # Copies, so the shared _latest rows are written only by
        # process_result under _state_lock.
        in_class = self.orchestrator.stacked_room_findings()
        # A Zoom-bound room that reads connected but is not in the meeting.
        far_end = self.far_end_monitor.room_findings()
        rows = [dict(r, stacked_calls=self._stacked_calls(
                    r["name"], in_class, not_in_class),
                     zoom_far_end=far_end.get(r["name"], [])) for r in rows]

        counts = {STATUS_OK: 0, STATUS_IN_CALL: 0, STATUS_WARN: 0,
                  STATUS_DOWN: 0, STATUS_PAUSED: 0}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        up = counts[STATUS_OK] + counts[STATUS_IN_CALL]

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "devices": rows,
            "summary": {
                "total": len(rows),
                "up": up,
                "in_call": counts[STATUS_IN_CALL],
                "warn": counts[STATUS_WARN],
                "down": counts[STATUS_DOWN],
                "paused": counts[STATUS_PAUSED],
            },
            "poll_interval_sec": config.poll_interval_sec,
            "school_hours": config.school_hours,
            "dial_direction": self._dial_direction_view(config, file_direction, override),
            "config_generation": generation,
            "started_at": self.started_at.isoformat(),
            "last_outcome_at": last_outcome,
        }

    @staticmethod
    def _stacked_calls(name, in_class, not_in_class):
        """A room's stacked-call findings: its class leg's if any (the
        sharper reading), else the poller's not-in-class notice."""
        if in_class.get(name):
            return in_class[name]
        if name in not_in_class:
            return [{"title": STACKED_NOT_IN_CLASS,
                     "detail": not_in_class[name],
                     "severity": STACKED_SEVERITY[STACKED_NOT_IN_CLASS]}]
        return []

    def device_detail(self, name, _runtime=None):
        """Identity, uptimes, sparkline and events for one device, or None."""
        runtime = _runtime or self.runtime_snapshot()
        row = runtime.fleet.get(name)
        config = runtime.config
        if row is None:
            return None
        events = [
            {"ts": ts, "kind": kind, "from": from_s, "to": to_s, "detail": detail}
            for ts, kind, from_s, to_s, detail in self.db.fleet.device_events(name)
        ]
        scorecard = get_room_scorecard(self.db, config)
        return {
            **row,
            "uptime_24h": self.db.fleet.uptime_pct(name, 24),
            "uptime_7d": self.db.fleet.uptime_pct(name, 24 * 7),
            "sparkline_24h": self.db.fleet.sparkline_24h(name),
            "scorecard_30d": scorecard.get(name, {
                "attempts": 0, "failed": 0, "first_try_pct": None,
                "mid_class_drops": 0, "last_failure": None, "last_ok": None,
                "trend": "stable", "attempts_30d": 0, "failed_30d": 0,
            }),
            # last_seen: when the room answered; last_polled: when we tried.
            "last_seen": self.db.fleet.last_seen(name),
            "last_polled": self.db.fleet.last_polled(name),
            "events": events,
        }

    def room_detail(self, name, days=ROOM_PAGE_DAYS):
        """Everything the single-room page shows, or None for a name not in
        the config.

        device_detail's data, the room's legs over `days` with their class,
        and the config that decides whether a dial-out fallback can work
        (`auto_answer`, `protocol`).
        """
        runtime = self.runtime_snapshot()
        detail = self.device_detail(name, _runtime=runtime)
        if detail is None:
            return None
        dev = next((d for d in runtime.config.devices if d.name == name), None)

        today = local_today(runtime.config.timezone)
        from_date = (datetime.strptime(today, "%Y-%m-%d")
                     - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        legs = [self._room_leg(row) for row in self.db.calls.legs_in_range(
                    from_date, today, get_zone(runtime.config.timezone))
                if row["device_name"] == name]
        legs.sort(key=lambda leg: (observation_order_key(
            leg["session_created_at"], get_zone(runtime.config.timezone)), leg["session_id"]),
                  reverse=True)

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": days,
            "timezone": runtime.config.timezone,
            "from_date": from_date,
            "to_date": today,
            "device": detail,
            # Not normally reachable, but the page must render, not 500.
            "config": {
                "sip_uri": dev.sip_uri if dev else detail.get("sip_uri", ""),
                "auto_answer": bool(dev.auto_answer) if dev else None,
                "mute_on_connect": bool(dev.mute_on_connect) if dev else None,
                "monitor": bool(dev.monitor) if dev else detail.get("monitor"),
                "port": dev.port if dev else detail.get("port"),
                "protocol": dev.protocol if dev else None,
                "type": dev.type if dev else detail.get("type"),
            },
            "legs": legs,
        }

    @staticmethod
    def _room_leg(row):
        """One leg as the room page reads it: class, dial time and outcome,
        without Pexip ids and recovery bookkeeping."""
        return {
            "session_id": row["session_id"],
            "occurrence_id": row["occurrence_id"],
            "occurrence_date": row["occurrence_date"],
            "series_name": row["series_name"],
            "destination": row["destination"],
            "destination_kind": row["destination_kind"],
            "session_created_at": row["session_created_at"],
            "session_date": row.get("session_date"),
            "session_time_basis": row.get("session_time_basis"),
            "session_state": row.get("session_state"),
            "session_ended_at": row.get("session_ended_at"),
            "starts_at_utc": row["starts_at_utc"],
            "state": row["state"],
            "attempts": row["attempts"],
            "redials": row["redials"],
            "connected_at": row["connected_at"],
            "disconnected_at": row["disconnected_at"],
            "last_error": row["last_error"],
            "pexip_verified": bool(row["pexip_verified"]),
            "quality_flag": row["quality_flag"],
            "max_packet_loss_pct": row["max_packet_loss_pct"],
            "dial_direction": row.get("dial_direction"),
        }

    # -- pause / resume -----------------------------------------------

    def set_device_monitor(self, name, monitor, source="operator", *, expected_device=None):
        """Pause or resume monitoring for one device, live and persisted.

        The in-memory flag takes effect on the next poll cycle; the config
        file is rewritten too. Returns {"name", "monitor", "persisted"}, or
        None for an unknown device. A failed write keeps the live change and
        reports persisted: false.
        """
        with self._config_write_lock, self._pipeline_lock:
            dev = next((d for d in self.config.devices if d.name == name), None)
            if dev is None or (expected_device is not None and dev is not expected_device):
                return None
            monitor = bool(monitor)

            changed = dev.monitor != monitor
            persisted = True
            if self.config.raw_path is not None:
                try:
                    persist_device_monitor(self.config.raw_path, name, monitor)
                except (ConfigError, OSError) as e:
                    persisted = False
                    self.log(f"Could not write monitor={monitor} for {name} "
                             f"to {self.config.raw_path}: {e}")
            if persisted:
                self._monitor_unpersisted.discard(name)
            else:
                self._monitor_unpersisted.add(name)

            if changed:
                # Reflect the toggle now. Resuming keeps PAUSED as a placeholder
                # until the next real poll.
                with self._state_lock:
                    updated = replace(dev, monitor=monitor)
                    self.config.devices = [updated if d is dev else d for d in self.config.devices]
                    self._config_generation += 1
                    row = self._latest.get(name)
                    if row is not None:
                        row["monitor"] = monitor
                        if not monitor:
                            row.update({"status": STATUS_PAUSED,
                                        "warn_reason": None, "call_info": None})
                verb = "resumed" if monitor else "paused"
                self.db.fleet.record_event(name, datetime.now().isoformat(),
                                           f"monitor_{verb}", detail=f"source={source}")
                self.log(f"Monitoring {verb} for {name} ({source}).")

        return {"name": name, "monitor": monitor, "persisted": persisted}

    def check_paused_devices(self, ping_fn=None):
        """Ping every paused device and resume the ones that answer (the
        daily sweep is pausing's only expiry). Returns the resumed names."""
        if ping_fn is None:
            # _tcp_check returns (reachable, error); a bare tuple is truthy.
            def ping_fn(ip, port):
                return Poller._tcp_check(ip, port, CONNECT_TIMEOUT_SEC)[0]
        resumed = []
        for dev in list(self.config.devices):
            if dev.monitor:
                continue
            if ping_fn(dev.ip, dev.port):
                result = self.set_device_monitor(dev.name, True, source="daily auto-resume",
                                                 expected_device=dev)
                if result is not None:
                    resumed.append(dev.name)
        if resumed:
            self.log(f"Daily paused-device check: {len(resumed)} room(s) "
                     f"answered and monitoring resumed "
                     f"({', '.join(resumed)}).")
        return resumed

    def check_feedback_health(self):
        """Sweep the fleet's HttpFeedback slots and raise/resolve alerts.
        Reads only; repair is prepare/apply_http_feedback. Returns the
        raise/unchanged/resolve counts."""
        from .feedback_health import check_devices, raise_alerts
        devices = [device for device in self.config.devices
                   if device.type == "codec" and device.ip]
        results = check_devices(devices, self.client,
                                retired=self.config.http_feedback.retired_hosts())
        counts = raise_alerts(results, self.db, self.alerter, log_fn=self.log)
        failing = [result.name for result in results if result.reportable]
        if failing or counts["resolved"]:
            self.log(f"Feedback health: {len(failing)} room(s) with failed "
                     f"HttpFeedback slot(s) ({counts['raised']} alert(s) "
                     f"raised, {counts['resolved']} resolved)")
        return counts

    # -- config reload -------------------------------------------------

    # -- dial direction override -----------------------------------------

    def _stored_override(self, config=None):
        """The persisted override, or None. A "pexip" override is ignored
        while no Pexip is configured: nothing could dial the rooms."""
        override = self.db.get_setting(DIAL_DIRECTION_OVERRIDE_KEY)
        if override not in DIAL_DIRECTIONS:
            return None
        if override == DIAL_DIRECTION_PEXIP and (config or self.config).pexip is None:
            return None
        return override

    def _apply_dial_direction_override(self):
        self._effective_override = self._stored_override()
        self.config.dial_direction = self._effective_override or self._file_dial_direction

    def dial_direction_state(self):
        """Who places the room calls for a Sentinel VMR class, and why.

        `effective` is what the next bell uses; `source` is "override"
        (settings table) or "config" (the file). A class already on air keeps
        its direction.
        """
        with self._state_lock:
            return self._dial_direction_view(self.config, self._file_dial_direction, self._effective_override)

    @staticmethod
    def _dial_direction_view(config, file_direction, override):
        effective = config.dial_direction
        return {
            "effective": effective,
            "source": "override" if override else "config",
            "config": file_direction,
            "override": override,
            "pexip_configured": config.pexip is not None,
        }

    def set_dial_direction(self, direction):
        """Set (or, with None, clear) the persisted runtime override and
        apply it to the live config. Classes on air are unaffected. Raises
        ValueError for an unknown direction."""
        with self._config_write_lock, self._pipeline_lock:
            if direction is not None and direction not in DIAL_DIRECTIONS:
                raise ValueError(
                    f"direction must be one of {', '.join(DIAL_DIRECTIONS)} "
                    f"(or null to clear the override), got {direction!r}")
            if direction == DIAL_DIRECTION_PEXIP and self.config.pexip is None:
                raise ValueError(
                    'direction "pexip" needs Pexip, and no "pexip" block is '
                    'configured; the rooms dial their classes ("codec")')
            before = self.config.dial_direction
            if direction is None:
                self.db.delete_setting(DIAL_DIRECTION_OVERRIDE_KEY)
            else:
                self.db.set_setting(DIAL_DIRECTION_OVERRIDE_KEY, direction)
            override = self._stored_override()
            with self._state_lock:
                self._effective_override = override
                self.config.dial_direction = override or self._file_dial_direction
                self._config_generation += 1
            state = self.dial_direction_state()
            what = (f"override cleared, back to the config's {state['effective']!r}"
                    if direction is None else f"override set to {direction!r}")
            self.log(f"Dial direction: {what} (was {before!r}); applies from the "
                     f"next class the scheduler starts")
            return state

    def reload_config(self, path=None):
        """Re-read sentinel_config.json into the running service
        (config_reload.reload_config); returns a summary of what changed."""
        return config_reload.reload_config(self, path)

    def config_file_status(self):
        """When the running config was loaded and when the file last changed,
        so drift between the two shows on /healthz."""
        with self._state_lock:
            path = self.config.raw_path
            loaded_at = self.config_loaded_at.isoformat()
            needs_restart = list(self._needs_restart)
        mtime = None
        if path is not None:
            try:
                mtime = datetime.fromtimestamp(Path(path).stat().st_mtime).isoformat()
            except OSError:
                mtime = None
        return {
            "needs_restart": needs_restart,
            "path": str(path) if path is not None else None,
            "loaded_at": loaded_at,
            "file_mtime": mtime,
            "stale": bool(mtime is not None and mtime > loaded_at),
        }

    def class_board(self, window_minutes=90):
        """Live class board (board.class_board) from this service's state."""
        runtime = self.runtime_snapshot()
        return board.class_board(
            self.db, runtime.config, self.orchestrator.sessions_snapshot(),
            runtime.fleet, known_vmr_aliases=runtime.known_vmr_aliases,
            registered_aliases=runtime.registered_aliases,
            window_minutes=window_minutes,
            pexip_configured=runtime.pexip is not None)

    # -- self-monitoring ----------------------------------------------

    def health(self):
        """What /healthz reports: (payload, ok). See health.service_health."""
        return service_health(self)

    def sweep(self):
        """Problem devices grouped by school."""
        with self._state_lock:
            rows = deepcopy(list(self._latest.values()))
        problems = {}
        for r in rows:
            if r["status"] not in (STATUS_OK, STATUS_IN_CALL):
                problems.setdefault(r["school"], []).append({
                    "name": r["name"], "ip": r["ip"], "status": r["status"],
                    # Pasted into tickets: must be when it last answered.
                    "last_seen": self.db.fleet.last_seen(r["name"]),
                    "last_polled": self.db.fleet.last_polled(r["name"]),
                })
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "all_green": not problems,
            "problems_by_school": {s: problems[s] for s in sorted(problems)},
        }
