"""Reviewed, operator-triggered room-pair transport. No automatic activation."""

import copy
import hashlib
import ipaddress
import json
import secrets
import threading
import xml.etree.ElementTree as ET
from dataclasses import asdict

from .closures import open_participants
from .call_origin import device_origin, endpoint
from .codec import CodecClient
from .constants import (LEG_CONNECTED, LEG_DIALING, LEG_FAILED,
                        LIVE_OCCURRENCE_STATUSES, SESSION_ACTIVE, SESSION_FAILED,
                        SESSION_PARTIAL)
from .timeutil import get_zone, now_utc, occurrence_window


def _identity(value):
    value = (value or "").strip().lower()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    for prefix in ("sips:", "sip:"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return value


def peer_matches(remote, destination):
    """Exact configured address, never a numeric prefix or a user on another host."""
    return bool(destination) and _identity(remote) == _identity(destination)


def validate_identity(value):
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError("occurrence/session identity must be a positive 64-bit integer")


def validate_plan_request(plan):
    if not isinstance(plan, dict):
        raise ValueError("provide the exact reviewed fallback plan")
    validate_identity(plan.get("occurrence_id"))
    validate_identity(plan.get("session_id"))
    token = plan.get("token")
    if not isinstance(token, str) or not 16 <= len(token) <= 128:
        raise ValueError("fallback token must be the string returned by prepare")
    if plan.get("action") not in ("room_pair", "normal"):
        raise ValueError("action must be room_pair or normal")


def read_calls(codec, device):
    xml, _protocol, _latency = codec.fetch_status_xml(device)
    root = ET.fromstring(xml)
    if root.tag.split("}")[-1] != "Status":
        raise ValueError(f"{device.name}: no readable Status document")
    calls = CodecClient.parse_status(xml).get("calls") or []
    raw = [node for node in root.iter()
           if node.tag.split("}")[-1] == "Call" and node.get("item")]
    if len(raw) != len(calls) or any(not call.get("remote") for call in calls):
        raise ValueError(f"{device.name}: call identity is unreadable")
    return [{key: call.get(key) for key in ("call_id", "remote", "direction", "status")}
            for call in calls]


def _observed_leg(codec, device, leg):
    calls = read_calls(codec, device)
    direction = "outgoing" if leg.peer_role == "caller" else "incoming"
    matches = [call for call in calls
               if peer_matches(call["remote"], leg.peer_destination)
               and (call["direction"] or "").lower() == direction
               and (not leg.codec_call_id or str(call["call_id"]) == str(leg.codec_call_id))]
    if len(calls) != 1 or len(matches) != 1:
        return None
    return matches[0]


def connect_pair(orch, session, devices):
    """Exactly one outbound dial; retain each room's own verified call identity."""
    by_name = {dev.name: dev for dev in devices}
    caller = next(leg for leg in session.legs if leg.peer_role == "caller")
    with session._recovery_lock:
        try:
            if len({endpoint(device_origin(dev)) for dev in devices}) != len(devices):
                raise ValueError("fallback requires two distinct codec endpoints")
            with orch._room_command_group(devices):
                if session.closing:
                    return
                for dev in devices:
                    if read_calls(orch.codec, dev):
                        raise ValueError(f"{dev.name} is busy; no room-pair call was placed")
                for leg in session.legs:
                    orch._set_leg(leg, LEG_DIALING, attempts=1)
                if session.ends_at_mono is not None and orch.monotonic() >= session.ends_at_mono:
                    raise ValueError("the class bell passed before caller dispatch")
                result = orch.codec.dial(by_name[caller.device_name], caller.peer_destination)
                orch._set_leg(caller, LEG_DIALING, codec_call_id=result.get("call_id"))
                if not caller.codec_call_id:
                    from .orchestrator import NOTE_LATE_UNIDENTIFIED
                    orch._set_leg(caller, LEG_FAILED, note=NOTE_LATE_UNIDENTIFIED)
                    raise ValueError("caller returned no CallId; cleanup requires manual verification")
                deadline = orch.monotonic() + 60
                if session.ends_at_mono is not None:
                    deadline = min(deadline, session.ends_at_mono)
                while not session.closing and orch.monotonic() < deadline:
                    connected_now = []
                    for leg in session.legs:
                        found = _observed_leg(orch.codec, by_name[leg.device_name], leg)
                        if found:
                            connected = (found["status"] or "").lower() == "connected"
                            orch._set_leg(leg, LEG_CONNECTED if connected else LEG_DIALING,
                                          codec_call_id=found["call_id"],
                                          connected_at=leg.connected_at or (now_utc().isoformat() if connected else None),
                                          error=None)
                            if connected:
                                connected_now.append(leg.device_name)
                        else:
                            orch._set_leg(leg, LEG_DIALING,
                                          error="owned peer call is not confirmed by the latest observation")
                    if len(connected_now) == len(session.legs):
                        orch._set_session_state(session, SESSION_ACTIVE)
                        return
                    orch.sleep(3)
                if not session.closing:
                    raise ValueError("both room identities did not confirm connection; review cleanup before retry")
        except Exception as exc:
            for leg in session.legs:
                if leg.state != LEG_CONNECTED:
                    orch._set_leg(leg, LEG_FAILED, error=str(exc))
            orch.log(f"Room-pair session {session.id}: {exc}")
        if session.closing:
            orch._run_disconnect(session, owned_only=True)
        else:
            state = SESSION_PARTIAL if any(leg.state == LEG_CONNECTED for leg in session.legs) else SESSION_FAILED
            orch._set_session_state(session, state)


def monitor_pair(orch, session):
    """Report loss without placing a second outbound call or changing transports."""
    by_name = {dev.name: dev for dev in orch.session_config(session).devices}
    lost = []
    for leg in session.legs:
        if leg.state != LEG_CONNECTED:
            continue
        try:
            found = _observed_leg(orch.codec, by_name[leg.device_name], leg)
        except Exception:
            continue  # unreadable is unknown, not evidence that the call dropped
        if not found or (found["status"] or "").lower() != "connected":
            orch._note_drop(session, leg, "mid_call_drop")
            orch._set_leg(leg, LEG_FAILED, error="room-pair call dropped; review fallback or return to normal")
            lost.append(leg.device_name)
    state = SESSION_ACTIVE if all(leg.state == LEG_CONNECTED for leg in session.legs) else (
        SESSION_PARTIAL if any(leg.state == LEG_CONNECTED for leg in session.legs) else SESSION_FAILED)
    orch._set_session_state(session, state)
    return {"recovered": [], "lost": lost}


def readiness(config, occ, session=None):
    """Pure board projection of eligibility and recorded route prerequisites."""
    rooms = open_participants(occ) or []
    reasons = []
    route = next((route for route in config.fallback.routes
                  if {route.caller, route.callee} == set(rooms)), None)
    if not config.fallback.enabled:
        reasons.append("Room-pair fallback is disabled")
    if occ.get("outside_participant_expected") not in (False, 0):
        reasons.append("An outside participant is expected")
    if len(rooms) != 2 or len(set(rooms)) != 2:
        reasons.append("Exactly two open rooms are required")
    if not route:
        reasons.append("No approved route for these rooms")
    devices = {device.name: device for device in config.devices}
    selected = [devices[name] for name in rooms if name in devices]
    if len(selected) == 2 and len({endpoint(device_origin(dev)) for dev in selected}) != 2:
        reasons.append("Fallback requires two distinct codec endpoints")
    if route:
        for name in (route.caller, route.callee):
            dev = devices.get(name)
            if not dev or dev.type != "codec" or not dev.ip:
                reasons.append(f"{name}: configured codec address required")
            elif route.path == "registrar" and not dev.sip_uri:
                reasons.append(f"{name}: configured SIP address required")
            elif route.path == "direct":
                try:
                    ipaddress.ip_address(dev.ip)
                except ValueError:
                    reasons.append(f"{name}: direct path requires a configured IP address")
        callee = devices.get(route.callee)
        if callee and not callee.auto_answer:
            reasons.append(f"{callee.name}: auto-answer prerequisite is not configured")
        if not route.network_verified:
            reasons.append("The selected network route has not been verified")
        if route.path == "direct" and not route.listen_port_verified:
            reasons.append("Direct delivery requires verified SIP ListenPort access on the callee")
    if session and session.get("state") == "connecting":
        reasons.append("Class start is still in progress")
    return {"ready": not reasons, "reasons": reasons,
            "route": asdict(route) if route else None,
            "transport": (session or {}).get("transport", "normal"),
            "network_note": "Registrar routes require a working registrar. Direct routes require verified reachability and SIP ListenPort access. No room settings are changed."}


class RoomPairFallback:
    """Short-lived reviewed plans bound to schedule, settings and exact call evidence."""

    def __init__(self, service, now_fn=now_utc):
        self.service = service
        self.now = now_fn
        self._lock = threading.Lock()
        self._plans = {}

    def _snapshot(self, occurrence_id, action):
        service = self.service
        runtime = service.runtime_snapshot()
        config = runtime.config
        occ = service.db.calls.occurrence_detail(occurrence_id)
        if not occ or occ.get("ended_at") or occ["status"] not in LIVE_OCCURRENCE_STATUSES:
            raise ValueError("the occurrence is not live")
        if self.now() >= occurrence_window(occ, get_zone(config.timezone))[1]:
            raise ValueError("the class bell has passed")
        session = occ.get("session")
        if not session:
            raise ValueError("the class has no recorded session to transition")
        if session["state"] == "connecting":
            raise ValueError("class start is still in progress")
        if any(leg.get("external_destination") for leg in occ["legs"]):
            raise ValueError("classes with external legs cannot use room-pair fallback")
        status = readiness(config, occ, session)
        if action == "room_pair":
            if not status["ready"]:
                raise ValueError("; ".join(status["reasons"]))
            if session.get("transport") == "room_pair" and session["state"] == SESSION_ACTIVE:
                raise ValueError("room-pair fallback is already active")
        elif action == "normal":
            if session.get("transport") != "room_pair":
                raise ValueError("the class is already using normal transport")
        else:
            raise ValueError("action must be room_pair or normal")
        names = open_participants(occ) or []
        devices = [next((dev for dev in config.devices if dev.name == name), None) for name in names]
        if len(devices) != 2 or any(dev is None for dev in devices):
            raise ValueError("both fallback rooms must remain configured")
        calls = {dev.name: read_calls(service.orchestrator.codec, dev) for dev in devices}
        payload = {"occurrence": occ, "config": asdict(config.fallback),
                   "generation": runtime.generation,
                   "devices": [asdict(dev) for dev in devices], "calls": calls,
                   "action": action}
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        return runtime, occ, status, calls, fingerprint

    def prepare(self, occurrence_id, action="room_pair"):
        validate_identity(occurrence_id)
        with self.service.orchestrator.operation(), self.service.orchestrator.occurrence_command(occurrence_id):
            runtime, occ, status, calls, fingerprint = self._snapshot(occurrence_id, action)
            plan = {"token": secrets.token_urlsafe(24), "occurrence_id": occurrence_id,
                    "session_id": occ["session"]["id"], "action": action,
                    "route": status["route"], "network_note": status["network_note"],
                    "calls": calls, "expires_in_sec": 120}
            if plan["route"]:
                devices = {dev.name: dev for dev in runtime.config.devices}
                for role in ("caller", "callee"):
                    dev = devices[plan["route"][role]]
                    plan["route"][role + "_address"] = (dev.ip if plan["route"]["path"] == "direct" else dev.sip_uri)
            with self._lock:
                now = self.service.orchestrator.monotonic()
                self._plans = {key: item for key, item in self._plans.items() if item[2] > now}
                while len(self._plans) >= 32:
                    self._plans.pop(next(iter(self._plans)))
                self._plans[plan["token"]] = (copy.deepcopy(plan), fingerprint, now + 120)
            return plan

    def apply(self, plan):
        validate_plan_request(plan)
        with self._lock:
            saved = self._plans.pop(plan.get("token"), None)
        if not saved or saved[0] != plan or saved[2] <= self.service.orchestrator.monotonic():
            raise ValueError("fallback plan is expired, changed, or already used; prepare again")
        service, occurrence_id = self.service, plan["occurrence_id"]
        orch = service.orchestrator
        with orch.operation(), orch.occurrence_command(occurrence_id), \
                orch.reserve_transition_rooms(plan["calls"], occurrence_id, plan["session_id"]):
            runtime, occ, status, _calls, fingerprint = self._snapshot(occurrence_id, plan["action"])
            config = runtime.config
            if fingerprint != saved[1]:
                raise ValueError("fallback plan is stale; prepare again")
            old = occ["session"]
            if not old["ended_at"]:
                if not orch.has_session(old["id"]):
                    orch._restore_session(service.db.calls.session_detail(old["id"]))
                failures = orch.teardown_owned(old["id"])
                if failures:
                    raise ValueError("owned cleanup is unconfirmed: " + "; ".join(f"{name}: {error}" for name, error in failures))
            current_runtime = service.runtime_snapshot()
            if (runtime.generation != current_runtime.generation
                    or config.fallback != current_runtime.config.fallback
                    or config.devices != current_runtime.config.devices):
                raise ValueError("configuration changed during cleanup; prepare again")
            if any(read_calls(orch.codec, dev) for dev in config.devices
                   if dev.name in plan["calls"]):
                raise ValueError("a room still has a call after owned cleanup; no replacement was dialled")
            current = service.db.calls.occurrence_detail(occurrence_id)
            if (not current or current.get("ended_at")
                    or current["status"] not in LIVE_OCCURRENCE_STATUSES
                    or current["session_id"] != old["id"]
                    or open_participants(current) != open_participants(occ)
                    or current.get("outside_participant_expected") != occ.get("outside_participant_expected")):
                raise ValueError("occurrence changed during cleanup; no replacement was dialled")
            ends_in_sec = (occurrence_window(current, get_zone(config.timezone))[1] - self.now()).total_seconds()
            if ends_in_sec <= 0:
                raise ValueError("the class bell passed during cleanup; no replacement was dialled")
            pair = None
            if plan["action"] == "room_pair":
                route = status["route"]
                devices = {dev.name: dev for dev in config.devices}
                caller, callee = devices[route["caller"]], devices[route["callee"]]
                def target(dev):
                    return dev.ip if route["path"] == "direct" else dev.sip_uri
                pair = {caller.name: {"peer_role": "caller", "peer_destination": target(callee)},
                        callee.name: {"peer_role": "callee", "peer_destination": target(caller)}}
            sid = orch.connect_now(
                open_participants(occ), old["destination"], occurrence_id=occurrence_id,
                destination_kind=old["destination_kind"], auto_reconnect=bool(old["auto_reconnect"]),
                dial_direction=old["dial_direction"], room_pair=pair, background=False,
                ends_in_sec=ends_in_sec, _runtime=runtime)
            state = orch.session_state(sid)
            service.db.schedule.update_occurrence_status(
                occurrence_id, "active" if state == SESSION_ACTIVE else "degraded", session_id=sid)
            return {"ok": state == SESSION_ACTIVE, "session_id": sid, "state": state,
                    "transport": "room_pair" if pair else "normal"}
