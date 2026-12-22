"""Orchestrator: call sessions, one destination plus one leg per room.

    pending -> dialing -> connected            (happy path)
                       -> retrying -> failed   (after DIAL_ATTEMPTS)
    connected -> disconnected

A leg is CONNECTED when the codec reports the call connected; with Pexip API
access, an unconfirmed participant marks it "unverified", not failed. The
dial-out fallback, verification and conference disconnect apply only to a
destination on our own Pexip.
"""

import contextlib
import functools
import json
import threading
import time
import xml.etree.ElementTree as ET
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from types import SimpleNamespace

from .codec import CodecClient, CodecCommandError
from .call_origin import capture_origin, device_origin, endpoint, node_origin, parse_origin
from .config import SentinelConfig
from .constants import (
    DEFAULT_DIAL_DIRECTION,
    DIAL_ATTEMPTS,
    DIAL_DIRECTION_CODEC,
    DIAL_DIRECTION_PEXIP,
    LEG_CONNECTED,
    LEG_DIALING,
    LEG_DISCONNECTED,
    LEG_FAILED,
    LEG_PENDING,
    LEG_RETRYING,
    LIVE_SESSION_STATES,
    NOTE_DROPPED,
    NOTE_PEXIP_DIALOUT,
    NOTE_RECOVERED,
    SEV_CRITICAL,
    SEV_WARNING,
    SESSION_ACTIVE,
    SESSION_CONNECTING,
    SESSION_DISCONNECTED,
    SESSION_DISCONNECT_FAILED,
    SESSION_FAILED,
    SESSION_PARTIAL,
    TERMINAL_LEG_STATES,
)
from .destinations import KIND_EXTERNAL, KIND_VMR, classify, describe
from .pexip import find_participant_by_identity
from .stacked import StackedCalls
from .status import live_calls
from .sip_identity import looks_like_zoom_crc, zoom_call_matches
from .stores.calls import recorded_drop_count
from .timeutil import get_zone, now_utc, occurrence_window

DIAL_RETRY_DELAY_SEC = 10
VERIFY_TIMEOUT_SEC = 60           # codec dialed but never connected -> failed
VERIFY_POLL_SEC = 3
VERIFY_RECHECK_ATTEMPTS = 3       # Pexip may list a participant a moment after connect
# Role for a room Pexip dials, matching what it gets dialling in. Not used
# for external legs.
ROOM_DIALOUT_ROLE = "chair"
PACKET_LOSS_WARN_PCT = 5.0
QUALITY_SUSTAINED_SAMPLES = 2     # consecutive breaches before calling it
QUALITY_OK = "ok"
QUALITY_DEGRADED = "degraded"
MIDCALL_REDIAL_ATTEMPTS = 2       # per leg per occurrence, then alert
FAILED_LEG_RETRY_SEC = 120
# The last minutes of a class, in which the monitor dials nothing; the
# board's Re-dial is not gated.
END_OF_CLASS_NO_REDIAL_SEC = 300
SESSIONS_SNAPSHOT_LIMIT = 50      # cap on /api/sessions
NOTE_LATE_UNIDENTIFIED = "late call returned no owned identifier"
NOTE_CLEANUP_REQUIRED = "owned call cleanup required before another dial"

# What a Pexip-dialled leg records, by kind: a room, or an external site.
_ROOM_EVENTS = {"attempt": "dialout_attempt", "ok": "dialout_ok",
                "redial": "dialout_redial", "recovered": "dialout_recovered",
                "drop": "mid_call_drop"}
_SITE_EVENTS = {"attempt": "external_dial_attempt", "ok": "external_dial_ok",
                "redial": "external_redial", "recovered": "external_recovered",
                "drop": "external_drop"}

class _DialOutError(Exception):
    """Pexip refused or failed a dial-out; str() is the underlying error's."""


def _admitted(method):
    """Track synchronous callers as well as their spawned workers."""
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self.operation():
            return method(self, *args, **kwargs)
    return run


@dataclass
class Leg:
    device_name: str
    state: str = LEG_PENDING
    attempts: int = 0
    codec_call_id: str = None
    pexip_participant_id: str = None
    pexip_verified: bool = False
    connected_at: str = None
    disconnected_at: str = None
    error: str = None
    note: str = None            # non-error commentary (e.g. how it connected)
    session_id: int = None      # set on creation; needed to write through
    max_packet_loss_pct: float = None
    quality_flag: str = None
    quality_breaches: int = 0   # consecutive over-threshold reads, in memory only
    # Monitor passes spent re-verifying a leg Pexip could not confirm at dial.
    verify_rechecks: int = 0
    redials: int = 0            # mid-class recovery attempts, persisted
    drop_count: int | None = 0  # observed departures; None is uncounted legacy history
    last_recovery_at: float = None   # monotonic, so in memory only
    recovery_exhausted: bool = False
    # Restored failures may hide a dial accepted before its response was saved.
    # Recreated from durable leg state on every restart; never trust fleet cache.
    recovery_check_required: bool = False
    # The leg left on purpose (board drop, or left with auto-reconnect off or
    # in the last minutes); persisted, and ignored by _session_state_for.
    dropped_by_operator: bool = False
    # SIP URI of a non-codec participant that Pexip dials in; None for rooms.
    external_destination: str = None
    # DIAL_DIRECTION_PEXIP or DIAL_DIRECTION_CODEC.
    dial_direction: str = None
    peer_destination: str = None
    peer_role: str = None
    # "; "-joined confirmed stacked-call findings for the board, in memory.
    # Written under Orchestrator._lock.
    stacked_call: str = None

    @property
    def is_external_leg(self):
        return bool(self.external_destination)


@dataclass
class Session:
    id: int
    destination: str
    created_at: str
    state: str = SESSION_CONNECTING
    legs: list = field(default_factory=list)
    occurrence_id: int = None   # set when the scheduler owns this session
    # Recorded when the call is placed, not inferred later.
    destination_kind: str = KIND_VMR
    # Set when teardown begins; a monitor pass checks it before each recovery.
    closing: bool = False
    # False: a room that connected then dropped is not re-dialled. Frozen at
    # dial time; never gates start-of-class retries or redial_leg.
    auto_reconnect: bool = True
    # Frozen from config or the connect_now argument.
    dial_direction: str = DEFAULT_DIAL_DIRECTION
    transport: str = "normal"
    # Detached settings and their matching client, captured before admission.
    # Never serialize credentials into the call log or public snapshots.
    runtime: object = field(default=None, repr=False, compare=False)
    origin: object = field(default=None, repr=False, compare=False)
    # Scheduled end on the monotonic clock, refreshed each monitor pass;
    # None for Connect Now.
    ends_at_mono: float = None

    # Shared by recovery and teardown; reentrant so a failed ad-hoc pass can
    # run its own teardown.
    _recovery_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False)

    @property
    def external_legs(self):
        return [leg for leg in self.legs if leg.is_external_leg]

    @property
    def is_external(self):
        return self.destination_kind == KIND_EXTERNAL

    @property
    def label(self):
        """The destination as named in logs and alerts: the full dialled string, unredacted."""
        return describe(self.destination, self.destination_kind)

    @property
    def conference(self):
        """The Pexip conference name, or None for an external destination."""
        if self.is_external:
            return None
        return self.destination.split("@")[0]


def _session_state_for(legs):
    """Session state from its legs, ignoring legs dropped on purpose."""
    relevant = [leg for leg in legs if not leg.dropped_by_operator]
    if not relevant:
        return SESSION_DISCONNECTED
    states = {leg.state for leg in relevant}
    if states <= {LEG_CONNECTED}:
        return SESSION_ACTIVE
    if LEG_CONNECTED in states:
        return SESSION_PARTIAL
    return SESSION_FAILED


class Orchestrator:
    """Runs sessions on background threads. All session/leg mutation goes
    through _lock; snapshots hand plain dicts to the web layer."""

    def __init__(self, config: SentinelConfig, codec_client: CodecClient,
                 db, log_fn, alerter=None, pexip_client=None, sleep_fn=time.sleep,
                 monotonic_fn=time.monotonic, fleet_fn=None, runtime_snapshot_fn=None):
        self.config = config
        # {name: poller row} for the bell guard; None reads every room idle.
        self.fleet_fn = fleet_fn
        self.runtime_snapshot_fn = runtime_snapshot_fn
        self.codec = codec_client
        self.db = db
        self.log = log_fn
        self.alerter = alerter
        self.pexip = pexip_client
        self.sleep = sleep_fn
        self.monotonic = monotonic_fn
        self._lock = threading.RLock()
        self._drained = threading.Condition(self._lock)
        self._operations = {}
        self._occurrence_commands = {}
        self._occurrence_users = {}
        self._transition_rooms = {}
        self._transition_endpoints = {}
        # Per-room command leases keep a verified old hangup and the next
        # owner's dial/adoption from crossing. Never hold _lock for network IO.
        self._room_commands = {}
        self._room_users = {}
        self._owner_commands = {}
        self._owner_users = {}
        self._cleaning_owners = {}
        self._sessions = {}
        # Background workers, so stop() can join them.
        self._workers = []
        self._accepting = True
        self._shutdown_sessions = set()
        self._monitor_in_flight = set()
        # Sessions with a background quality pass running.
        self._quality_in_flight = set()
        # The bell guard and the stacked-call detector.
        self._stacked = StackedCalls(self)
        # The Zoom far-end check (farend.FarEndMonitor), set by the service;
        # read only for the snapshot's badges. Its lock nests inside ours.
        self.far_end = None

    def capture_runtime(self):
        if self.runtime_snapshot_fn is not None:
            return self.runtime_snapshot_fn()
        fleet = {}
        if self.fleet_fn:
            with contextlib.suppress(Exception):
                fleet = deepcopy(self.fleet_fn())
        return SimpleNamespace(config=deepcopy(self.config), pexip=self.pexip,
                               fleet=fleet,
                               generation=None)

    def session_config(self, session):
        return session.runtime.config if session.runtime is not None else self.config

    def session_pexip(self, session):
        return session.runtime.pexip if session.runtime is not None else self.pexip

    def _origin_error(self, session, leg, dev):
        if session.origin is None:
            return "call origin is unknown; manual cleanup is required"
        if dev is None and not leg.is_external_leg:
            return "room is no longer configured; manual cleanup is required"
        if dev is not None and session.origin["rooms"].get(dev.name) != device_origin(dev):
            return "room origin changed or is unknown; manual cleanup is required"
        if session.transport != "room_pair" and (not session.is_external or leg.is_external_leg) and (
                session.origin["pexip"] != node_origin(self.session_config(session).pexip)):
            return "Pexip origin changed; manual cleanup is required"
        return None

    def _spawn(self, target, name, args=()):
        """Start a tracked daemon worker that stop() will join."""
        with self._lock:
            self._require_accepting()
            def run():
                # _spawn admitted this worker before starting the thread;
                # its nested public calls may finish after begin_stop().
                with self._operation(admitted=True):
                    target(*args)

            thread = threading.Thread(target=run, daemon=True,
                                      name=name)
            self._workers = [t for t in self._workers if t.is_alive()]
            self._workers.append(thread)
            try:
                # Admission and actual start share the shutdown lock. A
                # not-yet-started thread cannot escape stop's drain snapshot.
                thread.start()
            except BaseException:
                self._workers.remove(thread)
                raise
        return thread

    def _require_accepting(self):
        if not self._accepting and threading.current_thread() not in self._operations:
            raise ValueError("call workers are stopped; no new work is accepted")

    @contextlib.contextmanager
    def _owner_command(self, key, *, wait=True):
        """Keep owner publication outside a check-to-command cleanup gap.

        Distinct from the dial lease: a slow dial may publish a later owner
        while its response is outstanding, but a cleanup dispatch may not.
        """
        if key is None:
            yield
            return
        with self._lock:
            lock = self._owner_commands.setdefault(key, threading.RLock())
            self._owner_users[key] = self._owner_users.get(key, 0) + 1
        try:
            acquired = lock.acquire(blocking=wait)
            if not acquired:
                raise ValueError("call cleanup is in progress; retry after it finishes")
            try:
                yield
            finally:
                lock.release()
        finally:
            with self._lock:
                remaining = self._owner_users[key] - 1
                if remaining:
                    self._owner_users[key] = remaining
                else:
                    self._owner_users.pop(key)
                    self._owner_commands.pop(key)

    @staticmethod
    def _alias_key(destination, kind):
        return ("alias", destination.split("@")[0].lower()) if kind != KIND_EXTERNAL else None

    @contextlib.contextmanager
    def _cleanup_owner(self, key):
        with self._owner_command(key):
            with self._lock:
                self._cleaning_owners[key] = self._cleaning_owners.get(key, 0) + 1
            try:
                yield
            finally:
                with self._lock:
                    self._cleaning_owners[key] -= 1
                    if not self._cleaning_owners[key]:
                        self._cleaning_owners.pop(key)

    @contextlib.contextmanager
    def _new_owner_command(self, devices, destination, kind):
        with contextlib.ExitStack() as leases:
            keys = [self._alias_key(destination, kind)] + [
                ("room", name) for name in sorted({dev.name for dev in devices})]
            keys += [("endpoint", identity) for identity in
                     sorted({endpoint(device_origin(dev)) for dev in devices})]
            for key in keys:
                leases.enter_context(self._owner_command(key, wait=False))
            with self._lock:
                if any(key is not None and key in self._cleaning_owners for key in keys):
                    raise ValueError("call cleanup is in progress; retry after it finishes")
            yield

    def _other_conference_owner(self, session):
        key = self._alias_key(session.destination, session.destination_kind)
        return any(row["id"] != session.id and row.get("transport", "normal") == "normal"
                   and self._alias_key(row["destination"], row["destination_kind"] or classify(row["destination"])) == key
                   for row in self.db.calls.load_open_sessions())

    @contextlib.contextmanager
    def _room_command(self, device, *, wait=True):
        identity = endpoint(device_origin(device))
        with self._lock:
            lease = self._room_commands.setdefault(identity, threading.Lock())
            self._room_users[identity] = self._room_users.get(identity, 0) + 1
        try:
            if not lease.acquire(blocking=wait):
                raise ValueError("room command is still in flight; cleanup is unconfirmed")
            try:
                yield
            finally:
                lease.release()
        finally:
            with self._lock:
                self._room_users[identity] -= 1
                if not self._room_users[identity]:
                    self._room_users.pop(identity)
                    self._room_commands.pop(identity)

    @contextlib.contextmanager
    def _room_command_group(self, devices):
        """Acquire distinct endpoints in one stable order across room renames."""
        by_endpoint = {endpoint(device_origin(dev)): dev for dev in devices}
        with contextlib.ExitStack() as leases:
            for identity in sorted(by_endpoint):
                leases.enter_context(self._room_command(by_endpoint[identity]))
            yield

    def _bell_guard(self, session, dev, leg):
        with self._room_command(dev):
            if session.closing:
                return False
            return self._stacked.bell_guard(session, dev, leg)

    def _dial_codec(self, session, dev):
        with self._room_command(dev):
            if session.closing:
                return None
            return self.codec.dial(dev, session.destination)

    def operation(self):
        """Admit and track one complete caller operation, including its DB writes."""
        return self._operation()

    @contextlib.contextmanager
    def occurrence_command(self, occurrence_id):
        """Serialize a complete occurrence transition, including its final write."""
        if occurrence_id is None:
            yield
            return
        with self._lock:
            lock = self._occurrence_commands.setdefault(occurrence_id, threading.RLock())
            self._occurrence_users[occurrence_id] = self._occurrence_users.get(occurrence_id, 0) + 1
        try:
            with lock:
                yield
        finally:
            with self._lock:
                remaining = self._occurrence_users[occurrence_id] - 1
                if remaining:
                    self._occurrence_users[occurrence_id] = remaining
                else:
                    self._occurrence_users.pop(occurrence_id)
                    self._occurrence_commands.pop(occurrence_id)

    @contextlib.contextmanager
    def reserve_transition_rooms(self, names, occurrence_id, session_id):
        """Reserve admission across cleanup and the replacement transport's start."""
        runtime = self.capture_runtime()
        identities = {endpoint(device_origin(dev)) for dev in runtime.config.devices if dev.name in names}
        with self._lock:
            self._require_accepting()
            if (any(name in self._transition_rooms for name in names)
                    or any(identity in self._transition_endpoints for identity in identities)):
                raise ValueError("another room transition is already in progress")
            if any(owner["id"] != session_id for owner in self.db.calls.room_owners(names)):
                raise ValueError("another unfinished session owns a fallback room")
            for owner in self.db.calls.newer_codec_owners(-1):
                if owner["id"] == session_id:
                    continue
                origin = parse_origin(owner["origin_runtime"])
                physical = endpoint(origin["rooms"].get(owner["device_name"])) if origin else None
                if physical is None or physical in identities:
                    raise ValueError("another unfinished session owns or may own a fallback endpoint")
            self._transition_rooms.update({name: occurrence_id for name in names})
            self._transition_endpoints.update({identity: occurrence_id for identity in identities})
        try:
            yield
        finally:
            with self._lock:
                for name in names:
                    self._transition_rooms.pop(name, None)
                for identity in identities:
                    self._transition_endpoints.pop(identity, None)

    @contextlib.contextmanager
    def _operation(self, *, admitted=False):
        thread = threading.current_thread()
        with self._lock:
            if not admitted:
                self._require_accepting()
            self._operations[thread] = self._operations.get(thread, 0) + 1
        try:
            yield
        finally:
            with self._drained:
                remaining = self._operations[thread] - 1
                if remaining:
                    self._operations[thread] = remaining
                else:
                    del self._operations[thread]
                self._drained.notify_all()

    # -- public API ---------------------------------------------------

    @_admitted
    def connect_now(self, device_names, destination, background=True,
                    occurrence_id=None, destination_kind=None,
                    auto_reconnect=True, external_sites=None,
                    dial_direction=None, ends_in_sec=None, room_pair=None, _runtime=None):
        with self.occurrence_command(occurrence_id):
            return self._connect_now(
                device_names, destination, background=background, occurrence_id=occurrence_id,
                destination_kind=destination_kind, auto_reconnect=auto_reconnect,
                external_sites=external_sites, dial_direction=dial_direction,
                ends_in_sec=ends_in_sec, room_pair=room_pair, _runtime=_runtime)

    def _connect_now(self, device_names, destination, background=True,
                     occurrence_id=None, destination_kind=None,
                     auto_reconnect=True, external_sites=None,
                     dial_direction=None, ends_in_sec=None, room_pair=None, _runtime=None):
        """Create a session and start dialling; return its id.

        Raises ValueError for bad input before any codec is touched.
        `destination_kind` defaults to classify(destination);
        `dial_direction` to config. `external_sites` ({site, destination,
        kind}) are dialled in by Pexip and dropped on an external
        destination. `ends_in_sec` is None for a session with no end.
        """
        destination = (destination or "").strip()
        if not destination:
            raise ValueError("destination is required")
        kind = destination_kind or classify(destination)
        runtime = _runtime or self.capture_runtime()
        chosen_direction = dial_direction or runtime.config.dial_direction
        if kind == KIND_EXTERNAL:
            chosen_direction = DIAL_DIRECTION_CODEC
        by_name = {d.name: d for d in runtime.config.devices}
        devices = []
        for name in device_names:
            dev = by_name.get(name)
            if dev is None:
                raise ValueError(f"unknown device: {name}")
            if dev.type != "codec":
                raise ValueError(f"not a codec: {name}")
            devices.append(dev)
        if len({endpoint(device_origin(dev)) for dev in devices}) != len(devices):
            raise ValueError("rooms must identify distinct codec endpoints")

        externals = self._valid_external_sites(external_sites, kind,
                                               {d.name for d in devices}, runtime.pexip)
        if not devices and not externals:
            raise ValueError("at least one device is required")
        origin = capture_origin(runtime.config, devices)

        # Persist before dialling: after a crash this row is what says a
        # call needs hanging up. The row's id is the session's.
        created_at = datetime.now(timezone.utc).isoformat()
        with self._new_owner_command(devices, destination, kind), self._lock:
            self._require_accepting()
            if _runtime is not None and self.capture_runtime().generation != runtime.generation:
                raise ValueError("configuration changed before replacement admission; prepare again")
            if any(dev.name in self._transition_rooms
                   and self._transition_rooms[dev.name] != occurrence_id for dev in devices):
                raise ValueError("a room transport transition is in progress; try again after it finishes")
            if any(endpoint(device_origin(dev)) in self._transition_endpoints
                   and self._transition_endpoints[endpoint(device_origin(dev))] != occurrence_id for dev in devices):
                raise ValueError("a codec endpoint transport transition is in progress; try again after it finishes")
            room_dir = (DIAL_DIRECTION_CODEC if kind == KIND_EXTERNAL or room_pair
                        else chosen_direction)
            saved_legs = [dict(device_name=d.name, state=LEG_PENDING,
                               school=d.school, dial_direction=room_dir,
                               **((room_pair or {}).get(d.name, {}))) for d in devices]
            saved_legs += [dict(device_name=site["site"], state=LEG_PENDING,
                                external_destination=site["destination"],
                                dial_direction=DIAL_DIRECTION_PEXIP) for site in externals]
            session_id = self.db.calls.record_owned_session(
                destination, created_at, saved_legs, occurrence_id=occurrence_id,
                destination_kind=kind, auto_reconnect=bool(auto_reconnect),
                dial_direction=chosen_direction,
                transport="room_pair" if room_pair else "normal",
                origin_runtime=json.dumps(origin, sort_keys=True))
            session = Session(
                id=session_id, destination=destination,
                created_at=created_at,
                occurrence_id=occurrence_id,
                destination_kind=kind,
                auto_reconnect=bool(auto_reconnect),
                dial_direction=chosen_direction,
                ends_at_mono=self._end_on_clock(ends_in_sec),
                transport="room_pair" if room_pair else "normal",
                runtime=runtime,
                origin=origin,
            )
            session.legs = [Leg(session_id=session.id, **{
                key: value for key, value in saved.items() if key != "school"})
                for saved in saved_legs]
            self._sessions[session.id] = session
            if background:
                try:
                    self._spawn(self._run_connect, f"SentinelConnect-{session.id}",
                                args=(session, devices))
                except BaseException:
                    # No dial worker started. Leave a truthful failure in
                    # the log, with no pending leg for restart to revive.
                    for leg in session.legs:
                        self._set_leg(leg, LEG_FAILED, error="call worker could not start")
                    self._set_session_state(session, SESSION_FAILED, ended=True)
                    raise

        self.log(f"Session {session.id}: connecting {len(devices)} room(s)"
                 + (f" and {len(externals)} external site(s)" if externals else "")
                 + f" to {describe(destination, kind)}")
        if not background:
            self._run_connect(session, devices)
        return session.id

    def _valid_external_sites(self, external_sites, kind, device_names, pexip):
        """The external sites this session can dial: none on an external
        bridge or without Pexip; raises on a duplicate name or blank field."""
        sites = list(external_sites or [])
        if not sites:
            return []
        if kind == KIND_EXTERNAL:
            self.log(f"Ignoring {len(sites)} external site(s): this call is on "
                     f"an external bridge, which we cannot dial anyone into")
            return []
        if pexip is None:
            self.log(f"Ignoring {len(sites)} external site(s): Pexip is not "
                     f"configured, and only Pexip can dial them in")
            return []

        seen = set(device_names)
        valid = []
        for site in sites:
            name = (site.get("site") or "").strip()
            dest = (site.get("destination") or "").strip()
            if not name or not dest:
                raise ValueError("each external site needs a name and a "
                                 "destination")
            if name in seen:
                raise ValueError(f"duplicate participant: {name}")
            seen.add(name)
            valid.append({"site": name, "destination": dest})
        return valid

    @_admitted
    def disconnect(self, session_id, background=True):
        session = self._begin_teardown(session_id)
        if background:
            self._spawn(self._run_disconnect, f"SentinelDisc-{session_id}",
                        args=(session,))
        else:
            self._run_disconnect(session)
        return True

    @_admitted
    def teardown(self, session_id):
        """Synchronous teardown; return [(device_name, error)] for unconfirmed legs."""
        session = self._begin_teardown(session_id)
        return self._run_disconnect(session)

    @_admitted
    def teardown_owned(self, session_id):
        """Transition transports only after exact owned calls confirm cleanup."""
        session = self._begin_teardown(session_id)
        return self._run_disconnect(session, owned_only=True)

    def _begin_teardown(self, session_id):
        with self._lock:
            self._require_accepting()
            session = self._sessions.get(session_id)
            if session is None:
                raise ValueError(f"unknown session: {session_id}")
            session.closing = True
        return session

    def restore_sessions(self):
        """Take back ownership of calls that outlived the previous process.

        Legs caught mid-dial are closed as failed; connected legs are kept
        for this process to hang up. Returns the restored session ids.
        """
        restored = []
        for row in self.db.calls.load_open_sessions():
            session = self._restore_session(row)
            if self.has_session(session.id):
                restored.append(session.id)

        if restored:
            self.log(f"Restored {len(restored)} in-flight call session(s) from "
                     f"the previous run: {restored}")
        return restored

    def _restore_session(self, row):
        """Restore ownership without reviving a class whose bell has passed."""
        runtime = self.capture_runtime()
        occ = (self.db.calls.occurrence_detail(row["occurrence_id"])
               if row["occurrence_id"] is not None else None)
        closing = (row["state"] == SESSION_DISCONNECT_FAILED
                   or bool(occ and occ.get("ended_at")))
        legs = []
        for leg_row in row["legs"]:
            leg = Leg(
                device_name=leg_row["device_name"],
                state=leg_row["state"],
                attempts=leg_row["attempts"] or 0,
                codec_call_id=leg_row["codec_call_id"],
                pexip_participant_id=leg_row["pexip_participant_id"],
                pexip_verified=bool(leg_row["pexip_verified"]),
                connected_at=leg_row["connected_at"],
                disconnected_at=leg_row["disconnected_at"],
                error=leg_row["last_error"],
                note=leg_row["note"],
                session_id=row["id"],
                max_packet_loss_pct=leg_row["max_packet_loss_pct"],
                quality_flag=leg_row["quality_flag"],
                # A restart spends nothing: the re-dial budget carries over.
                redials=leg_row["redials"] or 0,
                drop_count=(leg_row["drop_count"] if leg_row["drop_count"] is not None
                            else recorded_drop_count(None, leg_row["note"]) or None),
                recovery_exhausted=bool(leg_row["recovery_exhausted"]),
                dropped_by_operator=bool(leg_row["dropped_by_operator"]),
                external_destination=leg_row["external_destination"],
                dial_direction=leg_row["dial_direction"],
                peer_destination=leg_row.get("peer_destination"),
                peer_role=leg_row.get("peer_role"),
            )
            if leg.state in (LEG_PENDING, LEG_DIALING, LEG_RETRYING) and not closing:
                leg.state = LEG_FAILED
                leg.error = "interrupted by service restart"
            elif leg.state == LEG_CONNECTED and not closing:
                leg.note = "restored after service restart (unverified)"
                leg.pexip_verified = False
            leg.recovery_check_required = leg.state == LEG_FAILED
            self._persist_leg(leg)
            legs.append(leg)

        session = Session(id=row["id"], destination=row["destination"],
                          transport=row.get("transport", "normal"),
                          created_at=row["created_at"], legs=legs,
                          occurrence_id=row["occurrence_id"],
                          destination_kind=row["destination_kind"],
                          auto_reconnect=bool(row["auto_reconnect"]),
                          dial_direction=row["dial_direction"],
                          runtime=runtime,
                          origin=parse_origin(row.get("origin_runtime")),
                          ends_at_mono=self._restored_end(row, runtime.config),
                          closing=closing)
        by_name = {dev.name: dev for dev in runtime.config.devices}
        for leg in legs:
            # Failed legs can be retried by the monitor, including a dial
            # interrupted before its response supplied an ID. Validate their
            # origin before admitting any recovery at the current endpoint.
            if leg.state == LEG_DISCONNECTED and not (leg.codec_call_id or leg.pexip_participant_id):
                continue
            error = self._origin_error(session, leg, by_name.get(leg.device_name))
            if error:
                closing = session.closing = True
                leg.error = error
                self._persist_leg(leg)
        state = _session_state_for(legs)
        # A failed ad-hoc dial may have been accepted even before an ID was
        # saved. Keep unresolved ownership for cleanup, never automatic retry.
        if (state == SESSION_FAILED and session.occurrence_id is None
                and any(leg.codec_call_id or leg.pexip_participant_id
                        or leg.recovery_check_required for leg in legs)):
            closing = True
            session.closing = True
        if closing and state != SESSION_DISCONNECTED:
            state = SESSION_DISCONNECT_FAILED
        with self._lock:
            self._sessions[session.id] = session
        self._set_session_state(session, state, ended=state == SESSION_DISCONNECTED)
        return session

    @_admitted
    def teardown_persisted(self, row):
        """End a logged session using its recorded call identities, writing results."""
        session = self._restore_session(row)
        session.closing = True
        return self._run_disconnect(session, owned_only=True)

    def _restored_end(self, row, config):
        """A restored session's end on the monotonic clock, from its occurrence, or None."""
        if row["occurrence_id"] is None:
            return None
        occ = self.db.calls.occurrence_detail(row["occurrence_id"])
        if occ is None:
            return None
        try:
            _start, ends = occurrence_window(occ, get_zone(config.timezone))
        except ValueError:
            return None
        return self._end_on_clock((ends - now_utc()).total_seconds())

    def has_session(self, session_id):
        with self._lock:
            return session_id in self._sessions

    def session(self, session_id):
        """The live Session this process holds, or None."""
        with self._lock:
            return self._sessions.get(session_id)

    def sessions(self):
        """Every Session this process holds, by id."""
        with self._lock:
            return [self._sessions[sid] for sid in sorted(self._sessions)]

    def session_state(self, session_id):
        """Current state for a session, or None if this process does not hold it."""
        with self._lock:
            session = self._sessions.get(session_id)
            return session.state if session else None

    def all_rooms_held_for_p2p(self, session_id):
        """True when every remaining room leg is held by the bell guard for a
        point-to-point call with another room of the class (never on an
        external destination or with an external site)."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.is_external:
                return False
            legs = [leg for leg in session.legs if not leg.dropped_by_operator]
            return bool(legs) and all(
                self._stacked.holding(leg) and leg.state == LEG_RETRYING
                and not leg.is_external_leg for leg in legs)

    def adhoc_session_ids(self):
        """Ids of live Connect Now sessions (no occurrence), not closing or terminal."""
        with self._lock:
            return [s.id for s in self._sessions.values()
                    if s.occurrence_id is None and not s.closing
                    and s.state in LIVE_SESSION_STATES]

    def live_class_states(self):
        """The state of each live scheduled class; Connect Now calls are not
        classes. Feeds the Class Board tab's badge."""
        with self._lock:
            return [s.state for s in self._sessions.values()
                    if s.occurrence_id is not None and not s.closing
                    and s.state in LIVE_SESSION_STATES]

    def live_session_rooms(self):
        """Rooms with a leg in a live session; the poller leaves their stacked
        calls to the monitor pass."""
        with self._lock:
            return {leg.device_name for s in self._sessions.values()
                    if not s.closing
                    and s.state in LIVE_SESSION_STATES
                    for leg in s.legs if not leg.is_external_leg}

    def stacked_room_findings(self):
        """{room: [finding, ...]} from the recorded findings; asks no device."""
        with self._lock:
            out = {}
            for s in self._sessions.values():
                if s.closing or s.state not in LIVE_SESSION_STATES:
                    continue
                for leg in s.legs:
                    found = ([] if leg.is_external_leg
                             else self._stacked.confirmed(leg))
                    if found:
                        out.setdefault(leg.device_name, []).extend(found)
            return out

    @_admitted
    def force_disconnect(self, device_names, destination, *,
                         destination_kind):
        """Report legacy cleanup with no call log as unconfirmed.

        A room name or scheduled alias alone cannot authorize DisconnectAll
        or a conference command against a call that may have a new owner.
        """
        runtime = self.capture_runtime()
        by_name = {d.name: d for d in runtime.config.devices}
        if not device_names and destination:
            return [("destination", "disconnect unconfirmed: no recorded owner for the remaining destination; check it manually")]
        return [(name, "disconnect unconfirmed: no recorded owned call identity; "
                 + ("room is no longer configured; " if name not in by_name else "")
                 + "check the room manually") for name in dict.fromkeys(device_names)]

    def sessions_snapshot(self):
        with self._lock:
            sessions = list(self._sessions.values())
        out = []
        # Bounded; the DB call log is the durable record.
        for s in sorted(sessions, key=lambda s: s.id,
                        reverse=True)[:SESSIONS_SNAPSHOT_LIMIT]:
            with self._lock:
                # Findings are shown only for a live session.
                live = not s.closing and s.state in LIVE_SESSION_STATES
                legs = [{
                    "device_name": leg.device_name, "state": leg.state,
                    "attempts": leg.attempts, "codec_call_id": leg.codec_call_id,
                    "redials": leg.redials,
                    "drop_count": leg.drop_count,
                    "pexip_verified": leg.pexip_verified,
                    "connected_at": leg.connected_at, "error": leg.error,
                    "note": leg.note,
                    "max_packet_loss_pct": leg.max_packet_loss_pct,
                    "quality_flag": leg.quality_flag,
                    "external": leg.is_external_leg,
                    "external_label": (describe(leg.external_destination,
                                                KIND_EXTERNAL)
                                       if leg.is_external_leg else None),
                    "dial_direction": leg.dial_direction,
                    "peer_destination": leg.peer_destination,
                    "peer_role": leg.peer_role,
                    "pexip_participant_id": leg.pexip_participant_id,
                    "stacked_calls": (self._stacked.findings(leg)
                                      if live else []),
                    # Whether Zoom has a Zoom-bound room in the meeting.
                    "zoom_far_end": (self.far_end.findings(s.id, leg.device_name)
                                if live and self.far_end is not None
                                else []),
                } for leg in s.legs]
                label = describe(s.destination, s.destination_kind)
                out.append({"id": s.id,
                            "destination": s.destination,
                            "created_at": s.created_at, "state": s.state,
                            "destination_kind": s.destination_kind,
                            "destination_label": label,
                            "dial_direction": s.dial_direction,
                            "transport": s.transport,
                            "legs": legs})
        return out

    # -- internals ----------------------------------------------------

    def _snapshot_leg(self, leg):
        return {
            "state": leg.state,
            "attempts": leg.attempts,
            "codec_call_id": leg.codec_call_id,
            "pexip_participant_id": leg.pexip_participant_id,
            "pexip_verified": leg.pexip_verified,
            "connected_at": leg.connected_at,
            "disconnected_at": leg.disconnected_at,
            "last_error": leg.error,
            "note": leg.note,
            "max_packet_loss_pct": leg.max_packet_loss_pct,
            "quality_flag": leg.quality_flag,
            "redials": leg.redials,
            "drop_count": leg.drop_count,
            "recovery_exhausted": leg.recovery_exhausted,
            "external_destination": leg.external_destination,
            "dial_direction": leg.dial_direction,
            "peer_destination": leg.peer_destination,
            "peer_role": leg.peer_role,
            "dropped_by_operator": leg.dropped_by_operator,
        }

    def _set_leg(self, leg, state, p2p_hold=False, **fields):
        """Write a leg's state and fields through to its row. `p2p_hold` is
        True only for the bell guard's hold, which any other write clears."""
        with self._lock:
            self._stacked.set_hold(leg, p2p_hold)
            if leg.drop_count is None:
                # Keep surviving legacy evidence before a board action or
                # recovery replaces its note. This remains a lower bound.
                leg.drop_count = recorded_drop_count(None, leg.note) or None
            leg.state = state
            for k, v in fields.items():
                setattr(leg, k, v)
            self._persist_leg(leg)

    def _persist_leg(self, leg):
        """Write the leg's row under _lock, so rows land in mutation order."""
        with self._lock:
            if leg.session_id is not None:
                self.db.calls.update_leg(leg.session_id, leg.device_name,
                                         **self._snapshot_leg(leg))

    def begin_stop(self):
        """Close admission before stopping the scheduler and other producers."""
        with self._lock:
            self._accepting = False
            for s in self._sessions.values():
                if not s.closing:
                    self._shutdown_sessions.add(s.id)
                s.closing = True

    def stop(self, timeout=10):
        """Stop admitting work, mark sessions closing, and drain workers."""
        self.begin_stop()
        return self.join_workers(timeout)

    def resume(self):
        """Resume a stopped owner only after its previous workers drained."""
        with self._lock:
            if self._accepting:
                return True
            if self._operations or any(t.is_alive() for t in self._workers):
                return False
            for sid in tuple(self._shutdown_sessions):
                session = self._sessions.get(sid)
                if session is not None and session.state != SESSION_DISCONNECT_FAILED:
                    # A stopped connect worker may have left "connecting"
                    # behind. Apply the same truthful interrupted-leg rules
                    # as process restart before monitoring resumes.
                    row = self.db.calls.session_detail(sid)
                    if row is not None:
                        self._restore_session(row)
            self._shutdown_sessions.clear()
            self._accepting = True
            return True

    def join_workers(self, timeout=10):
        """Drain admitted requests and background workers within `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            with self._drained:
                self._workers = [t for t in self._workers if t.is_alive()]
                if not self._workers and not self._operations:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0 or threading.current_thread() in self._operations:
                    return False
                workers = list(self._workers)
                if not workers:
                    self._drained.wait(remaining)
                    continue
            for thread in workers:
                if thread is not threading.current_thread():
                    thread.join(timeout=max(0, deadline - time.monotonic()))

    def _set_session_state(self, session, state, ended=False):
        with self._lock:
            session.state = state
            over = (state == SESSION_DISCONNECTED or (state == SESSION_FAILED and session.occurrence_id is None))
            if over:
                self._sessions.pop(session.id, None)
        self.db.calls.update_session_state(
            session.id, state,
            ended_at=datetime.now(timezone.utc).isoformat() if ended else None)
        if over:
            self._stacked.class_ended(session)

    def _record(self, device_name, kind, detail):
        self.db.fleet.record_event(device_name, datetime.now().isoformat(),
                                   kind, None, None, detail)

    def _run_connect(self, session, devices):
        """Dial every leg in parallel, then set the session state.

        Dialling starts at the bell, so one slow room must not delay the
        others.
        """
        if session.transport == "room_pair":
            from .fallback import connect_pair
            connect_pair(self, session, devices)
            return
        by_name = {d.name: d for d in devices}
        with ThreadPoolExecutor(max_workers=max(1, len(session.legs))) as pool:
            futures = [pool.submit(self._dial_safe, session, leg,
                                   None if leg.is_external_leg
                                   else by_name[leg.device_name])
                       for leg in session.legs]
            for future in futures:
                future.result()
        # Teardown may have ended the class mid-dial; its state is final.
        with session._recovery_lock:
            if session.closing:
                return
            self._set_session_state(session, _session_state_for(session.legs))
        self.log(f"Session {session.id}: {session.state}")
        if session.occurrence_id is None and session.state == SESSION_FAILED:
            self._run_disconnect(session)

    def _dial_safe(self, session, leg, dev):
        try:
            self._dial(session, leg, dev)
        except Exception as e:  # never let one leg kill the others
            self._set_leg_unless_closing(session, leg, LEG_FAILED,
                                         error=f"internal: {e}")
            self.log(f"Session {session.id}: internal error on "
                     f"{leg.device_name}: {e}")

    def _dial(self, session, leg, dev):
        """The start sequence for one leg: an external site (`dev` None) is
        dialled by Pexip; a room by its codec or by Pexip, after the bell guard."""
        if leg.is_external_leg:
            self._dial_via_pexip(session, leg, None)
            return
        if self._bell_guard(session, dev, leg) is not None:
            return      # adopted into the class, or held out of it
        if leg.dial_direction == DIAL_DIRECTION_PEXIP:
            self._dial_via_pexip(session, leg, dev)
            return
        self._dial_via_codec(session, leg, dev)

    def _dial_via_codec(self, session, leg, dev):
        for attempt in range(1, DIAL_ATTEMPTS + 1):
            if not self._set_leg_unless_closing(session, leg, LEG_DIALING,
                                                attempts=attempt):
                return
            self._record(dev.name, "dial_attempt",
                         f"session={session.id} dest={session.label} try={attempt}")
            try:
                result = self._dial_codec(session, dev)
            except CodecCommandError as e:
                self._fail_or_retry(session, leg, attempt, f"rejected: {e}")
                continue
            except Exception as e:
                self._fail_or_retry(session, leg, attempt, f"unreachable: {e}")
                continue
            if result is None:
                return

            # Persist the CallId before verifying: after a crash it is the
            # only record of a call to hang up.
            call_id = result.get("call_id")
            if not self._set_leg_unless_closing(
                    session, leg, LEG_DIALING, cleanup=True,
                    codec_call_id=call_id):
                return
            if self._verify_leg(session, dev, leg):
                if not self._set_connected_unless_closing(
                        session, leg,
                        connected_at=datetime.now(timezone.utc).isoformat(), error=None):
                    return
                self._record(dev.name, "dial_ok",
                             f"session={session.id} call_id={leg.codec_call_id} "
                             f"pexip_verified={leg.pexip_verified}")
                self.log(f"Session {session.id}: {dev.name} connected"
                         + ("" if leg.pexip_verified else " (unverified by Pexip)"))
                self._mute_on_connect(session, dev)
                return
            if not self._clear_unverified_codec_call(session, dev, leg):
                return
            self._fail_or_retry(session, leg, attempt,
                                "dialed but never connected")

        # Ended mid-dial: no fallback and no alert.
        if session.closing:
            return
        # Codec dialling is exhausted: try Pexip dial-out where the room has
        # a SIP URI and auto-answers.
        if self._dialout_eligible(dev, session):
            self._try_dialout_fallback(session, dev, leg)
            if session.closing:
                return

        if leg.state != LEG_CONNECTED:
            self._alert_leg_failed(session, dev, leg)

    def _mute_on_connect(self, session, dev):
        """Mute the room after a codec-placed call connects, if configured.
        A failed mute is recorded but never fails the leg."""
        if not dev.mute_on_connect:
            return
        try:
            self.codec.mute_microphones(dev)
        except Exception as e:
            self._record(dev.name, "mute_failed", f"session={session.id} {e}")
            self.log(f"Session {session.id}: could not mute {dev.name}: {e}")
            return
        self._record(dev.name, "muted_on_connect", f"session={session.id}")

    def _dial_via_pexip(self, session, leg, dev):
        """Have Pexip dial a leg into the class conference: a room (`dev`),
        with no fallback to codec dialling, or an external site (`dev` None).
        An ineligible room fails at once with an actionable error."""
        room = dev is not None
        if room:
            err = self._room_dialout_refusal(session, dev)
            if err:
                self._set_leg(leg, LEG_FAILED, error=err)
                self._record(dev.name, "dialout_fail",
                             f"session={session.id} {err}")
                self._alert_leg_failed(session, dev, leg)
                return
        events = _ROOM_EVENTS if room else _SITE_EVENTS
        # A room dialled by Pexip carries no codec call.
        connected = ({"codec_call_id": None,
                      "note": NOTE_PEXIP_DIALOUT} if room else {})
        for attempt in range(1, DIAL_ATTEMPTS + 1):
            if not self._set_leg_unless_closing(session, leg, LEG_DIALING,
                                                attempts=attempt):
                return
            if attempt > 1:
                # A dial whose response was lost may have joined anyway.
                try:
                    existing = self._live_participant(session,
                                                      self._hints(leg, dev))
                except Exception as e:
                    self._fail_or_retry(
                        session, leg, attempt,
                        f"re-dial held: Pexip lookup unavailable ({e})")
                    continue
                if existing is not None:
                    if not self._set_connected_unless_closing(
                            session, leg,
                            pexip_verified=True,
                            pexip_participant_id=existing.get("id"),
                            connected_at=datetime.now(timezone.utc).isoformat(),
                            error=None, **connected):
                        return
                    self._record(leg.device_name, events["ok"],
                                 f"session={session.id} already in the "
                                 f"conference pexip_participant_id="
                                 f"{leg.pexip_participant_id}")
                    self.log(f"Session {session.id}: {leg.device_name} was "
                             f"already in the class; not dialled again")
                    return
            self._record(leg.device_name, events["attempt"],
                         f"session={session.id} dest={session.label} try={attempt}")
            try:
                answered = self._pexip_dial(session, leg,
                                            self._dial_uri(leg, dev),
                                            guarded=True, pending=LEG_DIALING,
                                            **connected)
            except _DialOutError as e:
                self._fail_or_retry(session, leg, attempt,
                                    f"dial-out failed: {e}")
                continue
            if answered is None:
                return
            if answered:
                self._record(leg.device_name, events["ok"],
                             f"session={session.id} pexip_participant_id="
                             f"{leg.pexip_participant_id}")
                self.log(f"Session {session.id}: {leg.device_name} "
                         + ("connected via Pexip dial-out" if room else
                            f"joined via "
                            f"{describe(leg.external_destination, KIND_EXTERNAL)}"))
                return
            self._fail_or_retry(session, leg, attempt,
                                "dial-out placed but room did not answer"
                                if room else "dialled but never joined")

        if session.closing:     # ended mid-dial: no failure alert
            return
        if leg.state != LEG_CONNECTED:
            if room:
                self._record(dev.name, "dialout_fail",
                             f"session={session.id} {leg.error}")
                self._alert_leg_failed(session, dev, leg)
            else:
                self._alert_external_leg_failed(session, leg)

    def _room_dialout_refusal(self, session, dev):
        """Why Pexip cannot dial this room, or None."""
        if self.session_pexip(session) is None:
            return "Pexip is not configured for dial-out"
        if not (dev.sip_uri or "").strip():
            return f"{dev.name} has no SIP URI configured for Pexip dial-out"
        if not dev.auto_answer:
            return (f"{dev.name} does not auto-answer, cannot be dialed out "
                    f"from Pexip")
        return None

    @staticmethod
    def _dial_uri(leg, dev):
        """What Pexip dials for a leg: the room's SIP URI or the site's destination."""
        if leg.is_external_leg:
            return leg.external_destination
        return (dev.sip_uri or "").strip()

    def _pexip_dial(self, session, leg, uri, *, guarded, pending,
                    placed=None, on_placed=None, **connected):
        """Dial `uri` into the class conference from Pexip, wait for it to
        answer, and record the leg connected.

        `guarded` writes go through _set_leg_unless_closing (the start
        sequence), so a class that ended meanwhile hangs the call up; others
        write plainly (recovery holds the session's recovery lock). The
        placed call is written as `pending` with `placed` fields, then
        `on_placed(pid)` runs. Returns True when connected, False when not
        answered (the ringing dial-out is cleared), None when a guarded
        write was refused. Raises _DialOutError when dial_out fails.
        """
        room = not leg.is_external_leg

        def write(state, **fields):
            if guarded:
                return self._set_leg_unless_closing(session, leg, state,
                                                    cleanup=True, **fields)
            self._set_leg(leg, state, **fields)
            return True

        try:
            pid = self.session_pexip(session).dial_out(
                session.conference, uri,
                **({"role": ROOM_DIALOUT_ROLE} if room else {}))
        except Exception as e:
            raise _DialOutError(e) from e
        if not write(pending, pexip_participant_id=pid, **(placed or {})):
            return None
        if on_placed is not None:
            on_placed(pid)
        verified = (self._verify_dialout_leg(session, leg) if room
                    else self._verify_external_leg(session, leg))
        if verified:
            if not write(LEG_CONNECTED,
                         pexip_verified=True,
                         connected_at=datetime.now(timezone.utc).isoformat(), error=None,
                         **connected):
                return None
            return True
        if guarded and session.closing:
            self._set_leg_unless_closing(session, leg, pending, cleanup=True)
            return None
        if not self._clear_unanswered_dialout(session, leg):
            return None
        return False

    def _verify_external_leg(self, session, leg):
        """Poll Pexip, the only witness, until the site's participant answers."""
        deadline = self.monotonic() + VERIFY_TIMEOUT_SEC
        while self.monotonic() < deadline:
            if session.closing:
                return False
            participant = self._find_external_participant(session, leg)
            if participant is not None and participant.get("connect_time"):
                pid = participant.get("id")
                if pid:
                    leg.pexip_participant_id = pid
                return True
            self.sleep(VERIFY_POLL_SEC)
        return False

    def _find_external_participant(self, session, leg):
        """The Pexip participant for this site, or None (including on lookup failure).
        Matched by stored id, else by full URI then user part."""
        try:
            # After the first lookup there is an exact id to ask about.
            if leg.pexip_participant_id:
                return self.session_pexip(session).get_participant(leg.pexip_participant_id)
            return self.session_pexip(session).find_participant(session.conference,
                                               self._site_hints(leg))
        except Exception as e:
            self.log(f"Session {session.id}: Pexip lookup for "
                     f"{leg.device_name} unavailable ({e})")
            return None

    def _live_participant(self, session, hints, *, require_settled=False):
        """A connected participant matching `hints` already in the conference, or None.

        Asked before every re-dial so a leg is never dialled in twice.
        Raises when Pexip cannot be asked; the caller must then not dial.
        """
        client = self.session_pexip(session)
        if require_settled:
            participants = client.participants(session.conference)
            if not isinstance(participants, list):
                raise ValueError("interrupted dial has no complete participant list")
            matches = []
            for item in participants:
                if not isinstance(item, dict) or not item.get("id") or not any(
                        item.get(key) for key in ("remote_alias", "source_alias",
                                                  "destination_alias", "participant_alias",
                                                  "remote_address", "display_name")):
                    raise ValueError("interrupted dial has incomplete participant identity")
                if find_participant_by_identity([item], hints):
                    matches.append(item)
            if not matches:
                return None
            if len(matches) != 1 or not matches[0].get("connect_time"):
                raise ValueError("interrupted dial has pending or ambiguous participants")
            return matches[0]
        participant = client.find_participant(session.conference, hints)
        if participant and participant.get("connect_time"):
            return participant
        return None

    def _hints(self, leg, dev):
        """How a leg's participant is recognised on Pexip."""
        return (self._site_hints(leg) if leg.is_external_leg
                else self._room_hints(dev))

    def _alert_external_leg_failed(self, session, leg):
        """Alert that a far-end site did not join, worded as not ours to fix."""
        self._record(leg.device_name, "external_dial_fail",
                     f"session={session.id} {leg.error}")
        self.log(f"ALERT-WORTHY Session {session.id}: external site "
                 f"{leg.device_name} did not join — {leg.error}")
        if self.alerter:
            self.alerter.notify(
                "External Site Did Not Join",
                f"{leg.device_name} did not join {session.label}: {leg.error}. "
                f"The class is running; the far end is not ours to fix.",
                severity=SEV_WARNING, occurrence_id=session.occurrence_id)

    def _dialout_eligible(self, dev, session):
        # Pexip can only pull a room into a conference it hosts.
        return (self.session_pexip(session) is not None
                and not session.is_external
                and bool((dev.sip_uri or "").strip())
                and dev.auto_answer)

    def _try_dialout_fallback(self, session, dev, leg):
        self.log(f"Session {session.id}: {dev.name} failed all dial attempts, "
                 f"trying Pexip dial-out fallback")
        # Dialing, not FAILED, while the dial-out is out, so the board offers
        # no button that would overwrite the participant id being polled.
        if not self._set_leg_unless_closing(session, leg, LEG_DIALING):
            return
        try:
            # Verified through Pexip, not the codec.
            answered = self._pexip_dial(
                session, leg, dev.sip_uri, guarded=True, pending=LEG_DIALING,
                codec_call_id=None, note=NOTE_PEXIP_DIALOUT)
            if answered is None:
                return
            if answered:
                self._record(dev.name, "dial_fallback_ok",
                             f"session={session.id} pexip_participant_id="
                             f"{leg.pexip_participant_id}")
                self.log(f"Session {session.id}: {dev.name} connected via fallback dial-out")
            else:
                self._set_leg_unless_closing(
                    session, leg, LEG_FAILED,
                    error="fallback dial-out failed to verify")
                self._record(dev.name, "dial_fallback_fail", f"session={session.id}")
        except Exception as e:
            self._set_leg_unless_closing(session, leg, LEG_FAILED,
                                         error=f"fallback dial-out error: {e}")
            self._record(dev.name, "dial_fallback_error", f"session={session.id} {e}")

    def _verify_dialout_leg(self, session, leg):
        """Poll Pexip until the participant we dialled has a connect_time.

        Not the codec: a dial-out usually rescues a codec whose own dial (or
        API) failed, so the codec cannot vouch for it.
        """
        deadline = self.monotonic() + VERIFY_TIMEOUT_SEC
        while self.monotonic() < deadline:
            if session.closing:
                return False
            try:
                participant = self.session_pexip(session).get_participant(leg.pexip_participant_id)
            except Exception:
                participant = None
            if participant is not None and participant.get("connect_time"):
                return True
            self.sleep(VERIFY_POLL_SEC)
        return False

    def _set_connected_unless_closing(self, session, leg, *, cleanup=True, **fields):
        """Record a start-sequence leg as connected unless the class has ended."""
        return self._set_leg_unless_closing(session, leg, LEG_CONNECTED,
                                            cleanup=cleanup, **fields)

    def _set_leg_unless_closing(self, session, leg, state, *, cleanup=False,
                                **fields):
        """Write a start-sequence leg unless the class has ended; return whether written.

        Checked under teardown's lock. `cleanup` retains and hangs up a call
        this leg placed when its response arrived after the teardown sweep.
        """
        with session._recovery_lock:
            if not session.closing:
                self._set_leg(leg, state, **fields)
                return True
            if cleanup and self._stopping(session):
                # A service stop is not the bell: keep the placed call's
                # identity for restart or resume to adopt. Cleaning it up
                # would hang up every leg of a live class (2.17.2).
                self._set_leg(leg, state, **fields)
            elif cleanup:
                self._clean_late_call(session, leg, fields)
        return False

    def _stopping(self, session):
        """Closing only because the service is stopping, not torn down."""
        with self._lock:
            return session.id in self._shutdown_sessions

    def _clean_late_call(self, session, leg, fields):
        """Retain a late dial response before attempting its exact cleanup.

        Caller holds the recovery lock. The room may already belong to a
        newer class, and a missing CallId must never cause DisconnectAll.
        """
        with self._lock:
            saved = self._snapshot_leg(leg)
            for name in ("codec_call_id", "pexip_participant_id"):
                if name in fields:
                    saved[name] = fields[name]
            saved.update(state=LEG_FAILED, disconnected_at=None,
                         last_error="late call cleanup is unconfirmed")
            if not (saved["codec_call_id"] or saved["pexip_participant_id"]):
                saved["note"] = NOTE_LATE_UNIDENTIFIED
            self.db.calls.retain_cleanup_leg(session.id, leg.device_name, **saved)
            for name, value in saved.items():
                setattr(leg, "error" if name == "last_error" else name, value)
            session.state = SESSION_DISCONNECT_FAILED
            self._sessions[session.id] = session
        failures = self._run_disconnect(session, owned_only=True)
        if not any(name == leg.device_name for name, _error in failures):
            self._set_leg(leg, LEG_DISCONNECTED,
                          disconnected_at=datetime.now(timezone.utc).isoformat(), error=None)
        if failures:
            joined = "; ".join(f"{name}: {error}" for name, error in failures)
            for name, error in failures:
                self._record(name, "teardown_failed", f"session={session.id} {error}")
            self.log(f"Session {session.id}: late call cleanup failed: {joined}")
            if self.alerter:
                self.alerter.notify(
                    "Auto-Disconnect Failed",
                    f"A call completed after {session.label} ended; cleanup is "
                    f"unconfirmed: {joined}. Retry cleanup or check the rooms are off air.",
                    severity=SEV_CRITICAL,
                    occurrence_id=session.occurrence_id)

    def _clear_unanswered_dialout(self, session, leg):
        """Clear the exact unanswered participant or retain its cleanup owner."""
        if not leg.pexip_participant_id:
            return True
        try:
            dev = next((dev for dev in self.session_config(session).devices
                        if dev.name == leg.device_name), None)
            # Pull-in may still retain an earlier codec ID. This command
            # owns only the new unanswered participant, not that codec call.
            with self._lock:
                pending = replace(leg, codec_call_id=None)
            self._hangup_owned_leg(session, dev, pending)
            return True
        except Exception as exc:
            self._set_leg(leg, LEG_FAILED, recovery_exhausted=True,
                          note=NOTE_CLEANUP_REQUIRED,
                          error=f"unanswered participant cleanup is unconfirmed: {exc}")
            return False

    def _clear_unverified_codec_call(self, session, dev, leg):
        """Finish owned cleanup before retrying a call that did not verify.

        Teardown cannot complete between this closing check and dispatch,
        and another session cannot dial through the room command lease.
        A failed cleanup retains its identity instead of replacing it with
        the next attempt's CallId.
        """
        with session._recovery_lock:
            if session.closing:
                if self._stopping(session):
                    # Service stop: restart re-checks this unverified call.
                    self._persist_leg(leg)
                else:
                    self._clean_late_call(session, leg, {})
                return False
            try:
                self._hangup_owned_leg(session, dev, leg)
            except Exception as e:
                self._set_leg(leg, LEG_FAILED,
                              note=NOTE_CLEANUP_REQUIRED,
                              error=f"unverified call cleanup failed: {e}")
                return False
            # A queued End must not sweep an ID whose cleanup just
            # completed after the codec has made it available for reuse.
            self._set_leg(leg, leg.state, codec_call_id=None,
                          pexip_participant_id=None)
            return True

    def _alert_leg_failed(self, session, dev, leg):
        """Alert once, after every recovery path for the leg has been tried."""
        self._record(dev.name, "dial_fail", f"session={session.id} {leg.error}")
        self.log(f"ALERT-WORTHY Session {session.id}: {dev.name} FAILED — {leg.error}")
        if self.alerter:
            self.alerter.notify(
                "Call Failed",
                f"{dev.name} failed to dial {session.label}: {leg.error}",
                severity=SEV_CRITICAL, device_name=dev.name,
                occurrence_id=session.occurrence_id)

    def _fail_or_retry(self, session, leg, attempt, error):
        if attempt < DIAL_ATTEMPTS:
            if self._set_leg_unless_closing(session, leg, LEG_RETRYING,
                                            error=error):
                self.sleep(DIAL_RETRY_DELAY_SEC)
        else:
            self._set_leg_unless_closing(session, leg, LEG_FAILED, error=error)

    def _verify_leg(self, session, dev, leg):
        """Poll until the codec reports the call Connected, within a monotonic deadline.
        Returns True when codec-connected; `pexip_verified` records Pexip's view."""
        deadline = self.monotonic() + VERIFY_TIMEOUT_SEC
        while self.monotonic() < deadline:
            if session.closing:
                return False
            try:
                xml, _proto, _lat = self.codec.fetch_status_xml(dev)
                parsed = CodecClient.parse_status(xml)
            except Exception:
                self.sleep(VERIFY_POLL_SEC)
                continue
            call = self._matching_call(parsed, session.destination)
            if call is not None and (call.get("status") or "").lower() == "connected":
                leg.pexip_verified = self._pexip_confirm(session, dev, leg)
                return True
            self.sleep(VERIFY_POLL_SEC)
        return False

    @staticmethod
    def _matching_call(parsed, destination):
        """The parsed call whose remote has the destination's user part, or None.

        Matched exactly, since numeric aliases nest as substrings.
        """
        if looks_like_zoom_crc(destination):
            return next((call for call in parsed.get("calls") or []
                         if zoom_call_matches(call.get("remote"), destination)), None)
        want_user = destination.lower().removeprefix("sip:").split("@")[0]
        for call in parsed.get("calls") or []:
            got = (call.get("remote") or "").lower().removeprefix("sip:")
            if got and got.split("@")[0] == want_user:
                return call
        return None

    def _pexip_confirm(self, session, dev, leg):
        # Pexip is not in a call on an external bridge.
        if self.session_pexip(session) is None or session.is_external:
            return False
        conference = session.conference
        # Ask by the stored participant id when we have one; guess by
        # aliases only for a codec-dialled leg.
        try:
            if leg.pexip_participant_id:
                return self.session_pexip(session).get_participant(leg.pexip_participant_id) is not None
            participant = self.session_pexip(session).find_participant(
                conference, self._room_hints(dev))
        except Exception as e:
            self.log(f"Session {session.id}: Pexip verify unavailable ({e})")
            return False
        if participant is None:
            return False
        # Only fills in a missing id; a known id is never replaced.
        leg.pexip_participant_id = participant.get("id")
        return True

    # -- mid-class recovery -------------------------------------------

    @_admitted
    def monitor_session(self, session_id, background=True, ends_in_sec=None):
        """Re-dial legs that dropped and keep retrying legs that never joined.

        `ends_in_sec` refreshes the session's end. Returns at once when
        backgrounded (the default).
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None and ends_in_sec is not None:
                session.ends_at_mono = self._end_on_clock(ends_in_sec)
            if session is None or session.closing or not self._accepting:
                return {"recovered": [], "lost": []}
            if session_id in self._monitor_in_flight:
                return None if background else {"recovered": [], "lost": []}
            self._monitor_in_flight.add(session_id)
        if background:
            try:
                self._spawn(self._monitor_once, f"SentinelMonitor-{session_id}",
                            args=(session,))
            except BaseException:
                with self._lock:
                    self._monitor_in_flight.discard(session_id)
                raise
            return None
        return self._monitor_once(session)

    def _monitor_once(self, session):
        try:
            return self._run_monitor(session)
        finally:
            with self._lock:
                self._monitor_in_flight.discard(session.id)

    def _run_monitor(self, session):
        with session._recovery_lock:
            if session.closing:
                return {"recovered": [], "lost": []}
            if session.transport == "room_pair":
                from .fallback import monitor_pair
                return monitor_pair(self, session)
            return self._monitor_open_session(session)

    def _monitor_open_session(self, session):
        recovered, lost = [], []
        if session.state == SESSION_CONNECTING:
            # The start sequence is still dialling; a pass now would race it.
            return {"recovered": recovered, "lost": lost}
        for leg in list(session.legs):
            if session.closing:
                # Teardown has started; stop.
                break
            if leg.state != LEG_CONNECTED:
                # Only a connected leg's readings count as consecutive.
                self._stacked.forget_pending(leg)
            dev = None
            if not leg.is_external_leg:
                dev = next((d for d in self.session_config(session).devices
                            if d.name == leg.device_name), None)
                if dev is None:
                    continue
            try:
                self._monitor_leg(session, leg, dev, recovered, lost)
            except Exception as e:      # one bad leg must not stop the rest
                self.log(f"Session {session.id}: monitor error on "
                         f"{leg.device_name}: {e}")

        new_state = _session_state_for(session.legs)
        self._set_session_state(session, new_state,
                                ended=(new_state == SESSION_DISCONNECTED))
        if session.occurrence_id is None and session.state == SESSION_FAILED and all(leg.recovery_exhausted or leg.state in TERMINAL_LEG_STATES for leg in session.legs):
            self._run_disconnect(session)
        return {"recovered": recovered, "lost": lost}

    def _monitor_leg(self, session, leg, dev, recovered, lost):
        """One leg's monitor pass: re-dial a drop, retry a leg not yet in.
        A room's evidence is its codec (or Pexip, for a Pexip-dialled room);
        an external site's (`dev` None) is Pexip."""
        if leg.state == LEG_CONNECTED:
            dropped, parsed = self._leg_has_dropped(session, dev, leg)
            if not dropped:
                if not leg.is_external_leg:
                    # Pexip may confirm the participant only after dial time.
                    self._recheck_verification(session, dev, leg)
                    self._stacked.check_room(session, dev, leg, parsed)
                return
            self._stacked.forget_pending(leg)
            if not session.auto_reconnect or self._near_end_of_class(session):
                # Auto-reconnect off, or the last minutes: the leg left;
                # record it and do not chase it.
                self._note_left_early(session, leg)
                return
            events = _SITE_EVENTS if leg.is_external_leg else _ROOM_EVENTS
            self._note_drop(session, leg, events["drop"])
            if self._recover_leg(session, dev, leg):
                recovered.append(leg.device_name)
            else:
                lost.append(leg.device_name)
        elif leg.state in (LEG_FAILED, LEG_RETRYING):
            # A leg still out in the last minutes is left for teardown.
            if (self._due_for_retry(leg)
                    and not self._near_end_of_class(session)
                    and self._recover_leg(session, dev, leg)):
                recovered.append(leg.device_name)

    def _external_leg_has_dropped(self, session, leg):
        """True only when Pexip positively says the participant is gone.

        Asks by participant id when the leg has one, else by identity in the
        conference listing. An unreachable node is not a drop.
        """
        if leg.pexip_participant_id:
            try:
                participant = self.session_pexip(session).get_participant(
                    leg.pexip_participant_id)
            except Exception:
                return False
            return participant is None
        try:
            participants = self.session_pexip(session).participants(session.conference)
        except Exception:
            return False
        return find_participant_by_identity(
            participants, self._site_hints(leg)) is None

    def _budget_exhausted(self, session, leg, lost_title,
                          severity=SEV_WARNING, alert_device=None):
        """True when a dropped leg has spent MIDCALL_REDIAL_ATTEMPTS; fails and alerts once.

        A leg that never connected is never exhausted: it retries until the
        class ends.
        """
        ever_connected = leg.connected_at is not None
        if not ever_connected or leg.redials < MIDCALL_REDIAL_ATTEMPTS:
            return False
        if not leg.recovery_exhausted:
            leg.recovery_exhausted = True
            self._set_leg(leg, LEG_FAILED,
                          error=f"gave up after {leg.redials} re-dial attempts",
                          note=NOTE_DROPPED)
            self.log(f"ALERT-WORTHY Session {session.id}: {leg.device_name} "
                     f"could not be brought back into the class")
            if self.alerter:
                self.alerter.notify(
                    lost_title,
                    f"{leg.device_name} dropped out of {session.label} and "
                    f"{leg.redials} re-dial attempts failed. The class is "
                    f"continuing without it.",
                    severity=severity, device_name=alert_device,
                    occurrence_id=session.occurrence_id)
        return True

    def _leg_has_dropped(self, session, dev, leg):
        """(dropped, parsed): dropped only when the evidence positively shows the leg gone.

        An external site's evidence is Pexip. For a room an unreachable codec
        is not a drop, and a held (OnHold) class call still counts as live.
        `parsed` is the codec status, the exception its read raised, or None
        when Pexip settled the question without the codec.
        """
        if leg.is_external_leg:
            return self._external_leg_has_dropped(session, leg), None
        if leg.dial_direction == DIAL_DIRECTION_PEXIP and self.session_pexip(session) is not None and leg.pexip_participant_id:
            try:
                participant = self.session_pexip(session).get_participant(leg.pexip_participant_id)
                if participant is None:
                    return True, None
                if participant.get("connect_time"):
                    return False, None
            except Exception:
                pass

        try:
            xml, _proto, _lat = self.codec.fetch_status_xml(dev)
            parsed = CodecClient.parse_status(xml)
        except Exception as e:
            return False, e
        call = self._matching_call({"calls": live_calls(parsed)},
                                   session.destination)
        return call is None, parsed

    def _recheck_verification(self, session, dev, leg):
        """Re-ask Pexip about a connected leg it could not confirm at dial time.

        Bounded by VERIFY_RECHECK_ATTEMPTS; logs only when the leg flips to
        verified.
        """
        if leg.pexip_verified or leg.verify_rechecks >= VERIFY_RECHECK_ATTEMPTS:
            return
        leg.verify_rechecks += 1
        if not self._pexip_confirm(session, dev, leg):
            return
        self._set_leg(leg, leg.state, pexip_verified=True)
        self.log(f"Session {session.id}: {leg.device_name} confirmed by Pexip "
                 f"on monitor pass {leg.verify_rechecks}")

    @staticmethod
    def _room_hints(dev):
        sip_uri = (dev.sip_uri or "").strip()
        return [sip_uri, sip_uri.split("@")[0], dev.ip]

    @staticmethod
    def _site_hints(leg):
        dest = leg.external_destination or ""
        return [dest, dest.split("@")[0]]

    def _note_drop(self, session, leg, event):
        """Record a mid-class drop as `event` and queue the leg for re-dial."""
        self._record(leg.device_name, event,
                     f"session={session.id} after {leg.connected_at}")
        self.log(f"Session {session.id}: {leg.device_name} "
                 + ("left the call" if leg.is_external_leg
                    else "dropped out of the call"))
        self._set_leg(leg, LEG_RETRYING,
                      disconnected_at=datetime.now(timezone.utc).isoformat(),
                      drop_count=recorded_drop_count(leg.drop_count, leg.note) + 1,
                      note=NOTE_DROPPED)

    def _note_left_early(self, session, leg):
        """Record a leg that left with auto-reconnect off or in the last minutes.

        LEG_DISCONNECTED with dropped_by_operator set: no re-dial, no alert,
        and it does not degrade the class.
        """
        if not session.auto_reconnect:
            detail, note = "auto-reconnect off", "left early (auto-reconnect off)"
            why = "auto-reconnect is off for this class"
        else:
            detail = note = "left near end of class"
            why = (f"in the last {END_OF_CLASS_NO_REDIAL_SEC // 60} minutes "
                   f"of class")
        self._record(leg.device_name, "left_early",
                     f"session={session.id} {detail}")
        self.log(f"Session {session.id}: {leg.device_name} left the call; "
                 f"{why}, not re-dialling")
        self._set_leg(leg, LEG_DISCONNECTED,
                      disconnected_at=datetime.now(timezone.utc).isoformat(),
                      drop_count=recorded_drop_count(leg.drop_count, leg.note) + 1,
                      note=note, dropped_by_operator=True)

    def _end_on_clock(self, ends_in_sec):
        """A class end `ends_in_sec` from now on the monotonic clock; None stays None."""
        if ends_in_sec is None:
            return None
        return self.monotonic() + ends_in_sec

    def _near_end_of_class(self, session):
        """Whether the class is in its last END_OF_CLASS_NO_REDIAL_SEC; never without an end."""
        return (session.ends_at_mono is not None
                and session.ends_at_mono - self.monotonic()
                <= END_OF_CLASS_NO_REDIAL_SEC)

    def _due_for_retry(self, leg):
        if leg.last_recovery_at is None:
            return True
        return (self.monotonic() - leg.last_recovery_at) >= FAILED_LEG_RETRY_SEC

    def _recover_leg(self, session, dev, leg, adopt_existing=True):
        """One re-dial attempt for a room, or an external site (`dev` None).

        A leg that connected then dropped is bounded by
        MIDCALL_REDIAL_ATTEMPTS; one that never connected retries every
        FAILED_LEG_RETRY_SEC until the class ends. Unless `adopt_existing` is
        False (board Re-dial), the bell guard runs first for a room not yet
        joined, and a Pexip-dialled leg already in the conference is adopted
        (an unreadable Pexip holds the dial).
        """
        if session.closing:
            return False    # teardown is already underway on another thread
        if leg.note == NOTE_CLEANUP_REQUIRED:
            try:
                self._hangup_owned_leg(session, dev, leg)
            except Exception as exc:
                self._set_leg(leg, LEG_FAILED, error=f"owned cleanup remains unconfirmed: {exc}")
                return False
            self._set_leg(leg, leg.state, codec_call_id=None, pexip_participant_id=None,
                          note=None, recovery_exhausted=False)
        room = not leg.is_external_leg
        pexip_dialled = (not room
                         or (leg.dial_direction == DIAL_DIRECTION_PEXIP
                             and not session.is_external))
        if room:
            exhausted = self._budget_exhausted(
                session, leg, "Room Lost From Class", severity=SEV_CRITICAL,
                alert_device=leg.device_name)
        else:
            exhausted = self._budget_exhausted(
                session, leg, "External Site Lost From Class")
        if exhausted:
            return False
        if leg.recovery_check_required:
            # Even an explicit board retry must first settle the interrupted
            # command. A missing response is not evidence that it failed.
            adopt_existing = True
            if room and not pexip_dialled:
                with self._room_command(dev):
                    if session.closing:
                        return False
                    settled = self._stacked.recover_interrupted(session, dev, leg)
                if settled is not None:
                    leg.last_recovery_at = self.monotonic()
                    if settled:
                        leg.recovery_check_required = False
                    return settled
                leg.recovery_check_required = False
        if (room and adopt_existing and leg.connected_at is None
                and not leg.recovery_check_required):
            settled = self._bell_guard(session, dev, leg)
            if settled is not None:
                if not settled:
                    # Look again on the never-joined cadence.
                    leg.last_recovery_at = self.monotonic()
                return settled
        events = _ROOM_EVENTS if room else _SITE_EVENTS
        # A room dialled by Pexip carries no codec call.
        no_codec_call = {"codec_call_id": None} if room else {}
        if adopt_existing and pexip_dialled \
                and (not room or self.session_pexip(session) is not None):
            try:
                existing = self._live_participant(session,
                                                  self._hints(leg, dev),
                                                  require_settled=leg.recovery_check_required)
            except Exception as e:
                self._set_leg(leg, LEG_RETRYING,
                              error=f"re-dial held: Pexip lookup unavailable ({e})")
                self.log(f"Session {session.id}: not re-dialling "
                         f"{leg.device_name} — cannot check the conference ({e})")
                return False
            leg.recovery_check_required = False
            if existing is not None:
                self._set_leg(leg, LEG_CONNECTED, pexip_verified=True,
                              pexip_participant_id=existing.get("id"),
                              connected_at=datetime.now(timezone.utc).isoformat(),
                              disconnected_at=None, error=None,
                              note=f"{NOTE_RECOVERED} (already in the conference)",
                              **no_codec_call)
                self._record(leg.device_name, events["recovered"],
                             f"session={session.id} already in the conference "
                             f"pexip_participant_id={existing.get('id')}")
                self.log(f"Session {session.id}: {leg.device_name} is still in "
                         f"the class; adopted its participant, not re-dialled")
                return True

        leg.redials += 1
        leg.last_recovery_at = self.monotonic()
        # No error while the re-dial is out; the board reads that as in flight.
        self._set_leg(leg, LEG_RETRYING, note=f"re-dial {leg.redials}",
                      error=None)

        # A Pexip-dialled leg is re-dialled by Pexip, never by the codec.
        if pexip_dialled:
            if room and self.session_pexip(session) is None:
                self._set_leg(leg, LEG_RETRYING,
                              error="Pexip is not configured for dial-out")
                return False
            self._record(leg.device_name, events["redial"],
                         f"session={session.id} attempt={leg.redials}")
            try:
                answered = self._pexip_dial(
                    session, leg, self._dial_uri(leg, dev), guarded=False,
                    pending=LEG_RETRYING, placed=no_codec_call,
                    disconnected_at=None,
                    note=f"{NOTE_RECOVERED} (re-dial {leg.redials})")
            except _DialOutError as e:
                self._set_leg(leg, LEG_RETRYING,
                              error=(f"dial-out re-dial failed: {e}" if room
                                     else f"re-dial failed: {e}"))
                return False
            if answered is None:
                return False
            if answered:
                self._record(leg.device_name, events["recovered"],
                             f"session={session.id}")
                self.log(f"Session {session.id}: {leg.device_name} is back in "
                         f"the class" + (" via Pexip dial-out" if room else ""))
                return True
            self._set_leg(leg, LEG_RETRYING,
                          error=("dial-out re-dial did not connect" if room
                                 else "re-dial did not join"))
            return False

        self._record(dev.name, "mid_call_redial",
                     f"session={session.id} attempt={leg.redials}")
        try:
            result = self._dial_codec(session, dev)
        except Exception as e:
            self._set_leg(leg, LEG_RETRYING, error=f"re-dial failed: {e}")
            return False
        if result is None:
            return False

        # A fresh codec call: any held participant id belongs to the old leg.
        if not self._set_leg_unless_closing(
                session, leg, LEG_RETRYING, cleanup=True,
                codec_call_id=result.get("call_id"), pexip_participant_id=None):
            return False
        if self._verify_leg(session, dev, leg):
            if not self._set_connected_unless_closing(
                    session, leg, connected_at=datetime.now(timezone.utc).isoformat(),
                    disconnected_at=None, error=None,
                    note=f"{NOTE_RECOVERED} (re-dial {leg.redials})"):
                return False
            self._record(dev.name, "mid_call_recovered", f"session={session.id}")
            self.log(f"Session {session.id}: {dev.name} is back in the class")
            self._mute_on_connect(session, dev)
            return True

        if self._clear_unverified_codec_call(session, dev, leg):
            self._set_leg_unless_closing(session, leg, LEG_RETRYING,
                                        error="re-dial did not connect")
        return False

    # -- per-leg controls (class board) -------------------------------

    def _session_and_leg(self, session_id, device_name):
        with self._lock:
            self._require_accepting()
            session = self._sessions.get(session_id)
        if session is None:
            raise ValueError(f"unknown session: {session_id}")
        if session.transport == "room_pair":
            raise ValueError("room-pair fallback uses whole-class controls; review fallback or return to normal")
        if session.state == SESSION_CONNECTING:
            raise ValueError("class start is still in progress; wait before changing its legs")
        leg = next((candidate for candidate in session.legs if candidate.device_name == device_name), None)
        if leg is None:
            raise ValueError(f"{device_name} is not in session {session_id}")
        if leg.is_external_leg:
            # An external site has no device.
            return session, leg, None
        dev = next((d for d in self.session_config(session).devices if d.name == device_name), None)
        if dev is None:
            raise ValueError(f"unknown device: {device_name}")
        return session, leg, dev

    @_admitted
    def redial_leg(self, session_id, device_name, background=True, direction=None):
        """Operator-driven re-dial; resets the automatic attempt budget."""
        session, leg, dev = self._session_and_leg(session_id, device_name)

        def direction_change_unresolved():
            return (leg.recovery_check_required and not leg.is_external_leg
                    and direction in (DIAL_DIRECTION_PEXIP, DIAL_DIRECTION_CODEC)
                    and direction != leg.dial_direction)

        direction_error = "Settle the interrupted call before changing its dial direction."
        # This is only an immediate validation snapshot. A background control
        # must not wait on monitor I/O; its worker checks again under the lock.
        if direction_change_unresolved():
            raise ValueError(direction_error)
        if direction == DIAL_DIRECTION_PEXIP and session.is_external \
                and not leg.is_external_leg:
            raise ValueError(
                "This call is on an external bridge, which Pexip cannot "
                "dial a room into. Re-dial from the codec instead.")

        def run():
            with session._recovery_lock:
                if session.closing:
                    return
                if direction_change_unresolved():
                    self._set_leg(leg, leg.state, error=direction_error)
                    return
                run_recovery()

        def run_recovery():
            if direction in (DIAL_DIRECTION_PEXIP, DIAL_DIRECTION_CODEC) \
                    and not leg.is_external_leg:
                self._set_leg(leg, leg.state, dial_direction=direction)
            # Written through so a restart does not restore the leg as dropped.
            self._set_leg(leg, leg.state, redials=0, recovery_exhausted=False,
                          last_recovery_at=None, dropped_by_operator=False,
                          p2p_hold=self._stacked.holding(leg))
            try:
                # An external site is not hung up first: the stale leg is
                # left for the conference teardown and a fresh dial-out placed.
                if not leg.is_external_leg and leg.state == LEG_CONNECTED:
                    self._hangup_leg(session, dev, leg)
                self._recover_leg(session, dev, leg, adopt_existing=False)
                self._set_session_state(session, _session_state_for(session.legs))
            except Exception as e:
                self.log(f"Session {session_id}: manual re-dial of {device_name} "
                         f"failed ({e})")

        if background:
            self._spawn(run, f"SentinelRedial-{session_id}")
        else:
            run()
        return True

    @_admitted
    def disconnect_leg(self, session_id, device_name, background=False):
        """Drop one room without ending the class."""
        session, leg, dev = self._session_and_leg(session_id, device_name)
        if leg.is_external_leg:
            # Dropping works through the room's codec, and a dialled-out
            # site has none; per-participant drop is not wired in here.
            raise ValueError(
                f"{device_name} joined through an external bridge and cannot "
                f"be dropped from here — end the class, or have the far end "
                f"leave.")

        def run():
            # Under the monitor's lock, so the hang-up is not read as a drop.
            with session._recovery_lock:
                if session.closing:
                    return
                run_drop()

        def run_drop():
            try:
                self._hangup_leg(session, dev, leg)
                self._set_leg(leg, LEG_DISCONNECTED,
                              disconnected_at=datetime.now(timezone.utc).isoformat(),
                              note="disconnected from the class board",
                              dropped_by_operator=True)
                self._record(dev.name, "disconnect", f"session={session.id} manual")
                new_state = _session_state_for(session.legs)
                self._set_session_state(session, new_state, ended=(new_state == SESSION_DISCONNECTED))
            except Exception as e:
                self.log(f"Session {session_id}: manual disconnect of {device_name} "
                         f"failed ({e})")

        if background:
            self._spawn(run, f"SentinelDisconnect-{session_id}-{device_name}")
            return True
        else:
            run()
            return True

    @_admitted
    def dialout_leg(self, session_id, device_name, background=False):
        """"Pull room in": have Pexip dial the room into the class."""
        session, leg, dev = self._session_and_leg(session_id, device_name)
        if self.session_pexip(session) is None:
            raise ValueError("Pexip is not configured; dial-out is unavailable")
        if leg.is_external_leg:
            raise ValueError(
                f"{device_name} is already dialled by Pexip — use Re-dial.")
        if session.is_external:
            raise ValueError(
                "This call is on an external bridge, which Pexip cannot dial "
                "a room into. Use Re-dial to have the room dial in itself.")
        if not (dev.sip_uri or "").strip():
            raise ValueError(f"{device_name} has no sip_uri to dial")

        pid_holder = [None]
        # What the operator saw when they clicked.
        was_connected = leg.state == LEG_CONNECTED

        def run():
            # Under the monitor's lock, so a monitor pass and Pull in cannot
            # both ring the room.
            with session._recovery_lock:
                if session.closing:
                    return
                if not was_connected and leg.state == LEG_CONNECTED:
                    # The monitor brought it back while this waited.
                    self.log(f"Session {session_id}: {device_name} is already "
                             f"back in the class; Pull in not placed")
                    return
                # Back into the class's health, with a fresh budget, written through.
                self._set_leg(leg, leg.state, redials=0,
                              recovery_exhausted=False,
                              dropped_by_operator=False,
                              p2p_hold=self._stacked.holding(leg))
                run_pull()

        def run_pull():
            def placed(pid):
                pid_holder[0] = pid
                # Stamp recovery so the monitor does not codec-dial the room
                # Pexip is already ringing.
                leg.last_recovery_at = self.monotonic()
                self._record(dev.name, "dialout_pull", f"session={session.id} pid={pid}")
                self._set_session_state(session, _session_state_for(session.legs))

            try:
                answered = self._pexip_dial(
                    session, leg, dev.sip_uri, guarded=False,
                    pending=LEG_RETRYING,
                    placed={"note": "Pexip dialling the room", "error": None},
                    on_placed=placed, codec_call_id=None, disconnected_at=None,
                    note="pulled in — Pexip dialled the room")
                pid = pid_holder[0]
                if answered is None:
                    self._set_session_state(session, _session_state_for(session.legs))
                    return
                if answered:
                    self._record(dev.name, "dialout_pull_ok",
                                 f"session={session.id} pid={pid}")
                else:
                    # Unanswered: the ringing participant is cleared and the
                    # leg left to the monitor.
                    self._set_leg(leg, leg.state,
                                  error="dial-out placed but the room did not answer")
                    self._record(dev.name, "dialout_pull_fail",
                                 f"session={session.id} pid={pid}")
                self._set_session_state(session, _session_state_for(session.legs))
            except Exception as e:
                self.log(f"Session {session_id}: dial-out of {device_name} "
                         f"failed ({e})")

        if background:
            self._spawn(run, f"SentinelDialout-{session_id}-{device_name}")
            return True
        else:
            run()
            return pid_holder[0]

    # -- quality ------------------------------------------------------

    @_admitted
    def sample_quality(self, session_id, background=False):
        """Read packet loss for a session's connected room legs.

        A leg Pexip holds is read from Pexip's media stats; any other room
        leg (codec-dialled, direct to Zoom, or no Pexip at all) from the
        codec's own counters (#569). Records each leg's worst packet loss
        and flags it degraded after QUALITY_SUSTAINED_SAMPLES consecutive
        breaches; no reading is unknown. Returns the degraded names, or None
        with `background=True` (one pass per session; degraded_legs() reads
        the result).
        """
        if background:
            with self._lock:
                self._require_accepting()
                if session_id in self._quality_in_flight:
                    return None
                self._quality_in_flight.add(session_id)
            try:
                self._spawn(self._run_quality_sample,
                            f"SentinelQuality-{session_id}", args=(session_id,))
            except BaseException:
                with self._lock:
                    self._quality_in_flight.discard(session_id)
                raise
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            legs = list(session.legs) if session else []
        if not session:
            return []

        degraded = []
        for leg in legs:
            if session.closing:
                break       # teardown or stop(), which joins this
            if leg.state != LEG_CONNECTED:
                continue
            # An external site has no codec; Pexip reads it or nothing does.
            dev = next((d for d in self.session_config(session).devices
                       if d.name == leg.device_name), None)
            if dev is None:
                continue
            loss = self._leg_packet_loss(session, leg, dev)
            if loss is None:
                continue

            worst = leg.max_packet_loss_pct
            if worst is None or loss > worst:
                worst = loss

            if loss > PACKET_LOSS_WARN_PCT:
                leg.quality_breaches += 1
            else:
                leg.quality_breaches = 0

            # Sticky: a recovered leg still records that it was degraded.
            flag = leg.quality_flag
            if leg.quality_breaches >= QUALITY_SUSTAINED_SAMPLES:
                flag = QUALITY_DEGRADED
            elif flag is None:
                flag = QUALITY_OK
            # Only onto a leg still up; teardown may have landed meanwhile.
            with self._lock:
                if leg.state != LEG_CONNECTED or session.closing:
                    continue
                leg.max_packet_loss_pct = worst
                leg.quality_flag = flag
            self._persist_leg(leg)
            if flag == QUALITY_DEGRADED:
                degraded.append(leg.device_name)
        return degraded

    def _run_quality_sample(self, session_id):
        try:
            self.sample_quality(session_id)
        except Exception as e:
            self.log(f"Session {session_id}: quality sampling failed ({e})")
        finally:
            with self._lock:
                self._quality_in_flight.discard(session_id)

    def degraded_legs(self, session_id):
        """Rooms the last finished quality pass flagged degraded, from memory only."""
        with self._lock:
            session = self._sessions.get(session_id)
            return [leg.device_name for leg in (session.legs if session else [])
                    if leg.state == LEG_CONNECTED
                    and leg.quality_flag == QUALITY_DEGRADED]

    def _leg_packet_loss(self, session, leg, dev):
        """Worst receive packet loss on the leg, or None if unavailable:
        Pexip's media streams for a leg it holds, else the codec's own."""
        try:
            if self.session_pexip(session) is not None and leg.pexip_participant_id:
                return self.session_pexip(session).packet_loss_pct(
                    self.session_pexip(session).participant_media_streams(
                        leg.pexip_participant_id))
            return self.codec.media_loss_pct(dev)
        except Exception as e:
            self.log(f"Session {session.id}: quality read for {leg.device_name} "
                     f"unavailable ({e})")
            return None

    def _run_disconnect(self, session, *, owned_only=False):
        """Hang up every leg and end the Pexip conference.
        Returns [(device_name, error)] collected where each failure happens."""
        with session._recovery_lock, self._cleanup_owner(
                self._alias_key(session.destination, session.destination_kind)):
            return self._disconnect_after_recovery(session, owned_only=owned_only)

    def _disconnect_after_recovery(self, session, *, owned_only=False):
        # End class can queue behind bell teardown holding the same Session.
        # Once that teardown finished, the alias may belong to the next class.
        # Check inside the recovery lock before any conference-wide command.
        if session.state == SESSION_DISCONNECTED:
            return []
        failures = []
        retry = session.state == SESSION_DISCONNECT_FAILED
        owned_only = (owned_only or retry or session.transport == "room_pair"
                      or (not session.is_external and self._other_conference_owner(session)))
        external_legs = []
        for leg in session.legs:
            if leg.state == LEG_DISCONNECTED:
                continue
            dev = next((d for d in self.session_config(session).devices
                        if d.name == leg.device_name), None)
            if error := self._origin_error(session, leg, dev):
                self._set_leg(leg, leg.state, error=error)
                failures.append((leg.device_name, error))
                continue
            if leg.is_external_leg:
                if leg.state == LEG_DISCONNECTED:
                    continue
                if not owned_only:
                    # Leave the evidence intact until the conference
                    # command succeeds. A timeout is not a disconnect.
                    external_legs.append(leg)
                    continue
                try:
                    self._hangup_owned_leg(session, None, leg)
                    self._set_leg(leg, LEG_DISCONNECTED,
                                  disconnected_at=datetime.now(timezone.utc).isoformat())
                    self._record(leg.device_name, "external_disconnect",
                                 f"session={session.id}")
                except Exception as e:
                    err = f"disconnect failed: {e}"
                    self._set_leg(leg, leg.state, error=err)
                    failures.append((leg.device_name, err))
                continue
            dev = next((d for d in self.session_config(session).devices
                        if d.name == leg.device_name), None)
            if dev is None:            # dropped from config since the dial
                # A failed dial may still own an unanswered call. Losing its
                # device configuration is not evidence that it disconnected.
                if (leg.state == LEG_DISCONNECTED
                        or (leg.state != LEG_CONNECTED
                            and not (leg.codec_call_id or leg.pexip_participant_id)
                            and leg.note != NOTE_LATE_UNIDENTIFIED)):
                    self._close_out_leg(leg)
                else:
                    err = "disconnect unconfirmed: room is no longer configured"
                    self._set_leg(leg, leg.state, error=err)
                    failures.append((leg.device_name, err))
                continue

            if leg.state == LEG_CONNECTED:
                try:
                    if owned_only:
                        self._hangup_owned_leg(session, dev, leg)
                    else:
                        self._hangup_leg(session, dev, leg)
                    self._set_leg(leg, LEG_DISCONNECTED,
                                  disconnected_at=datetime.now(timezone.utc).isoformat())
                    self._record(dev.name, "disconnect", f"session={session.id}")
                except Exception as e:
                    err = f"disconnect failed: {e}"
                    self._set_leg(leg, leg.state, error=err)
                    self.log(f"ALERT-WORTHY Session {session.id}: {dev.name} "
                             f"disconnect FAILED — {e}")
                    failures.append((dev.name, err))
            elif (leg.codec_call_id or leg.pexip_participant_id) and leg.state != LEG_DISCONNECTED:
                # Dialled with the outcome unknown: hang up anyway.
                try:
                    if owned_only:
                        self._hangup_owned_leg(session, dev, leg)
                    else:
                        self._hangup_leg(session, dev, leg)
                    self._record(dev.name, "disconnect",
                                 f"session={session.id} swept (outcome unknown)")
                    self._close_out_leg(leg)
                except Exception as e:
                    err = f"sweep failed: {e}"
                    self._set_leg(leg, leg.state, error=err)
                    self.log(f"Session {session.id}: sweep of {dev.name} "
                             f"failed ({e})")
                    failures.append((dev.name, err))
            else:
                # No known call; close it so the session can end.
                if owned_only and leg.note == NOTE_LATE_UNIDENTIFIED:
                    # A late dial succeeded without an ID. No further read
                    # can prove which call it created; keep manual cleanup
                    # actionable, rather than claiming a successful retry.
                    failures.append((dev.name, leg.error))
                    continue
                if owned_only and leg.state != LEG_DISCONNECTED:
                    try:
                        if (leg.recovery_check_required and not session.is_external
                                and leg.dial_direction == DIAL_DIRECTION_PEXIP):
                            if self._live_participant(session, self._hints(leg, dev),
                                                      require_settled=True):
                                raise ValueError("Pexip has a call without a recorded owned identity")
                        else:
                            from .fallback import read_calls
                            with self._room_command(dev, wait=False):
                                if read_calls(self.codec, dev):
                                    raise ValueError("room has a call without a recorded owned identity")
                    except Exception as exc:
                        error = f"disconnect unconfirmed: {exc}"
                        self._set_leg(leg, leg.state, error=error)
                        failures.append((dev.name, error))
                        continue
                self._close_out_leg(leg)
        # Only the first in-memory teardown can end the whole conference.
        # Persisted cleanup and retries may run after that alias was reused.
        if not owned_only and not session.is_external:
            try:
                if (session.origin is None or session.origin["pexip"] !=
                        node_origin(self.session_config(session).pexip)):
                    raise ValueError("Pexip origin changed or is unknown; manual cleanup is required")
                if self.session_pexip(session) is not None:
                    self.session_pexip(session).disconnect_conference(session.conference)
                elif external_legs:
                    raise ValueError("Pexip is not configured; check the external sites manually")
                for leg in external_legs:
                    self._set_leg(leg, LEG_DISCONNECTED,
                                  disconnected_at=datetime.now(timezone.utc).isoformat())
                    self._record(leg.device_name, "external_disconnect",
                                 f"session={session.id}")
            except Exception as e:
                err = f"conference disconnect failed: {e}"
                self.log(f"Session {session.id}: {err}")
                failures.append(("pexip", err))
                for leg in external_legs:
                    detail = f"{leg.error}; {err}" if leg.error else err
                    self._set_leg(leg, leg.state, error=detail)
        if not failures and all(leg.state in TERMINAL_LEG_STATES for leg in session.legs):
            self._set_session_state(session, SESSION_DISCONNECTED, ended=True)
        else:
            self._set_session_state(session, SESSION_DISCONNECT_FAILED)
        self.log(f"Session {session.id}: "
                 + ("disconnect unconfirmed" if failures else "disconnected"))
        return failures

    def _close_out_leg(self, leg):
        """Give a leg teardown has finished with a terminal state.
        Ever connected: disconnected. Never connected: failed."""
        if leg.state in TERMINAL_LEG_STATES:
            return
        if leg.connected_at:
            self._set_leg(leg, LEG_DISCONNECTED,
                          disconnected_at=(leg.disconnected_at
                                           or datetime.now(timezone.utc).isoformat()))
        else:
            self._set_leg(leg, LEG_FAILED)

    def _hangup_owned_leg(self, session, dev, leg):
        """Confirm or hang up only the recorded call, never a later class.

        A successful read that no longer contains the owned identity is
        confirmation that its call ended. An unreadable device is not.
        """
        if dev is not None:
            with self._room_command(dev, wait=False):
                return self._hangup_owned_leg_under_lease(session, dev, leg)
        return self._hangup_owned_leg_under_lease(session, dev, leg)

    def _hangup_owned_leg_under_lease(self, session, dev, leg):
        key = ("room", dev.name) if dev is not None else self._alias_key(
            session.destination, session.destination_kind)
        with self._cleanup_owner(key), self._cleanup_owner(
                ("endpoint", endpoint(device_origin(dev))) if dev is not None else None):
            return self._hangup_owned_leg_at_dispatch(session, dev, leg)

    def _hangup_owned_leg_at_dispatch(self, session, dev, leg):
        if error := self._origin_error(session, leg, dev):
            raise ValueError(error)
        if dev is not None and leg.codec_call_id:
            owners = []
            own_endpoint = endpoint(session.origin["rooms"].get(dev.name))
            for owner in self.db.calls.newer_codec_owners(session.id):
                origin = parse_origin(owner["origin_runtime"])
                other_endpoint = endpoint(origin["rooms"].get(owner["device_name"])) if origin else None
                if other_endpoint is None:
                    raise ValueError("a newer room owner has unknown origin; cleanup is unconfirmed")
                if other_endpoint == own_endpoint:
                    owners.append(owner)
            if any(not owner["codec_call_id"] for owner in owners):
                raise ValueError("a newer room owner has no confirmed call identity; cleanup is unconfirmed")
            xml, _proto, _latency = self.codec.fetch_status_xml(dev)
            root = ET.fromstring(xml)
            if root.tag.split("}")[-1] != "Status":
                raise ValueError("codec returned no Status document")
            raw_call = next((node for node in root.iter()
                             if node.tag.split("}")[-1] == "Call"
                             and node.get("item") == str(leg.codec_call_id)), None)
            parsed = CodecClient.parse_status(xml)
            call = next((call for call in parsed.get("calls") or []
                         if str(call.get("call_id")) == str(leg.codec_call_id)), None)
            if call is None:
                if raw_call is not None:
                    raise ValueError("owned CallId has no readable destination")
                return
            if not (call.get("remote") or "").strip():
                raise ValueError("owned CallId has no readable destination")
            if session.transport == "room_pair":
                from .fallback import peer_matches
                matching = peer_matches(call.get("remote"), leg.peer_destination)
                direction = (call.get("direction") or "").lower()
                if direction not in ("incoming", "outgoing") or leg.peer_role not in ("caller", "callee"):
                    raise ValueError("owned room-pair direction is unreadable")
                expected = "outgoing" if leg.peer_role == "caller" else "incoming"
                if direction != expected:
                    return  # the number now belongs to an opposite-direction call
            else:
                # The rule that confirmed this call connected: a stricter one
                # here would leave a room on air after the bell whenever its
                # codec reports another host for the same user (2.17.2).
                matching = self._matching_call({"calls": [call]}, session.destination)
            if not matching:
                # The codec reused the number for a different call.
                return
            newer_owner = any(str(owner["codec_call_id"]) == str(leg.codec_call_id)
                              for owner in owners)
            if newer_owner:
                return
            self.codec.disconnect_call(dev, leg.codec_call_id)
        elif leg.pexip_participant_id and self.session_pexip(session) is not None:
            owners = []
            for row in self.db.calls.load_open_sessions():
                if row["id"] <= session.id:
                    continue
                origin = parse_origin(row.get("origin_runtime"))
                possible = [other for other in row["legs"] if other["state"] != LEG_DISCONNECTED
                            and (other["device_name"] == leg.device_name or
                                 other["pexip_participant_id"] == leg.pexip_participant_id)]
                if possible and origin is None:
                    raise ValueError("a newer participant has unknown origin; cleanup is unconfirmed")
                if origin and origin["pexip"] == session.origin["pexip"]:
                    owners.extend(possible)
            if any(not other["codec_call_id"] and not other["pexip_participant_id"] for other in owners):
                raise ValueError("a newer participant owner has no confirmed call identity; cleanup is unconfirmed")
            if any(str(other["pexip_participant_id"]) == str(leg.pexip_participant_id) for other in owners):
                return
            participant = self.session_pexip(session).get_participant(leg.pexip_participant_id)
            if participant is not None:
                self.session_pexip(session).disconnect_participant(leg.pexip_participant_id)
        else:
            raise ValueError("no readable owned call identifier; check the room manually")

    def _hangup_leg(self, session, dev, leg):
        """All controls share exact ownership checks; never widen a failed hangup."""
        return self._hangup_owned_leg(session, dev, leg)
