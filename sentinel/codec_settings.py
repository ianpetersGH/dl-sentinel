"""Typed, stale-safe prepare/apply for arbitrary codec xConfiguration
settings, and the read-only single-room getxml read.

A setting is named by its path in the form the `codec_configs/` baselines
use, e.g. ``HttpFeedback TlsVerify`` or ``Video Output Connector 2
MonitorRole``. Prepare reads each room's live value (one getxml per room);
apply takes the exact plan, re-reads every room and refuses the job if any
row moved, saves the before-state under `backups/agent-writes/`, writes
each room's changes as one `/putxml` Configuration document, reads back,
and reports each room. A room that fails does not stop the others.

Paths that can cut Sentinel off from a codec, or that a safer named tool
owns, are refused unless the caller passes `allow_risky` at both prepare
and apply (RISKY_PATHS).
"""

import re
import time
import xml.etree.ElementTree as ET

from .codec import CodecClient
from .codec_config import flatten, localname, slug
from .codec_fixes import (BACKUP_DIR, StalePlanError, _device_dict,
                          _fingerprint, _now, _resolve_plan_device,
                          write_backup)

KIND = "codec_config"

# Paths that can cut Sentinel off from the codec, or that a safer named
# tool owns. Matched on name segments (indexes ignored, case-insensitive);
# a trailing "*" is a name prefix, and a shorter pattern covers its whole
# subtree. Writing one needs allow_risky at prepare and at apply.
RISKY_PATHS = (
    # prepare/apply_listenport writes it and proves a dial afterwards.
    (("SIP", "ListenPort"), "use prepare_listenport / apply_listenport, "
                            "which verifies a dial-out afterwards"),
    # HTTP/HTTPS (and the XML API itself) are how Sentinel reaches the codec.
    (("NetworkServices", "HTTP*"), "Sentinel reaches the codec over HTTP(S)"),
    (("NetworkServices", "XMLAPI"), "Sentinel drives the codec through the "
                                    "XML API"),
    # Addressing, VLAN, DNS, IP stack and 802.1X can take the codec off the
    # network Sentinel reaches it on.
    (("Network", "IPv4"), "can change the address Sentinel reaches"),
    (("Network", "IPv6"), "can change the address Sentinel reaches"),
    (("Network", "IPStack"), "can drop the IPv4 stack Sentinel uses"),
    (("Network", "VLAN"), "can move the codec off its network"),
    (("Network", "DNS"), "breaks name resolution for SIP and feedback"),
    (("Network", "IEEE8021X"), "can keep the codec off the network"),
    # The accounts and policy Sentinel signs in with.
    (("UserManagement",), "can lock Sentinel's account out"),
    (("Security",), "can lock Sentinel's account out"),
    # A provisioning manager (TMS/CUCM/Webex) can overwrite everything.
    (("Provisioning", "Mode"), "hands the codec to a provisioning manager"),
    (("Provisioning", "ExternalManager"), "hands the codec to a "
                                          "provisioning manager"),
)

# A codec answers these as "***", so a write could never be read back to
# verify, and the value would land in plain text in the backup.
SECRET_LEAF = re.compile(r"(password|passphrase|secret)$", re.I)

NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
INDEX = re.compile(r"^[0-9]{1,3}$")
MAX_SEGMENTS = 12
MAX_VALUE_LEN = 1024
MAX_SETTINGS = 50
CONFIG_SETTLE_SEC = 3

# Per-setting outcomes of a prepare row.
CHANGE = "change"
UNCHANGED = "unchanged"
NOT_SUPPORTED = "not_supported"
NEEDS_INDEX = "needs_index"
NOT_A_SETTING = "not_a_setting"

MATCHES_NOTE = (
    "The settings written to these rooms now equal the committed baseline "
    "again, so there is nothing to re-snapshot for them. Only the written "
    "settings were compared: start_codec_config_check reads a whole room.")
ACCEPT_NOTE = (
    "Accepting this change means re-snapshotting the baseline: until "
    "codec_configs/ is refreshed for these rooms, the nightly drift check "
    "raises Config drift for every changed setting. To accept it, run "
    "start_codec_config_snapshot with these rooms and commit each row's "
    "snapshot_file into codec_configs/. To undo it, pass `rollback` to "
    "prepare_codec_config, review, and apply that plan.")

# read_codec: getxml locations under these roots only.
READ_ROOTS = ("Status", "Configuration")
# The document a codec sends for a location that holds nothing right now.
EMPTY_RESULT = "EmptyResult"
READ_XML_LIMIT = 200_000


class PathError(ValueError):
    """A setting path, value or settings map the caller must fix."""


class RiskyPathError(PathError):
    """A RISKY_PATHS setting asked for without allow_risky."""


def parse_path(path):
    """`'Video Output Connector 2 MonitorRole'` -> the canonical string and
    ``[(name, index or None), ...]``. An optional leading `xConfiguration`
    is dropped, so a baseline line's path pastes straight in."""
    if not isinstance(path, str):
        raise PathError("a setting path must be a string")
    tokens = path.split()
    if tokens and tokens[0].lower() == "xconfiguration":
        tokens = tokens[1:]
    if not tokens:
        raise PathError("a setting path cannot be empty")
    if len(tokens) > MAX_SEGMENTS * 2:
        raise PathError(f"{path!r}: too many path segments")
    segments = []
    for token in tokens:
        if INDEX.match(token):
            if not segments or segments[-1][1] is not None:
                raise PathError(f"{path!r}: index {token} must follow a name")
            segments[-1] = (segments[-1][0], str(int(token)))
        elif NAME.match(token):
            segments.append((token, None))
        else:
            raise PathError(f"{path!r}: {token!r} is not a setting name "
                            f"or an index")
    if len(segments) > MAX_SEGMENTS:
        raise PathError(f"{path!r}: too many path segments")
    canonical = " ".join(
        name if index is None else f"{name} {index}"
        for name, index in segments)
    return canonical, segments


def _segment_matches(pattern, name):
    if pattern.endswith("*"):
        return name.lower().startswith(pattern[:-1].lower())
    return name.lower() == pattern.lower()


def risky_reason(segments):
    """Why this path is risky, or None."""
    names = [name for name, _index in segments]
    for pattern, reason in RISKY_PATHS:
        if len(names) >= len(pattern) and all(
                _segment_matches(p, n)
                for p, n in zip(pattern, names, strict=False)):
            return reason
    return None


def _value(path, value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise PathError(f"{path}: the value must be a string (or a whole "
                        f"number)")
    value = str(value).strip()
    if len(value) > MAX_VALUE_LEN:
        raise PathError(f"{path}: the value is longer than {MAX_VALUE_LEN} "
                        f"characters")
    if any(ord(ch) < 32 for ch in value):
        raise PathError(f"{path}: the value contains a control character "
                        f"or a line break")
    return value


def normalize_settings(settings, allow_risky=False, label="settings"):
    """Validate `{path: value}` -> `{canonical path: value}`. Raises
    PathError for a bad path or value, RiskyPathError for a risky path
    without allow_risky."""
    if not isinstance(settings, dict):
        raise PathError(f"{label} must be an object of "
                        f"{{setting path: value}}")
    if len(settings) > MAX_SETTINGS:
        raise PathError(f"{label}: at most {MAX_SETTINGS} settings per call")
    normalized = {}
    risky = []
    for path, value in settings.items():
        canonical, segments = parse_path(path)
        if SECRET_LEAF.search(segments[-1][0]):
            raise PathError(
                f"{canonical}: a password-type setting reads back as *** "
                f"and cannot be verified; it is not written by this tool")
        if canonical in normalized:
            raise PathError(f"{canonical} is given twice")
        normalized[canonical] = _value(canonical, value)
        reason = risky_reason(segments)
        if reason:
            risky.append(f"{canonical} ({reason})")
    if risky and not allow_risky:
        raise RiskyPathError(
            "refusing risky setting(s) without allow_risky: "
            + "; ".join(risky))
    return normalized


def normalize_request(rooms, settings=None, room_settings=None,
                      allow_risky=False):
    """The prepare request as `{room: {canonical path: value}}`, in room
    order. `settings` applies to every room; `room_settings` adds or
    overrides per room (rollback uses it). Every room needs at least one
    setting."""
    if not isinstance(rooms, list) or not rooms or any(
            not isinstance(name, str) for name in rooms):
        raise PathError("rooms is required: a list of exact device names")
    common = (normalize_settings(settings, allow_risky)
              if settings is not None else {})
    per_room = room_settings if room_settings is not None else {}
    if not isinstance(per_room, dict):
        raise PathError("room_settings must be an object of "
                        "{room: {setting path: value}}")
    unknown = sorted(set(per_room) - set(rooms))
    if unknown:
        raise PathError(f"room_settings names room(s) not in rooms: "
                        f"{', '.join(unknown)}")
    wanted = {}
    for name in rooms:
        merged = dict(common)
        if name in per_room:
            merged.update(normalize_settings(
                per_room[name], allow_risky, label=f"room_settings[{name}]"))
        if not merged:
            raise PathError(f"{name}: no settings given (settings or "
                            f"room_settings)")
        wanted[name] = merged
    return wanted


# -- reading -----------------------------------------------------------

def _location(paths):
    """The narrowest getxml location covering every path: the shared name
    prefix of their sections, at least the top-level node."""
    sections = [[name for name, _i in parse_path(p)[1][:-1]] for p in paths]
    prefix = []
    for parts in zip(*sections, strict=False):
        if all(part == parts[0] for part in parts):
            prefix.append(parts[0])
        else:
            break
    if not prefix:
        tops = {parse_path(p)[1][0][0] for p in paths}
        prefix = [tops.pop()] if len(tops) == 1 else []
    return "/Configuration" + "".join(f"/{name}" for name in prefix)


def _configuration_root(body):
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    return root if localname(root.tag) == "Configuration" else None


def read_configuration(codec, device, paths):
    """`(root, location)`: the room's Configuration document covering
    `paths`. A narrow read that fails or is not answered with a
    Configuration document (TC7 has no HttpFeedback section, say, and
    software differs in how it says so) falls back to the whole
    Configuration once, so a missing setting reads as not_supported; only
    a failed whole read is an error."""
    location = _location(paths)
    body = None
    try:
        body, _protocol, _latency = codec.get(
            device, f"/getxml?location={location}")
    except Exception:
        if location == "/Configuration":
            raise
    root = _configuration_root(body) if body is not None else None
    if root is None and location != "/Configuration":
        location = "/Configuration"
        body, _protocol, _latency = codec.get(
            device, f"/getxml?location={location}")
        root = _configuration_root(body)
    if root is None:
        raise ValueError(f"the codec did not answer {location} with a "
                         f"Configuration document")
    return root, location


def _tc_style(root):
    """TC7 puts item="1" on every node; CE only on indexed ones."""
    children = list(root)
    return bool(children) and all(child.get("item") for child in children)


def resolve(root, segments):
    """Find one setting in a Configuration document.

    Returns `(status, value, write_path, detail)`. `write_path` is the
    `[(name, item or None)]` the write document uses: the live node's own
    item attribute, except TC7's item="1" on a node with no siblings of its
    name, which TC7 accepts without (as the ListenPort write proves)."""
    tc_style = _tc_style(root)
    node = root
    write_path = []
    for depth, (name, index) in enumerate(segments):
        candidates = [child for child in node
                      if localname(child.tag).lower() == name.lower()]
        if not candidates:
            where = " ".join(n for n, _i in segments[:depth + 1])
            return NOT_SUPPORTED, None, None, (
                f"this codec has no {where!r}")
        if index is not None:
            chosen = [c for c in candidates if c.get("item") == index]
            if not chosen and index == "1" and len(candidates) == 1:
                chosen = candidates
            if not chosen:
                items = ", ".join(c.get("item") or "-" for c in candidates)
                return NOT_SUPPORTED, None, None, (
                    f"{name} {index} does not exist here (items: {items})")
        elif len(candidates) == 1:
            chosen = candidates
        else:
            items = ", ".join(c.get("item") or "-" for c in candidates)
            return NEEDS_INDEX, None, None, (
                f"{name} has several instances here; name one of: {items}")
        node = chosen[0]
        item = node.get("item")
        if item is not None and tc_style and item == "1" \
                and len(candidates) == 1:
            item = None
        write_path.append((localname(node.tag), item))
    if len(node):
        return NOT_A_SETTING, None, None, (
            "this path is a section, not a setting; name a setting inside it")
    return "found", (node.text or "").strip(), write_path, None


def _identity(root):
    return {"product": root.get("product"), "version": root.get("version")}


def _row_settings(root, wanted):
    """Per-setting rows for one room: current, desired, status."""
    rows = []
    for path, desired in wanted.items():
        _canonical, segments = parse_path(path)
        status, current, write_path, detail = resolve(root, segments)
        if status == "found":
            # Codec enumerations take any case and store their own.
            same = (current == desired
                    or current.casefold() == desired.casefold())
            status = UNCHANGED if same else CHANGE
        row = {"path": path, "current": current, "desired": desired,
               "status": status,
               "write_path": ([list(seg) for seg in write_path]
                              if write_path else None)}
        if detail:
            row["detail"] = detail
        rows.append(row)
    return rows


def _call_state(codec, device):
    """True / False in a call; None when /Status could not be read."""
    try:
        xml, _protocol, _latency = codec.fetch_status_xml(device)
        return bool(CodecClient.parse_status(xml).get("calls"))
    except Exception:
        return None


def _baseline(identity, settings):
    return _fingerprint({"identity": identity, "settings": [
        (s["path"], s["status"], s["current"], s["desired"],
         s["write_path"]) for s in settings]})


def _read_row(codec, device, wanted):
    root, location = read_configuration(codec, device, list(wanted))
    identity = _identity(root)
    settings = _row_settings(root, wanted)
    return identity, location, settings


# -- prepare -----------------------------------------------------------

def prepare_codec_config(codec, devices, wanted, allow_risky=False):
    """Read each room's current value for each setting; write nothing.

    `wanted` is normalize_request's `{room: {path: value}}`. An unreachable
    room is an entry in `errors`, never a failed job. Prepare also serves
    as a fleet-wide read of one setting."""
    rows, errors = [], []
    for device in devices:
        try:
            identity, location, settings = _read_row(
                codec, device, wanted[device.name])
        except Exception as exc:
            errors.append({"device_name": device.name,
                           "error": f"{type(exc).__name__}: {exc}"})
            continue
        changes = [s for s in settings if s["status"] == CHANGE]
        rows.append({
            "device": _device_dict(device), "device_name": device.name,
            **identity, "location": location,
            "in_call": _call_state(codec, device),
            "settings": settings,
            "action": "write" if changes else "none",
            "baseline": _baseline(identity, settings)})
    return {"kind": KIND, "prepared_at": _now(),
            "allow_risky": bool(allow_risky),
            "room_settings": {name: dict(values)
                              for name, values in wanted.items()},
            "rows": rows, "errors": errors,
            "summary": _prepare_summary(rows, errors, wanted)}


def _prepare_summary(rows, errors, wanted):
    by_path = {}
    for row in rows:
        for setting in row["settings"]:
            counts = by_path.setdefault(setting["path"], {})
            counts[setting["status"]] = counts.get(setting["status"], 0) + 1
    summary = {"rooms_to_write": sum(r["action"] == "write" for r in rows),
               "rooms_unchanged": sum(r["action"] == "none" for r in rows),
               "rooms_unreachable": len(errors),
               "rooms_in_call": [r["device_name"] for r in rows
                                 if r["in_call"]],
               "by_path": by_path}
    asked = {path for values in wanted.values() for path in values}
    missing = sorted(path for path in asked
                     if rows and set(by_path.get(path, {})) == {NOT_SUPPORTED})
    if missing:
        summary["not_found_anywhere"] = missing
        summary["note"] = ("No room read has these settings; check the "
                           "spelling against codec_configs/ or "
                           "read_codec /Configuration.")
    return summary


# -- apply -------------------------------------------------------------

def build_configuration_xml(changes):
    """A `/putxml` Configuration document for `[(write_path, value)]`,
    merging shared sections, values and attributes escaped."""
    root = ET.Element("Configuration")
    for write_path, value in changes:
        node = root
        for name, item in write_path:
            if not NAME.match(name) or (item is not None
                                        and not INDEX.match(str(item))):
                raise PathError(f"bad path segment {name!r} {item!r}")
            match = next((child for child in node
                          if child.tag == name and child.get("item") == item),
                         None)
            if match is None:
                match = ET.SubElement(node, name)
                if item is not None:
                    match.set("item", str(item))
            node = match
        if len(node):
            raise PathError(f"{' '.join(n for n, _i in write_path)} is "
                            f"both a section and a setting")
        node.text = value
    # <URL></URL>, not <URL />: an emptied value is written as empty text.
    return ET.tostring(root, encoding="unicode", short_empty_elements=False)


def _check_plan(plan):
    if plan.get("kind") != KIND or not isinstance(plan.get("rows"), list):
        raise ValueError("not a codec config plan")
    if not isinstance(plan.get("room_settings"), dict):
        raise ValueError("the plan has no room_settings")


def apply_codec_config(plan, codec, allow_risky=False, skip_in_call=False,
                       backup_dir=BACKUP_DIR, device_resolver=None,
                       baseline_lookup=None):
    """Write a prepared plan. Refuses the whole job, before any write, if a
    risky path lacks allow_risky or any room changed since prepare; then
    writes room by room, and a room that fails is reported, not fatal."""
    _check_plan(plan)
    wanted = {}
    for name, values in plan["room_settings"].items():
        wanted[name] = normalize_settings(
            values, allow_risky, label=f"room_settings[{name}]")
    checked, stale = [], []
    for row in plan["rows"]:
        name = row.get("device_name") or row.get("device", {}).get("name")
        if name not in wanted:
            raise StalePlanError(f"{name}: the plan's row has no settings")
        device = _resolve_plan_device(row, device_resolver)
        try:
            identity, _location, settings = _read_row(
                codec, device, wanted[name])
        except Exception as exc:
            stale.append(f"{name}: could not re-read "
                         f"({type(exc).__name__}: {exc})")
            continue
        if (_baseline(identity, settings) != row.get("baseline")
                or settings != row.get("settings")):
            stale.append(f"{name}: settings or software changed since "
                         f"prepare")
            continue
        checked.append((device, settings))
    if stale:
        raise StalePlanError("re-run prepare_codec_config; nothing was "
                             "written. " + "; ".join(stale))
    backup = write_backup(plan, backup_dir)
    results = []
    written = []
    for device, settings in checked:
        result = _apply_room(codec, device, settings, skip_in_call)
        results.append(result)
        if result["wrote"]:
            written.append((device, result))
    if written:
        time.sleep(CONFIG_SETTLE_SEC)
    for device, result in written:
        _verify_room(codec, device, result)
    return _apply_result(plan, backup, results, allow_risky,
                         baseline_lookup)


def _apply_room(codec, device, settings, skip_in_call):
    changes = [s for s in settings if s["status"] == CHANGE]
    result = {"device_name": device.name, "status": UNCHANGED,
              "wrote": False, "in_call": None,
              "settings": [{"path": s["path"], "before": s["current"],
                            "desired": s["desired"], "status": s["status"]}
                           for s in settings]}
    if not changes:
        return result
    result["in_call"] = _call_state(codec, device)
    if skip_in_call and result["in_call"] is not False:
        result["status"] = "skipped_in_call"
        result["detail"] = ("in a call" if result["in_call"]
                            else "call state unreadable")
        return result
    try:
        xml = build_configuration_xml(
            [([tuple(seg) for seg in s["write_path"]], s["desired"])
             for s in changes])
        result["wrote"] = True
        CodecClient._check_command_response(
            codec.post_command(device, xml), "set configuration")
    except Exception as exc:
        result["status"] = "failed"
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def _verify_room(codec, device, result):
    """Read back the room's written settings; any mismatch fails it."""
    paths = [s["path"] for s in result["settings"] if s["status"] == CHANGE]
    try:
        root, _location = read_configuration(codec, device, paths)
    except Exception as exc:
        result["status"] = "failed"
        result.setdefault("error", f"read-back failed: "
                                   f"{type(exc).__name__}: {exc}")
        return
    mismatched = []
    for setting in result["settings"]:
        if setting["status"] != CHANGE:
            continue
        _c, segments = parse_path(setting["path"])
        _status, after, _w, _d = resolve(root, segments)
        setting["after"] = after
        setting["verified"] = (after is not None and after.casefold()
                               == setting["desired"].casefold())
        if not setting["verified"]:
            mismatched.append(f"{setting['path']} reads {after!r}, "
                              f"wanted {setting['desired']!r}")
    if mismatched:
        result["status"] = "failed"
        result["error"] = "; ".join(
            filter(None, [result.get("error"),
                          "read-back mismatch: " + "; ".join(mismatched)]))
    elif result["status"] != "failed":
        result["status"] = "verified"
    else:
        # The codec answered Error yet holds every value: say so.
        result["error"] += " (the read-back shows every value written)"


def _fold(path):
    """A setting path with every single-instance `1` index dropped, so the
    CE form (`Audio DefaultVolume`) and TC7's everything-indexed form
    (`Audio 1 DefaultVolume 1`) of one setting compare equal."""
    try:
        _canonical, segments = parse_path(path)
    except PathError:
        return None
    return " ".join(name if index in (None, "1") else f"{name} {index}"
                    for name, index in segments).casefold()


def _at_baseline(result, baseline):
    """Whether every setting this room's write changed now reads what the
    committed baseline has. False when one differs, or cannot be found."""
    if not baseline:
        return False
    folded = {_fold(path): value for path, value in baseline.items()}
    folded.pop(None, None)
    for setting in result["settings"]:
        after = setting.get("after")
        if after in (None, setting["before"]):
            continue
        on_file = folded.get(_fold(setting["path"]))
        if on_file is None or on_file.casefold() != after.casefold():
            return False
    return True


def _apply_result(plan, backup, results, allow_risky, baseline_lookup=None):
    counts = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    touched = [r for r in results if r["wrote"]]
    rollback = None
    if touched:
        rollback = {
            "rooms": [r["device_name"] for r in touched],
            "room_settings": {
                r["device_name"]: {s["path"]: s["before"]
                                   for s in r["settings"]
                                   if s["status"] == CHANGE}
                for r in touched}}
        if allow_risky:
            rollback["allow_risky"] = True
    # Rooms whose live values now differ from before, failures included:
    # those are the ones the drift check will flag.
    changed = [r["device_name"] for r in touched
               if any(s.get("after") not in (None, s["before"])
                      for s in r["settings"])]
    result = {"kind": KIND, "backup": backup,
              "ok": not any(r["status"] == "failed" for r in results),
              "counts": counts, "results": results,
              "errors": list(plan.get("errors", [])),
              "rollback": rollback}
    if changed:
        # A write that puts a room back to its baseline (a rollback, most
        # often) leaves nothing to accept; saying "re-snapshot" there would
        # lock in whatever else has drifted on that room.
        matches = []
        if baseline_lookup is not None:
            by_name = {r["device_name"]: r for r in touched}
            for name in changed:
                try:
                    baseline = baseline_lookup(name)
                except Exception:
                    baseline = None
                if _at_baseline(by_name[name], baseline):
                    matches.append(name)
        differs = [name for name in changed if name not in matches]
        result["baseline"] = {
            "rooms": differs,
            "files": [f"codec_configs/{slug(name)}.txt" for name in differs],
            "note": ACCEPT_NOTE if differs else MATCHES_NOTE}
        if matches:
            result["baseline"]["matches_again"] = matches
            if differs:
                result["baseline"]["matches_note"] = MATCHES_NOTE
    return result


# -- read_codec --------------------------------------------------------

def parse_location(location):
    """Validate a getxml location under /Status or /Configuration; returns
    the canonical `/Root/Name/...`. Names and numeric indexes only."""
    if not isinstance(location, str) or not location.strip():
        raise PathError("location is required, e.g. /Status/HttpFeedback")
    parts = [part for part in location.strip().split("/") if part]
    if not parts or parts[0].lower() not in {r.lower() for r in READ_ROOTS}:
        raise PathError("location must start with /Status or /Configuration")
    if len(parts) > MAX_SEGMENTS + 1:
        raise PathError("location has too many segments")
    root = next(r for r in READ_ROOTS if r.lower() == parts[0].lower())
    for part in parts[1:]:
        if not (NAME.match(part) or INDEX.match(part)):
            raise PathError(f"{part!r} is not a node name or index")
    return "/" + "/".join([root] + parts[1:])


def read_codec(codec, device, location, raw=False):
    """One getxml read of one room, flattened to the codec's own
    `xStatus ...` / `xConfiguration ...` lines (raw XML on request)."""
    location = parse_location(location)
    body, protocol, latency_ms = codec.get(
        device, f"/getxml?location={location}")
    text = body.decode("utf-8", "replace")
    result = {"room": device.name, "location": location,
              "protocol": protocol, "latency_ms": latency_ms}
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        result.update(lines=None, parse_error=str(exc),
                      xml=text[:READ_XML_LIMIT],
                      xml_truncated=len(text) > READ_XML_LIMIT)
        return result
    prefix = "xStatus " if location.startswith("/Status") \
        else "xConfiguration "
    answered = localname(root.tag)
    # A document with nothing in it has no lines (flatten would make one
    # nameless line of it).
    empty = not len(root) and not (root.text or "").strip()
    result.update(product=root.get("product"), version=root.get("version"),
                  lines=[] if empty else flatten(root, prefix=prefix))
    if empty and answered in READ_ROOTS + (EMPTY_RESULT,):
        # What an idle codec says to /Status/Call. Not an error.
        result["note"] = (f"the codec answered with an empty <{answered}>: "
                          f"nothing is there right now (/Status/Call with "
                          f"no call, for example). A location this "
                          f"software does not have can answer the same way")
    elif answered not in READ_ROOTS:
        result["note"] = (f"the codec answered with <{answered}>; the "
                          f"location may not exist on this software")
    if raw:
        result.update(xml=text[:READ_XML_LIMIT],
                      xml_truncated=len(text) > READ_XML_LIMIT)
    return result
