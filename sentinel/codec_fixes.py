"""Typed, stale-safe prepare/apply operations for codec repairs.

Every apply re-reads the live device, refuses a changed plan, records the
complete before-state before the first command, and verifies after writing.
"""

import hashlib
import hmac
import json
import re
import secrets
import socket
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from .codec import CodecClient, _xml_escape

LISTENPORT_OFF = ("<Configuration><SIP><ListenPort>Off</ListenPort>"
                  "</SIP></Configuration>")
# Retired feedback servers are fleet data: config.http_feedback (#473),
# passed in as {lower-cased host: reason}. None retires nothing.
BACKUP_DIR = Path("backups/agent-writes")
# Waits after a write before reading the codec back.
LISTENPORT_SETTLE_SEC = 15
HTTP_FEEDBACK_SETTLE_SEC = 8
# How long a rebooting codec has to answer with a lower uptime, and how
# often it is asked.
REBOOT_WAIT_SEC = 300
REBOOT_POLL_SEC = 10
# Plans belong to this process, like agent jobs. A keyed fingerprint detects
# credential changes without exposing an offline password-guessing oracle.
# After a restart, prepare again rather than reuse a saved plan.
_DEVICE_PLAN_KEY = secrets.token_bytes(32)


class StalePlanError(RuntimeError):
    pass


class ApplyRefusedError(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _device_dict(device):
    public = {key: getattr(device, key) for key in
              ("name", "school", "ip", "port", "protocol", "sip_uri",
               "type", "monitor", "auto_answer")}
    identity = dict(public, username=device.username, password=device.password)
    public["fingerprint"] = hmac.new(
        _DEVICE_PLAN_KEY, _fingerprint(identity).encode("ascii"),
        hashlib.sha256).hexdigest()
    return public


def _fingerprint(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _resolve_plan_device(row, device_resolver):
    if device_resolver is None:
        raise ApplyRefusedError("apply requires a live device_resolver; "
                                "credentials are never read from a plan")
    planned = row["device"]
    name = planned["name"]
    current = device_resolver(name)
    if current is None:
        raise StalePlanError(f"{name}: device is no longer configured")
    if _device_dict(current) != planned:
        raise StalePlanError(f"{name}: device configuration or plan changed; "
                             "prepare again")
    return current


def write_backup(plan, backup_dir=BACKUP_DIR):
    """Persist a plan's before-state, returning the created path."""
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
    destination = backup_dir / f"{plan['kind']}_{stamp}.json"
    destination.write_text(json.dumps(plan, indent=2, sort_keys=True,
                                      default=str) + "\n", encoding="utf-8")
    return str(destination)


def read_listenport(codec, device):
    body, _protocol, _latency = codec.get(
        device, "/getxml?location=/Configuration/SIP")
    match = re.search(rb"<ListenPort[^>]*>([^<]*)<", body)
    return match.group(1).decode("ascii", "replace").strip() if match else None


def sip_port_open(ip, port, timeout=2.0, create_connection=socket.create_connection):
    try:
        with create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def binding_for(pexip, sip_uri):
    alias = (sip_uri or "").strip().lower()
    if not alias:
        return None
    live_nodes = {str(row.get("address")) for row in pexip.get_worker_vms()
                  if row.get("address")}
    for registration in pexip.get_registrations():
        if (str(registration.get("alias") or "").strip().lower() == alias
                and str(registration.get("node")) in live_nodes):
            return registration
    return None


def prepare_listenport(codec, pexip, devices):
    rows = []
    errors = []
    for device in devices:
        try:
            before = read_listenport(codec, device)
            binding = binding_for(pexip, device.sip_uri) if pexip else None
        except Exception as exc:
            errors.append({"device_name": device.name,
                           "error": f"{type(exc).__name__}: {exc}"})
            continue
        row = {"device": _device_dict(device), "before": before,
               "binding_before": binding, "action": "set_off" if before != "Off" else "none"}
        row["baseline"] = _fingerprint({"before": before, "binding": binding})
        rows.append(row)
    return {"kind": "listenport", "prepared_at": _now(), "rows": rows,
            "errors": errors}


def _refuse_if_busy(idle_fn, device, results, skipped):
    """Re-ask idle_fn just before touching a room and stop the job if it is
    busy: the up-front check may be minutes old by now."""
    if idle_fn is None:
        return
    idle, detail = idle_fn(device)
    if not idle:
        done = ", ".join(r["device_name"] for r in results) or "none"
        raise ApplyRefusedError(
            f"{device.name}: room became busy ({detail}); {skipped}. "
            f"Job stopped; rooms already done: {done}")


def apply_listenport(plan, codec, pexip=None, backup_dir=BACKUP_DIR,
                     idle_fn=None, verify_fn=None, device_resolver=None):
    if plan.get("kind") != "listenport" or not isinstance(plan.get("rows"), list):
        raise ValueError("not a ListenPort plan")
    checked = []
    for row in plan["rows"]:
        device = _resolve_plan_device(row, device_resolver)
        current = read_listenport(codec, device)
        binding = binding_for(pexip, device.sip_uri) if pexip else None
        if _fingerprint({"before": current, "binding": binding}) != row["baseline"]:
            raise StalePlanError(f"{device.name}: ListenPort or registration changed since prepare")
        expected_action = "set_off" if current != "Off" else "none"
        if row.get("action") != expected_action:
            raise StalePlanError(f"{device.name}: planned ListenPort action was altered")
        if idle_fn is not None:
            idle, detail = idle_fn(device)
            if not idle:
                raise ApplyRefusedError(f"{device.name}: {detail}")
        checked.append((row, device))
    backup = write_backup(plan, backup_dir)
    results = []
    for row, device in checked:
        wrote = row["action"] == "set_off"
        if wrote:
            _refuse_if_busy(idle_fn, device, results, "not written")
            response = codec.post_command(device, LISTENPORT_OFF)
            codec._check_command_response(response, "set SIP ListenPort")
            time.sleep(LISTENPORT_SETTLE_SEC)
        after = read_listenport(codec, device)
        ports = [port for port in (5060, 5061) if sip_port_open(device.ip, port)]
        if after != "Off" or ports:
            raise ApplyRefusedError(
                f"{device.name}: verification failed (ListenPort={after!r}, open_ports={ports})")
        binding_after = binding_for(pexip, device.sip_uri) if pexip else None
        if verify_fn is not None:
            _refuse_if_busy(idle_fn, device, results, "not verified")
        verification = verify_fn(device) if verify_fn is not None else None
        if (verification is not None
                and verification.get("outcome") != "connected"):
            raise ApplyRefusedError(
                f"{device.name}: verification dial did not connect "
                f"({verification.get('outcome')}: {verification.get('detail')})")
        results.append({"device_name": device.name, "wrote": wrote,
                        "before": row["before"], "after": after,
                        "open_ports": ports, "verification": verification,
                        "binding_after": binding_after})
    return {"kind": "listenport", "backup": backup, "results": results,
            "errors": list(plan.get("errors", []))}


def _host_of(url):
    match = re.match(r"https?://([^/:]+)", (url or "").strip(), re.I)
    return match.group(1).lower() if match else ""


def read_feedback(codec, device):
    body, _protocol, _latency = codec.get(
        device, "/getxml?location=/Status/HttpFeedback")
    root = ET.fromstring(body)
    slots = []
    for node in root.iter():
        if node.tag.split("}")[-1] != "HttpFeedback":
            continue
        url = status = None
        expressions = []
        for child in node:
            tag = child.tag.split("}")[-1]
            value = (child.text or "").strip()
            if tag == "URL":
                url = value
            elif tag == "Status":
                status = value
            elif tag == "Expression" and value:
                expressions.append(value)
        if url:
            slots.append({"slot": node.get("item"), "url": url,
                          "status": status, "expressions": expressions})
    return slots


def in_a_call(codec, device):
    try:
        xml, _protocol, _latency = codec.fetch_status_xml(device)
        return bool(CodecClient.parse_status(xml).get("calls"))
    except Exception:
        return True


def plan_for(slots, retired=None):
    """Return removals and repairs for tuple or dictionary slot records.

    A slot posting to a retired server (`retired`, from
    config.http_feedback.retired_hosts()) is removed
    whatever its Status: OK only means the codec has not tried since the
    server went away. Rooms may end with no slots at all; Sentinel polls
    and consumes no feedback. The rest acts only when a surviving slot has
    Failed: a duplicate URL is removed, and a failed slot that is the
    room's last live route is re-registered against the same URL.
    """
    retired = retired or {}
    tuples = [(s["slot"], s["url"], s.get("status"), s.get("expressions", []))
              if isinstance(s, dict) else tuple(s) for s in slots]
    removals, repairs = [], []
    live = []
    for row in tuples:
        reason = retired.get(_host_of(row[1]))
        if reason:
            removals.append((row[0], row[1], row[2], reason))
        else:
            live.append(row)
    if not any(_is_failed(row[2]) for row in live):
        return removals, repairs
    survivors, seen_urls = [], set()
    for slot, url, status, expressions in live:
        if url in seen_urls:
            removals.append((slot, url, status, "duplicate of an earlier slot"))
        else:
            survivors.append((slot, url, status, expressions))
        seen_urls.add(url)
    if not any(not _is_failed(row[2]) for row in survivors):
        for slot, url, status, expressions in survivors:
            if _is_failed(status):
                repairs.append((slot, url, status, expressions, url,
                                "re-registering the same URL: this is the "
                                "room's only live route and it is stuck"))
    return removals, repairs


def _is_failed(status):
    return (status or "").strip().lower() == "failed"


def deregister(codec, device, slot):
    xml = (f'<Command><HttpFeedback><Deregister command="True">'
           f'<FeedbackSlot>{_xml_escape(str(slot))}</FeedbackSlot>'
           f'</Deregister></HttpFeedback></Command>')
    CodecClient._check_command_response(codec.post_command(device, xml),
                                        f"deregister slot {slot}")


def register(codec, device, slot, url, expressions):
    parts = [f"<ServerUrl>{_xml_escape(url)}</ServerUrl>", "<Format>XML</Format>",
             f"<FeedbackSlot>{_xml_escape(str(slot))}</FeedbackSlot>"]
    for index, expression in enumerate(expressions, start=1):
        parts.append(f'<Expression item="{index}">{_xml_escape(expression)}</Expression>')
    xml = (f'<Command><HttpFeedback><Register command="True">'
           f'{"".join(parts)}</Register></HttpFeedback></Command>')
    CodecClient._check_command_response(codec.post_command(device, xml),
                                        f"register slot {slot}")


def prepare_http_feedback(codec, devices, retired=None):
    rows = []
    errors = []
    for device in devices:
        try:
            slots = read_feedback(codec, device)
        except Exception as exc:
            errors.append({"device_name": device.name,
                           "error": f"{type(exc).__name__}: {exc}"})
            continue
        removals, repairs = plan_for(slots, retired)
        if removals or repairs:
            rows.append({"device": _device_dict(device), "before": slots,
                         "removals": removals, "repairs": repairs,
                         "baseline": _fingerprint(slots)})
    return {"kind": "http_feedback", "prepared_at": _now(), "rows": rows,
            "errors": errors}


def apply_http_feedback(plan, codec, backup_dir=BACKUP_DIR,
                        device_resolver=None, retired=None):
    if plan.get("kind") != "http_feedback" or not isinstance(plan.get("rows"), list):
        raise ValueError("not an HttpFeedback plan")
    checked = []
    for row in plan["rows"]:
        device = _resolve_plan_device(row, device_resolver)
        current = read_feedback(codec, device)
        if _fingerprint(current) != row["baseline"]:
            raise StalePlanError(f"{device.name}: HttpFeedback changed since prepare")
        expected_removals, expected_repairs = plan_for(current, retired)
        if (_fingerprint(expected_removals) != _fingerprint(row.get("removals"))
                or _fingerprint(expected_repairs) != _fingerprint(row.get("repairs"))):
            raise StalePlanError(f"{device.name}: planned HttpFeedback actions were altered")
        if in_a_call(codec, device):
            raise ApplyRefusedError(f"{device.name}: codec is in a call or unreadable")
        checked.append((row, device))
    backup = write_backup(plan, backup_dir)
    for row, device in checked:
        for slot, _url, _status, _reason in row["removals"]:
            deregister(codec, device, slot)
        for slot, _url, _status, expressions, new_url, _reason in row["repairs"]:
            deregister(codec, device, slot)
            register(codec, device, slot, new_url, expressions)
    if checked:
        time.sleep(HTTP_FEEDBACK_SETTLE_SEC)
    results = []
    for row, device in checked:
        after = read_feedback(codec, device)
        # Verification is outcome-oriented: no planned-to-remove URL may
        # remain and repaired slots must carry their requested target.
        by_slot = {str(item["slot"]): item for item in after}
        for _slot, old_url, _status, _reason in row["removals"]:
            if any(item["url"] == old_url for item in after):
                raise ApplyRefusedError(f"{device.name}: stale URL remains after apply")
        for slot, _old, _status, _expr, new_url, _reason in row["repairs"]:
            if by_slot.get(str(slot), {}).get("url") != new_url:
                raise ApplyRefusedError(f"{device.name}: repaired slot {slot} did not verify")
        results.append({"device_name": device.name, "after": after})
    return {"kind": "http_feedback", "backup": backup, "results": results,
            "errors": list(plan.get("errors", []))}


REBOOT_COMMAND = ('<Command><SystemUnit><Boot command="True"/>'
                  '</SystemUnit></Command>')


def read_reboot_state(codec, device):
    """One /Status read reduced to identity (model, sw_version), the
    verification signal (uptime_sec) and the refusal gate (calls)."""
    xml, _protocol, _latency = codec.fetch_status_xml(device)
    status = CodecClient.parse_status(xml)
    return {"uptime_sec": status.get("uptime_sec"),
            "model": status.get("model"),
            "sw_version": status.get("sw_version"),
            "calls": len(status.get("calls") or [])}


def _reboot_identity(state):
    return _fingerprint({"model": state["model"],
                         "sw_version": state["sw_version"]})


def prepare_reboot(codec, devices):
    rows = []
    errors = []
    for device in devices:
        try:
            state = read_reboot_state(codec, device)
        except Exception as exc:
            errors.append({"device_name": device.name,
                           "error": f"{type(exc).__name__}: {exc}"})
            continue
        rows.append({"device": _device_dict(device), "before": state,
                     "action": "reboot",
                     "baseline": _reboot_identity(state)})
    return {"kind": "reboot", "prepared_at": _now(), "rows": rows,
            "errors": errors}


def _check_reboot_hours(config, allow_school_hours, stopped=""):
    if (config is not None and not allow_school_hours
            and config.in_school_hours()):
        raise ApplyRefusedError(
            f"refusing to reboot during school hours ({config.school_hours}); "
            f"pass override_school_hours to force{stopped}")


def _check_reboot_room(codec, device, row, stopped=""):
    state = read_reboot_state(codec, device)
    if _reboot_identity(state) != row["baseline"]:
        raise StalePlanError(
            f"{device.name}: codec identity changed since prepare{stopped}")
    if state["calls"]:
        raise ApplyRefusedError(f"{device.name}: codec is in a call{stopped}")
    return state


def apply_reboot(plan, codec, config=None, allow_school_hours=False,
                 backup_dir=BACKUP_DIR, device_resolver=None):
    """Reboot each planned codec, one at a time, and verify each came back.

    Refuses in school hours without an override, and refuses a room that is
    in a call or is no longer the planned codec, checked up front and again
    before its Boot. A room counts as rebooted only once /Status answers
    with a reset uptime.
    """
    if plan.get("kind") != "reboot" or not isinstance(plan.get("rows"), list):
        raise ValueError("not a reboot plan")
    if not plan["rows"]:
        raise ApplyRefusedError("the plan contains no rooms to reboot")
    _check_reboot_hours(config, allow_school_hours)
    checked = []
    for row in plan["rows"]:
        device = _resolve_plan_device(row, device_resolver)
        _check_reboot_room(codec, device, row)
        checked.append((row, device))
    backup = write_backup(plan, backup_dir)
    results = []
    for row, device in checked:
        # Gate again: earlier rooms may have held the job for minutes.
        done = ", ".join(r["device_name"] for r in results) or "none"
        stopped = f". Job stopped; rooms already rebooted: {done}"
        _check_reboot_hours(config, allow_school_hours, stopped)
        state = _check_reboot_room(codec, device, row, stopped)
        CodecClient._check_command_response(
            codec.post_command(device, REBOOT_COMMAND),
            "SystemUnit Boot")
        uptime_before = state["uptime_sec"]
        deadline = time.monotonic() + REBOOT_WAIT_SEC
        went_down = False
        verified = None
        while time.monotonic() < deadline:
            time.sleep(REBOOT_POLL_SEC)
            try:
                after = read_reboot_state(codec, device)
            except Exception:
                # Dropping off is the reboot starting; a codec with no
                # uptime can then verify on coming back.
                went_down = True
                continue
            # The old uptime keeps answering briefly after Boot; only a
            # lower one (or an answer after an outage) proves the reboot.
            uptime_after = after["uptime_sec"]
            if (uptime_before is not None and uptime_after is not None
                    and uptime_after < uptime_before):
                verified = after
                break
            if uptime_before is None and went_down:
                verified = after
                break
        if verified is None:
            raise ApplyRefusedError(
                f"{device.name}: codec did not verifiably come back within "
                f"{REBOOT_WAIT_SEC}s of the Boot command")
        results.append({"device_name": device.name, "rebooted": True,
                        "uptime_before": uptime_before,
                        "uptime_after": verified["uptime_sec"]})
    return {"kind": "reboot", "backup": backup, "results": results,
            "errors": list(plan.get("errors", []))}
