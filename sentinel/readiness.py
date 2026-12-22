"""The readiness model: pure functions behind the class board and pre-class checks."""

from datetime import datetime

from .closures import open_participants
from .constants import (
    DIAL_ATTEMPTS,
    DIAL_DIRECTION_PEXIP,
    LIVE_OCCURRENCE_STATUSES,
    STATUS_DOWN,
    STATUS_IN_CALL,
)
from .dialout_probe import (PROBE_CONNECTED, PROBE_NO_PARTICIPANT,
                            PROBE_STUCK_CONNECTING)
# Aliased: compute_suggested_action has an unrelated `is_external` parameter.
from .destinations import (MODE_BRIDGED, is_external as _is_external_kind,
                           resolve_series_destination)
from .timeutil import age_seconds as _age_seconds, occurrence_window

# A passive check can refute readiness, never confirm it: UNPROVEN is "nothing
# wrong found", and only a dial that connected reaches VERIFIED.
READINESS_BLOCKED = "blocked"
READINESS_UNPROVEN = "unproven"
READINESS_VERIFIED = "verified"
DIALOUT_PROBE_FRESH_SEC = 7 * 24 * 3600  # VERIFIED decays back to UNPROVEN
# Only outcomes where Pexip accepted the dial and the room failed to answer
# say anything about the room; refused/error are about the request.
PROBE_REFUTING_OUTCOMES = (PROBE_STUCK_CONNECTING, PROBE_NO_PARTICIPANT)


def is_direct_external(destination_kind, external_mode):
    """True for a class on somebody else's bridge with no VMR of ours behind it.

    A bridged class is external-kind but provisions a VMR, so it is not direct.
    """
    return (_is_external_kind(destination_kind)
            and external_mode != MODE_BRIDGED)


def compute_handoffs(occ, starts, occurrences, destinations, tz):
    """Rooms in another live class that teardown will free by this bell.

    Use the stored end, including extensions, and the actual open rooms.
    A completed class or an unrelated call never excuses a busy room.
    """
    rooms = set(open_participants(occ) or ())
    handoffs = {}
    for other in occurrences:
        if (other["occurrence_id"] == occ["occurrence_id"]
                or other["status"] not in LIVE_OCCURRENCE_STATUSES
                or other.get("ended_at")):
            continue
        try:
            _start, end = occurrence_window(other, tz)
        except ValueError:
            continue
        if end > starts:
            continue
        shared = rooms & set(open_participants(other) or ())
        if not shared:
            continue
        destination, _kind, _needs = resolve_series_destination(other, destinations)
        for room in shared:
            handoffs.setdefault(room, []).append(destination)
    return handoffs


def split_endpoint(text):
    """`(user, host)` from a dial string or a codec's far end; no `@` means all user."""
    s = (text or "").strip().lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    for scheme in ("sip:", "sips:", "h323:", "tel:"):
        if s.startswith(scheme):
            s = s[len(scheme):]
            break
    s = s.split(";", 1)[0]                    # SIP URI parameters
    user, _, host = s.rpartition("@")
    if not _:
        user, host = host, ""                 # no '@' at all: all user
    return user.strip(), host.split(":", 1)[0].strip()


def is_class_own_call(far_end, destination):
    """True when the codec's far end is this class's own destination.

    Matches on the user part; a host on both sides that disagrees refuses.
    Anything unreadable returns False, which callers treat as busy elsewhere.
    """
    if not far_end or not destination:
        return False
    far_user, far_host = split_endpoint(far_end)
    dest_user, dest_host = split_endpoint(destination)
    if not far_user or not dest_user:
        return False
    if far_user != dest_user:
        return False
    return not (far_host and dest_host and far_host != dest_host)


def compute_suggested_action(leg_state, device_status, error, attempts, auto_answer, has_sip_uri, is_external, pexip_verified=None,
                             start_in_progress=False, redials=None,
                             pexip_configured=True):
    """A ranked next action for one leg on the class board.

    `start_in_progress`: the session is still connecting. `redials`: the
    leg's mid-class re-dial count. With no Pexip configured there is no
    Pull in, and nothing to confirm a leg against.
    """
    err_str = str(error or "")

    dialout_blocked_reason = None
    if is_external:
        dialout_blocked_reason = "external bridge call"
    elif not pexip_configured:
        dialout_blocked_reason = "no Pexip configured"
    elif not has_sip_uri:
        dialout_blocked_reason = "no SIP URI configured"
    elif not auto_answer:
        dialout_blocked_reason = "room does not auto-answer"

    # "Wait" only while a dial is really out; a RETRYING leg with an error
    # after the start is parked until the next monitor pass.
    dial_in_flight = (leg_state == "dialing"
                      or (leg_state == "retrying"
                          and (start_in_progress or not err_str)))
    if dial_in_flight and attempts is not None and attempts >= 1:
        blocked = dialout_blocked_reason if leg_state == "retrying" else None
        if leg_state == "retrying" and not start_in_progress:
            # `attempts` belongs to the finished start sequence.
            which = f"re-dial {redials}" if redials else "re-dial"
            return {
                "action": "wait",
                "label": f"Wait — {which} in progress",
                "why": f"Mid-class {which} in progress; waiting for codec response",
                "blocked_reason": blocked,
            }
        att_num = attempts
        return {
            "action": "wait",
            "label": f"Wait — attempt {att_num} of {DIAL_ATTEMPTS}",
            "why": f"Dial in progress (attempt {att_num}); waiting for codec response",
            "blocked_reason": blocked,
        }

    if leg_state == "connected" and device_status == "DOWN":
        return {
            "action": "check_codec",
            "label": "Check codec — poller sees room DOWN",
            "why": "Class session state reports connected, but fleet poller reports codec unreachable",
            "blocked_reason": dialout_blocked_reason,
        }

    # Pexip is never in a call on an external bridge, so an unverified
    # external leg is not a finding.
    if (leg_state == "connected" and pexip_verified is False
            and not is_external and pexip_configured):
        return {
            "action": "check_codec",
            "label": "Verify call — unconfirmed by Pexip",
            "why": "Leg connected locally but active call was not verified on Pexip bridge",
            "blocked_reason": dialout_blocked_reason,
        }

    if leg_state == "connected":
        return {
            "action": None,
            "label": "Connected",
            "why": ("Leg is connected; the bridge is not ours to verify against"
                    if is_external
                    else "Leg is connected"
                    if not pexip_configured
                    else "Leg is connected and verified"),
            "blocked_reason": dialout_blocked_reason,
        }

    if err_str.startswith("unreachable:") or device_status == "DOWN":
        return {
            "action": "check_network",
            "label": "Check network — codec off air",
            "why": "The codec is off the network; Re-dial will not help",
            "blocked_reason": dialout_blocked_reason,
        }

    if err_str.startswith("rejected:"):
        return {
            "action": "redial",
            "label": "Re-dial — call rejected",
            "why": "Codec is reachable on network; the dial was rejected",
            "blocked_reason": dialout_blocked_reason,
        }

    if leg_state in ("failed", "retrying"):
        if dialout_blocked_reason is None:
            return {
                "action": "dialout",
                "label": "Pull in — have Pexip call room",
                "why": "Room is reachable and configured to auto-answer Pexip dial-out",
                "blocked_reason": None,
            }
        else:
            return {
                "action": "redial",
                "label": "Re-dial — try call again",
                "why": f"Room is reachable; Pull-in unavailable ({dialout_blocked_reason})",
                "blocked_reason": dialout_blocked_reason,
            }

    return {
        "action": "redial",
        "label": "Re-dial",
        "why": "Re-dial room to initiate call",
        "blocked_reason": dialout_blocked_reason,
    }


def _dialout_state(in_config, reachable, busy, dev_cfg, probe, now,
                   registered_aliases=None):
    """One room's dial-out readiness as (state, warning or None).

    Live state first, then the probe, then config: a successful dial
    disproves a config disqualifier such as `auto_answer: false`.
    """
    if not in_config:
        return READINESS_BLOCKED, None       # already a class-level reason
    if not reachable or busy:
        return READINESS_BLOCKED, None       # ditto

    # A registration rule can only reach an alias Pexip holds now, so its
    # absence blocks. None means the set is unknown; skip.
    sip_uri = (dev_cfg.sip_uri or "").strip()
    if (registered_aliases is not None and sip_uri
            and sip_uri.lower() not in registered_aliases):
        return READINESS_BLOCKED, (
            "has no live registration on Pexip, so a dial-out is refused "
            "outright — the room is powered off, or its registration is "
            "orphaned on a node this deployment no longer has")

    if probe is not None:
        outcome = probe.get("outcome")
        if outcome in PROBE_REFUTING_OUTCOMES:
            return READINESS_BLOCKED, (
                f"last dial-out probe did not reach it "
                f"({outcome}, {probe.get('ts')})")
        if outcome == PROBE_CONNECTED:
            age = _age_seconds(probe.get("ts"), now)
            if age is not None and age <= DIALOUT_PROBE_FRESH_SEC:
                return READINESS_VERIFIED, None
        # Any other probe result carries no verdict; fall through to config.

    if not (dev_cfg.sip_uri or "").strip():
        return READINESS_BLOCKED, "has no SIP URI, so Pexip cannot dial it"
    if not dev_cfg.auto_answer:
        return READINESS_BLOCKED, "does not auto-answer, so a dial-out would ring unanswered"
    return READINESS_UNPROVEN, None


def compute_class_readiness(participants, vmr_alias, fleet, config_devices,
                            known_vmr_aliases=None, dialout_probes=None,
                            now=None, registered_aliases=None, *,
                            destination_kind, external_mode, destination,
                            dial_direction, handoffs=None,
                            pexip_configured=True):
    """Pre-class readiness for an occurrence.

    `ready` means no blocker was observed. `dialout_state` is a separate
    tri-state, VERIFIED only from a recorded probe. `destination` is what
    the class's rooms dial. `handoffs` maps a room to the destinations of
    other live classes it is in that end by this class's bell (#550): a
    room in one of those calls is about to be freed by teardown, not busy.
    With no Pexip configured a bridged class cannot reach its far end, and
    the Pexip dial-out checks do not apply.
    """
    handoffs = handoffs or {}
    by_name = {d.name: d for d in (config_devices or [])}
    probes = dialout_probes or {}
    now = now or datetime.now()
    rooms = []
    reasons = []
    dialout_warnings = []
    connected_rooms = []
    own_destination = destination

    # A direct-external class has no conference of ours, so the VMR check is
    # skipped by kind, not by the blank-alias guard.
    direct_external = is_direct_external(destination_kind, external_mode)

    if (not pexip_configured and _is_external_kind(destination_kind)
            and external_mode == MODE_BRIDGED):
        reasons.append("bridged through Pexip, which is not configured, so "
                       "nothing dials the far end; make the series direct")

    vmr_exists = True
    if not direct_external and known_vmr_aliases is not None and vmr_alias:
        vmr_exists = vmr_alias in known_vmr_aliases
        if not vmr_exists:
            reasons.append(f"VMR {vmr_alias} missing on Pexip")

    all_rooms_ready = True
    for name in participants:
        dev_cfg = by_name.get(name)
        poller_row = fleet.get(name, {})
        status = poller_row.get("status")

        in_config = dev_cfg is not None
        reachable = (status not in (STATUS_DOWN, None)) if in_config else False
        in_a_call = (status == STATUS_IN_CALL
                     or (poller_row.get("call_info") is not None))
        # Only a call positively identified as the class's own is not busy.
        in_class_call = in_a_call and is_class_own_call(
            (poller_row.get("call_info") or {}).get("far_end"), own_destination)
        far_end = (poller_row.get("call_info") or {}).get("far_end")
        handing_off = in_a_call and not in_class_call and any(
            is_class_own_call(far_end, other)
            for other in handoffs.get(name, ()))
        busy = in_a_call and not in_class_call and not handing_off

        if not in_config:
            all_rooms_ready = False
            reasons.append(f"{name} not in config")
        elif not reachable:
            all_rooms_ready = False
            reasons.append(f"{name} is DOWN")
        elif busy:
            all_rooms_ready = False
            reasons.append(f"{name} is busy in another call")
        else:
            if (not direct_external and pexip_configured
                    and dial_direction == DIAL_DIRECTION_PEXIP):
                if not (dev_cfg.sip_uri or "").strip():
                    all_rooms_ready = False
                    reasons.append(f"{name} has no SIP URI configured")
                if not dev_cfg.auto_answer:
                    all_rooms_ready = False
                    reasons.append(f"{name} does not auto-answer")
            if in_class_call:
                connected_rooms.append(name)

        probe = probes.get(name)
        if pexip_configured and not direct_external:
            dialout_state, warning = _dialout_state(
                in_config, reachable, busy, dev_cfg, probe, now,
                registered_aliases=registered_aliases)
        else:
            # No Pexip dial-out exists to be ready or not.
            dialout_state, warning = READINESS_UNPROVEN, None
        if warning:
            dialout_warnings.append(f"{name} {warning}")

        rooms.append({
            "device_name": name,
            "reachable": reachable,
            "in_config": in_config,
            "busy": busy,
            "in_class_call": in_class_call,
            "auto_answer": bool(dev_cfg and dev_cfg.auto_answer),
            "dialout_ready": dialout_state,
            "dialout_checked_at": (probe or {}).get("ts"),
            "dialout_outcome": (probe or {}).get("outcome"),
        })

    ready = (vmr_exists and all_rooms_ready and len(participants) > 0
             and not (not pexip_configured
                      and _is_external_kind(destination_kind)
                      and external_mode == MODE_BRIDGED))

    # Kept separate from `ready`: a class can run while dial-out to a room is broken.
    states = [r["dialout_ready"] for r in rooms]
    if not states:
        dialout_state = READINESS_UNPROVEN      # a class with no rooms proves nothing
    elif READINESS_BLOCKED in states:
        dialout_state = READINESS_BLOCKED
    elif all(s == READINESS_VERIFIED for s in states):
        dialout_state = READINESS_VERIFIED
    else:
        dialout_state = READINESS_UNPROVEN

    return {
        "ready": ready,
        "dialout_state": dialout_state,
        "reasons": reasons,
        "dialout_warnings": dialout_warnings,
        "rooms": rooms,
        "vmr_exists": vmr_exists,
        "connected_rooms": connected_rooms,
    }
