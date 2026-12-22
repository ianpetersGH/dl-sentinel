"""StatusEngine: raw poll -> status enum, transitions, far-end, flap."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import DeviceConfig, SentinelConfig
from .constants import (
    FETCH_FAILED_REASON,
    FLAP_REASON,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_PAUSED,
    STATUS_WARN,
)
from .db import DB

SLOW_RESPONSE_THRESHOLD_SEC = 3.0
FLAP_WINDOW_MIN = 60
FLAP_THRESHOLD = 3
FLAP_CLEAR_QUIET_MIN = 15         # hysteresis: quiet this long before the flag clears


GENERIC_DIAGNOSTICS_REASON = "codec diagnostics warning"
# Cap diagnostics per event row so the history stays readable.
MAX_DIAGNOSTICS_MESSAGES = 2
MAX_DIAGNOSTICS_REASON_LEN = 160


# Diagnostic types treated as non-actionable are fleet policy, not parser
# facts: config.fleet_policy.suppressed_diagnostics (#473). This fleet
# suppresses SIPListenPortAndOutboundMode, which advises ListenPort On and
# so stops Pexip dialling the room; drift.py watches the setting itself.


def _is_suppressed(message, suppressed=()):
    """True for a silenced diagnostic. Matched on `Type` only; a message
    with no type is never suppressed."""
    return bool(message.get("type")) and message["type"] in suppressed


def _diagnostics_reason(messages):
    """Build a warn reason from parsed diagnostics, e.g. "codec diagnostics:
    Error - CameraDetected: no camera connected", or the generic string when
    there is no usable detail."""
    if not messages:
        return GENERIC_DIAGNOSTICS_REASON

    # Errors first, otherwise keep the codec's own ordering.
    ordered = sorted(messages, key=lambda m: 0 if (m.get("level") or "").lower() == "error" else 1)

    parts = []
    for msg in ordered:
        detail = ": ".join(p for p in (msg.get("type"), msg.get("description")) if p)
        if not detail:
            continue
        level = msg.get("level") or "Warning"
        parts.append("{} - {}".format(level, detail))
        if len(parts) >= MAX_DIAGNOSTICS_MESSAGES:
            break

    if not parts:
        return GENERIC_DIAGNOSTICS_REASON

    reason = "codec diagnostics: " + "; ".join(parts)
    if len(reason) > MAX_DIAGNOSTICS_REASON_LEN:
        reason = reason[:MAX_DIAGNOSTICS_REASON_LEN - 1].rstrip() + "…"
    return reason


# Call states holding a room live: carrying media, or OnHold (one button
# from media). Other states are a call arriving or leaving. Lower-cased.
LIVE_CALL_STATUSES = frozenset({"connected", "onhold"})


def live_calls(parsed):
    """The calls a parsed codec status holds live."""
    return [c for c in (parsed or {}).get("calls") or []
            if (c.get("status") or "").strip().lower() in LIVE_CALL_STATUSES]


def describe_calls(calls):
    """Name each call as an operator reads it off the codec: remote,
    CallId, status."""
    return "; ".join(f"{c.get('remote')} (call {c.get('call_id')}, "
                     f"{c.get('status')})" for c in calls)


def highest_actionable_diagnostic_level(parsed, suppressed=()):
    """Return the highest unsuppressed codec diagnostic level, so the
    dashboard warning and alert eligibility agree."""
    if not parsed.get("diagnostics_warning"):
        return None

    messages = parsed.get("diagnostics_messages") or []
    actionable = [m for m in messages if not _is_suppressed(m, suppressed)]
    levels = {(m.get("level") or "").lower() for m in actionable}
    if "error" in levels:
        return "Error"
    if "warning" in levels:
        return "Warning"
    return None


@dataclass
class PollResult:
    device: DeviceConfig
    reachable: bool
    auth_failed: bool = False
    latency_ms: int = None
    parsed: dict = None
    error: str = None


@dataclass
class DeviceState:
    status: str = STATUS_PAUSED
    last_change: datetime = None
    active_call_far_end: str = None
    consecutive_down: int = 0
    flapping: bool = False


class StatusEngine:
    def __init__(self, config: SentinelConfig, db: DB):
        self.config = config
        self.db = db
        self.states = {d.name: DeviceState() for d in config.devices}

    def resolve_far_end(self, remote: str) -> str:
        """Match a remote URI/number/IP against configured devices' sip_uri
        or ip; return a friendly name, or the raw string if unmatched."""
        if not remote:
            return remote
        remote_norm = remote.strip().lower()
        # Strip sip: prefix and any @domain-less IP forms for comparison too
        bare = remote_norm.split("sip:")[-1]
        # Host part only, so an IP matches whole, not as a substring.
        host = bare.split("@")[-1].split(":")[0]
        for dev in self.config.devices:
            if dev.sip_uri and dev.sip_uri.lower() in (remote_norm, bare):
                return dev.name
            if dev.ip and dev.ip.lower() == host:
                return dev.name
        return remote

    def _is_flapping(self, device: DeviceConfig) -> bool:
        """Whether `device` is flagged as flapping, with hysteresis.

        Raised at FLAP_THRESHOLD qualifying transitions in FLAP_WINDOW_MIN;
        lowered only after FLAP_CLEAR_QUIET_MIN of quiet, or clearing would
        re-arm it. Mutates DeviceState (one worker per device, as apply()).
        """
        state = self.states.setdefault(device.name, DeviceState())
        times = self.db.fleet.flap_transitions(device.name, FLAP_WINDOW_MIN)

        if len(times) >= FLAP_THRESHOLD:
            state.flapping = True
        elif state.flapping:
            quiet_before = (datetime.now()
                            - timedelta(minutes=FLAP_CLEAR_QUIET_MIN)).isoformat()
            # Quiet counts recoveries too: a device just back is still moving.
            activity = self.db.fleet.flap_transitions(device.name, FLAP_WINDOW_MIN,
                                                      include_recoveries=True)
            if not activity or activity[-1] < quiet_before:
                state.flapping = False
        return state.flapping

    def classify(self, device: DeviceConfig, result: PollResult) -> tuple:
        """Return (status, warn_reason, call_info_or_None)."""
        if not device.monitor:
            return STATUS_PAUSED, None, None

        if not result.reachable:
            return STATUS_DOWN, None, None

        if result.auth_failed:
            return STATUS_WARN, "auth failed", None

        # Codec-type-only checks below; generic devices stop at OK/DOWN.
        if device.type != "codec":
            return STATUS_OK, None, None

        # TCP answered but no Status document: unobserved, never OK. Every
        # check below judges a poll's contents and would abstain.
        if result.parsed is None:
            reason = FETCH_FAILED_REASON
            if result.error:
                reason = f"{reason}: {result.error}"
            return STATUS_WARN, reason, None

        parsed = result.parsed

        calls = parsed.get("calls") or []
        active_calls = [c for c in calls if not c.get("status") or c.get("status", "").lower() != "disconnected"]

        warn_reason = None
        sip_reg = parsed.get("sip_registered")
        h323_reg = parsed.get("h323_registered")
        # Unregistered only matters if we got an explicit False from at
        # least one registration mechanism (None means "not reported/n/a").
        if sip_reg is False and h323_reg is not True or h323_reg is False and sip_reg is not True:
            warn_reason = "unregistered"

        if parsed.get("diagnostics_warning"):
            messages = parsed.get("diagnostics_messages") or []
            suppressed = self.config.fleet_policy.suppressed_diagnostics
            actionable = [m for m in messages if not _is_suppressed(m, suppressed)]
            # A Level with no usable detail keeps its warning; only a room
            # whose diagnostics are all suppressed goes quiet.
            if actionable or not messages:
                warn_reason = warn_reason or _diagnostics_reason(actionable or None)

        if result.latency_ms is not None and result.latency_ms > SLOW_RESPONSE_THRESHOLD_SEC * 1000:
            warn_reason = warn_reason or "slow response"

        if self._is_flapping(device):
            warn_reason = warn_reason or FLAP_REASON

        if active_calls and warn_reason is None:
            call = active_calls[0]
            far_end = self.resolve_far_end(call.get("remote"))
            return STATUS_IN_CALL, None, {"far_end": far_end, "duration": call.get("duration")}
        if active_calls and warn_reason is not None:
            # Still in-call; the warn reason is kept for the log.
            call = active_calls[0]
            far_end = self.resolve_far_end(call.get("remote"))
            return STATUS_WARN, warn_reason, {"far_end": far_end, "duration": call.get("duration")}

        if warn_reason:
            return STATUS_WARN, warn_reason, None

        return STATUS_OK, None, None

    def apply(self, device: DeviceConfig, result: PollResult):
        """Update state, write poll + transition events to DB. Returns
        (new_status, warn_reason, call_info, transitioned: bool, prev_status).
        Called from poller workers, one per device at a time."""
        state = self.states.setdefault(device.name, DeviceState())
        prev_status = state.status

        new_status, warn_reason, call_info = self.classify(device, result)
        now = datetime.now()
        ts = now.isoformat()

        # A PAUSED device was never contacted, so no polls row (uptime reads
        # n/a, not 0%). upsert_seen still records last_polled.
        if new_status != STATUS_PAUSED:
            self.db.fleet.record_poll(device.name, ts, new_status, result.latency_ms)
        self.db.fleet.upsert_seen(device.name, ts, new_status)

        transitioned = new_status != prev_status
        if transitioned:
            self.db.fleet.record_event(device.name, ts, "transition", prev_status, new_status, warn_reason)
            state.last_change = now

        # Gated on call_info, not on IN_CALL: classify() returns call_info
        # for a device in a call and warning, which is not a call ending.
        if call_info:
            if state.active_call_far_end != call_info["far_end"]:
                self.db.fleet.record_event(
                    device.name, ts, "call_start", None, None,
                    f"far_end={call_info['far_end']}"
                )
                state.active_call_far_end = call_info["far_end"]
        elif state.active_call_far_end is not None:
            self.db.fleet.record_event(
                device.name, ts, "call_end", None, None,
                f"far_end={state.active_call_far_end}"
            )
            state.active_call_far_end = None

        state.status = new_status
        if new_status == STATUS_DOWN:
            state.consecutive_down += 1
        else:
            state.consecutive_down = 0

        return new_status, warn_reason, call_info, transitioned, prev_status
