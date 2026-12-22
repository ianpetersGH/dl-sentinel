"""Stacked calls: a room in more than one call while its class runs.

Observe-only: nothing here hangs up a call. Two parts, both behind
StackedCalls:

* the bell guard, before a room is dialled: a room already in the class is
  adopted, one in a call with another room of the class is held out, one
  busy elsewhere is dialled as usual and alerted;
* the detector, on each monitor pass: a room whose codec holds two or more
  live calls, confirmed on two consecutive readings before it is recorded
  and alerted.

The Pexip readings (the same far end twice in the class, a room live in
another conference) and the board's "Drop extra call" were cut in #523: in
use they raised almost nothing and Drop was not needed.

The orchestrator owns the sessions, legs and their lock; this module keeps
its per-leg and per-session state itself, written under that lock.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import xml.etree.ElementTree as ET

from .codec import CodecClient
from .constants import (DIAL_DIRECTION_PEXIP, LEG_CONNECTED, LEG_RETRYING,
                        SEV_CRITICAL, SEV_INFO, SEV_WARNING, STATUS_IN_CALL)
from .pexip import find_participant_by_identity
from .status import describe_calls, live_calls

# Stacked-call findings: observe-only, they alert and never hang up.
STACKED_TWICE = "Room in the call twice"
STACKED_ELSEWHERE = "Room in another call during class"
STACKED_NOT_IN_CLASS = "Room in more than one call"
# Bell-guard findings, before a room is dialled.
STACKED_P2P_AT_BELL = "Room in a point-to-point call at the bell"
STACKED_BUSY_AT_BELL = "Room busy in another call at the bell"
STACKED_SEVERITY = {
    STACKED_TWICE: SEV_CRITICAL,
    STACKED_ELSEWHERE: SEV_CRITICAL,
    STACKED_NOT_IN_CLASS: SEV_INFO,
    STACKED_P2P_AT_BELL: SEV_WARNING,
    STACKED_BUSY_AT_BELL: SEV_WARNING,
}
# Every title a class can raise, resolved when the class ends.
CLASS_TITLES = (STACKED_TWICE, STACKED_ELSEWHERE, STACKED_P2P_AT_BELL,
                STACKED_BUSY_AT_BELL)


@dataclass
class _LegState:
    # The codec reading's title awaiting its second consecutive reading, and
    # the confirmed (title, detail).
    pending: str = None
    found: tuple = None
    # The point-to-point call the bell guard holds this room out for.
    held_p2p: str = None
    # True while the bell guard's hold is the leg's latest write; any other
    # leg write clears it.
    hold: bool = False


class StackedCalls:
    """The stacked-call checks for one orchestrator.

    The orchestrator calls bell_guard before dialling a room, check_room on
    each monitor pass of a connected room, forget_pending for a leg that is
    not connected, findings/confirmed/holding for the board, set_hold on
    every leg write, and class_ended when a class ends.
    """

    def __init__(self, orchestrator):
        self._orch = orchestrator
        self._legs = {}        # (session id, leg name) -> _LegState
        # Session id -> (leg name, title) already alerted: one alert per
        # room per title per class.
        self._alerted_by_session = {}

    # -- state ----------------------------------------------------------

    def _state(self, leg):
        """The leg's state, created on first use. Caller holds the lock."""
        return self._legs.setdefault((leg.session_id, leg.device_name),
                                     _LegState())

    def _alerted(self, session):
        return self._alerted_by_session.setdefault(session.id, set())

    def set_hold(self, leg, hold):
        """Record whether the bell guard's hold is the leg's latest write.
        Caller holds the orchestrator's lock."""
        if hold:
            self._state(leg).hold = True
            return
        state = self._legs.get((leg.session_id, leg.device_name))
        if state is not None:
            state.hold = False

    def holding(self, leg):
        """Whether the bell guard holds this leg out for a point-to-point call."""
        with self._orch._lock:
            state = self._legs.get((leg.session_id, leg.device_name))
            return bool(state and state.hold)

    def findings(self, leg):
        """The leg's confirmed findings, then the bell guard's hold, for the board."""
        with self._orch._lock:
            return self.confirmed(leg) + self._held(leg)

    def class_ended(self, session):
        """Resolve the class's stacked-call alerts, including any a restart
        left behind, and forget its state."""
        for leg in session.legs:
            self._resolve_stacked_alerts(session, leg, CLASS_TITLES,
                                         "class ended")
        with self._orch._lock:
            self._alerted_by_session.pop(session.id, None)
            for leg in session.legs:
                self._legs.pop((leg.session_id, leg.device_name), None)

    # -- the bell guard -------------------------------------------------

    def recover_interrupted(self, session, dev, leg):
        """Adopt one proven call or allow a dial only after a fresh empty read.

        The startup poller can be empty while a pre-crash dial is still live.
        Unreadable, incomplete, pending or ambiguous calls retain uncertainty;
        unlike the ordinary bell guard, they cannot authorize another dial.
        The caller holds the endpoint command lock.
        """
        try:
            xml, _proto, _lat = self._orch.codec.fetch_status_xml(dev)
            calls = CodecClient.parse_status(xml)["calls"]
            nodes = [node for node in ET.fromstring(xml).iter()
                     if node.tag.split("}")[-1] == "Call"
                     and not any(child.tag.split("}")[-1] == "Call" for child in node)
                     and (len(node) or node.attrib)]
            if len(nodes) != len(calls):
                raise ValueError("incomplete call identity")
            calls = [call for call in calls
                     if (call.get("status") or "").strip().lower()
                     not in ("disconnected", "idle")]
            if not calls:
                return None
            if (len(calls) == 1 and calls[0].get("call_id")
                    and (calls[0].get("status") or "").strip().lower() == "connected"
                    and self._orch._matching_call({"calls": calls}, session.destination)):
                return self._adopt_at_bell(session, dev, leg, calls[0])
            raise ValueError("call ownership or connection is not yet confirmed")
        except Exception as exc:
            self._orch._set_leg_unless_closing(
                session, leg, LEG_RETRYING,
                error=f"interrupted dial held: {exc}")
            return False

    def bell_guard(self, session, dev, leg):
        """Look before dialling a room the poller last saw in a call.

        Returns None to dial as usual, True when the room was already in the
        class and is adopted, False when it is held out for a point-to-point
        call with another room of the class. Anything unreadable dials as
        usual; nothing is ever hung up here.
        """
        with self._orch._lock:
            self._state(leg).held_p2p = None
        try:
            if not self._poller_sees_in_call(session, dev):
                return None
            xml, _proto, _lat = self._orch.codec.fetch_status_xml(dev)
            live = live_calls(CodecClient.parse_status(xml))
            if not live:
                return None     # the poller's view was older than the call
            own = self._orch._matching_call(
                {"calls": [c for c in live
                           if (c.get("status") or "").lower() == "connected"]},
                session.destination)
            peer = None if own is not None else self._class_peer(session,
                                                                 dev, live)
        except Exception as e:
            self._orch.log(f"Session {session.id}: could not check whether "
                           f"{dev.name} is already in a call ({e}); dialling as usual")
            return None

        if own is not None:
            return self._adopt_at_bell(session, dev, leg, own)
        if peer is not None:
            other, call = peer
            return self._hold_for_p2p(session, dev, leg, other, call)
        detail = (f"{dev.name} was already in another call when the class "
                  f"started: {describe_calls(live)}")
        if self._alert_stacked_once(
                session, leg, STACKED_BUSY_AT_BELL,
                f"{detail}. Class: {session.label}. Sentinel is dialling it "
                f"into the class as usual and has not hung anything up."):
            # Recorded once, like the alert.
            self._orch._record(dev.name, "stacked_call",
                               f"session={session.id} {STACKED_BUSY_AT_BELL}: "
                               f"{detail}")
            self._orch.log(f"Session {session.id}: {STACKED_BUSY_AT_BELL}: "
                           f"{detail}; dialling it as usual")
        return None

    def _poller_sees_in_call(self, session, dev):
        """Whether the poller's latest row has this room in a call."""
        if session.runtime is not None:
            current = self._orch.capture_runtime()
            current_dev = next((item for item in current.config.devices
                                if item.name == dev.name), None)
            if current_dev != dev:
                # New fleet evidence belongs to another address/settings
                # generation. Read this session's captured codec directly.
                return True
            fleet = current.fleet
        else:
            fleet = self._orch.fleet_fn() if self._orch.fleet_fn else {}
        row = fleet.get(dev.name) or {}
        return (row.get("status") == STATUS_IN_CALL
                or row.get("call_info") is not None)

    def _class_peer(self, session, dev, live):
        """(other room's device, call) when a live call is with another room
        of this class, matched on that room's full SIP URI or IP, else None."""
        by_name = {d.name: d for d in self._orch.session_config(session).devices}
        for other_leg in session.legs:
            if other_leg.is_external_leg or other_leg.device_name == dev.name:
                continue
            other = by_name.get(other_leg.device_name)
            if other is None:
                continue
            hints = [(other.sip_uri or "").strip(), other.ip]
            ip = (other.ip or "").strip().lower()
            for call in live:
                remote = (call.get("remote") or "").strip().lower()
                # resolve_far_end's host part: no scheme, user or port.
                host = remote.split("sip:")[-1].split("@")[-1].split(":")[0]
                if (ip and host == ip) or find_participant_by_identity(
                        [{"remote_alias": call.get("remote")}], hints):
                    return other, call
        return None

    def _adopt_at_bell(self, session, dev, leg, call):
        """Record a room already in the class as connected without dialling it.

        True when adopted; False when held because Pexip could not be asked.
        A room Pexip cannot see is adopted unverified with its codec CallId.
        """
        call_id = call.get("call_id")
        if (leg.dial_direction == DIAL_DIRECTION_PEXIP
                and not session.is_external and self._orch.session_pexip(session) is not None):
            try:
                existing = self._orch._live_participant(session, self._orch._room_hints(dev))
            except Exception as e:
                self._orch._set_leg_unless_closing(
                    session, leg, LEG_RETRYING,
                    error=f"re-dial held: Pexip lookup unavailable ({e})")
                self._orch.log(f"Session {session.id}: {dev.name} is already in "
                               f"the class by its codec; not dialled, and cannot "
                               f"check the conference ({e})")
                return False
            pid = existing.get("id") if existing else None
            fields = {"pexip_verified": pid is not None,
                      "pexip_participant_id": pid,
                      "codec_call_id": None if pid else call_id}
            kind = "dialout_ok"
        else:
            with self._orch._lock:
                leg.pexip_participant_id = None
            verified = self._orch._pexip_confirm(session, dev, leg)
            fields = {"pexip_verified": verified, "codec_call_id": call_id}
            kind = "dial_ok"
        # No late cleanup: Sentinel did not place this call.
        if not self._orch._set_connected_unless_closing(
                session, leg, cleanup=False,
                connected_at=datetime.now(timezone.utc).isoformat(), error=None,
                note="already in the class; adopted, not dialled",
                **fields):
            return False        # the class ended meanwhile; nothing to dial
        self._orch._record(dev.name, kind,
                           f"session={session.id} adopted: already in the class "
                           f"call_id={call_id} pexip_participant_id="
                           f"{leg.pexip_participant_id} "
                           f"pexip_verified={leg.pexip_verified}")
        self._orch.log(f"Session {session.id}: {dev.name} was already in the "
                       f"class; adopted its call, not dialled")
        return True

    def _hold_for_p2p(self, session, dev, leg, other, call):
        """Hold a room in a point-to-point call with another room of this class out of the VMR.

        Always False. The leg is RETRYING with a reason and no attempt spent;
        its CallId and participant id are cleared so teardown cannot end the
        point-to-point call with a DisconnectAll.
        """
        why = f"held: in a point-to-point call with {other.name}"
        newly = leg.error != why    # a retry still holding logs nothing new
        if not self._orch._set_leg_unless_closing(session, leg, LEG_RETRYING,
                                                  error=why, codec_call_id=None,
                                                  pexip_participant_id=None,
                                                  p2p_hold=True):
            return False
        detail = (f"{dev.name} is in a call with {other.name}, another room "
                  f"of this class: {describe_calls([call])}")
        with self._orch._lock:
            self._state(leg).held_p2p = detail
        if newly:
            self._orch._record(dev.name, "dial_held",
                               f"session={session.id} {STACKED_P2P_AT_BELL}: "
                               f"{detail}")
            self._orch.log(f"Session {session.id}: {dev.name} {why}; not dialled")
        self._alert_stacked_once(
            session, leg, STACKED_P2P_AT_BELL,
            f"{detail}. Class: {session.label}. Sentinel did not dial it into "
            f"the class and has not hung anything up; it will be dialled in "
            f"once that call ends, or use Re-dial on the board.")
        return False

    # -- alerts ---------------------------------------------------------

    def _alert_stacked_once(self, session, leg, title, message):
        """One stacked-call alert per room per title per class; True when raised now."""
        key = (leg.device_name, title)
        with self._orch._lock:
            if key in self._alerted(session):
                return False
            self._alerted(session).add(key)
        if self._orch.alerter:
            self._orch.alerter.notify(
                title, message, severity=STACKED_SEVERITY[title],
                device_name=(None if leg.is_external_leg
                             else leg.device_name),
                occurrence_id=session.occurrence_id)
        return True

    def _resolve_stacked_alerts(self, session, leg, titles, why):
        """Resolve this room's alerts of `titles` for this class; never under the lock.
        External sites' alerts are left to the operator."""
        if self._orch.alerter and not leg.is_external_leg:
            self._orch.alerter.resolve_titled(leg.device_name, titles,
                                              occurrence_id=session.occurrence_id,
                                              why=why)

    # -- the detector ---------------------------------------------------

    def check_room(self, session, dev, leg, parsed):
        """Look for a connected room whose codec holds two or more live calls.

        Observe-only. `parsed` is the drop check's codec read, reused to save
        a second fetch; an unreadable codec is unknown and changes nothing.
        """
        try:
            status = parsed
            if isinstance(status, Exception):
                raise status
            if status is None:
                xml, _proto, _lat = self._orch.codec.fetch_status_xml(dev)
                status = CodecClient.parse_status(xml)
            finding = self._stacked_codec_finding(session, dev, status)
        except Exception:
            return
        self._settle_stacked(session, leg, finding)
        self._resolve_bell_alerts(session, leg, status)

    def _resolve_bell_alerts(self, session, leg, status):
        """Resolve the bell guard's alerts once the codec shows only the class call."""
        if any(self._orch._matching_call({"calls": [c]}, session.destination)
               is None for c in live_calls(status)):
            return
        with self._orch._lock:
            titles = [t for t in (STACKED_P2P_AT_BELL, STACKED_BUSY_AT_BELL)
                      if (leg.device_name, t) in self._alerted(session)]
            self._alerted(session).difference_update(
                (leg.device_name, t) for t in titles)
        if titles:
            self._resolve_stacked_alerts(session, leg, titles,
                                         "in the class call only")

    def _stacked_codec_finding(self, session, dev, status):
        """(title, detail) when the codec holds two or more live calls.

        Any call that is not the class makes it "another call", else "twice".
        """
        live = live_calls(status)
        if len(live) < 2:
            return None
        foreign = any(self._orch._matching_call({"calls": [c]},
                                                session.destination) is None
                      for c in live)
        title = STACKED_ELSEWHERE if foreign else STACKED_TWICE
        return title, (f"{dev.name} holds {len(live)} live calls: "
                       f"{describe_calls(live)}")

    def _settle_stacked(self, session, leg, finding):
        """Apply one codec reading to the leg.

        A finding is confirmed on the second consecutive reading with the
        same title; a clean reading clears it and resolves its alert.
        """
        if finding is None:
            with self._orch._lock:
                state = self._state(leg)
                state.pending = None
                cleared, state.found = state.found, None
                if cleared:
                    leg.stacked_call = None
            if cleared:
                self._orch._record(leg.device_name, "stacked_call_clear",
                                   f"session={session.id} {cleared[0]}")
                self._orch.log(f"Session {session.id}: {leg.device_name} is no "
                               f"longer flagged: {cleared[0]}")
                self._resolve_stacked_alerts(session, leg, (cleared[0],),
                                             "no longer flagged")
            return

        title, detail = finding
        with self._orch._lock:
            state = self._state(leg)
            confirmed = state.pending == title
            state.pending = title
            if not confirmed:
                return
            previous, state.found = state.found, finding
            leg.stacked_call = detail
        if previous == finding:
            return
        self._orch._record(leg.device_name, "stacked_call",
                           f"session={session.id} {title}: {detail}")
        self._orch.log(f"Session {session.id}: {title}: {detail}")
        self._alert_stacked_once(
            session, leg, title,
            f"{detail}. Class: {session.label}. Sentinel has not hung "
            f"anything up.")

    def forget_pending(self, leg):
        """Restart the two-pass count for a leg not connected this pass."""
        with self._orch._lock:
            self._state(leg).pending = None

    def confirmed(self, leg):
        """A leg's confirmed finding as a list of dicts (title, detail,
        severity)."""
        with self._orch._lock:
            found = self._state(leg).found
            if found is None:
                return []
            title, detail = found
            return [{"title": title, "detail": detail,
                     "severity": STACKED_SEVERITY[title]}]

    def _held(self, leg):
        """The bell guard's point-to-point hold as a board finding, until the
        leg connects. Caller holds the orchestrator's lock."""
        if self._state(leg).held_p2p is None or leg.state == LEG_CONNECTED:
            return []
        return [{"title": STACKED_P2P_AT_BELL,
                 "detail": self._state(leg).held_p2p,
                 "severity": STACKED_SEVERITY[STACKED_P2P_AT_BELL]}]
