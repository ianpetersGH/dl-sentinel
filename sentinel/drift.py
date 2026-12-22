"""Config drift: a codec's live settings versus its committed snapshot.
Read-only and merge-only (unreachable is unread); git is the baseline."""

import re
from dataclasses import dataclass, field
from datetime import datetime

from .config import FleetPolicyConfig
from .codec_config import (read_settings, settings_from_lines,
                           snapshot_header, snapshot_settings, slug)
from .constants import SEV_WARNING

DRIFT_ALERT_TITLE = "Config drift"

# compare()'s `unread` when the room has no committed snapshot at all.
NO_SNAPSHOT = "no committed snapshot on file"

# Past this many changed settings, point at the snapshot tool's diff.
MAX_ALERT_LINES = 12

# With ListenPort On a codec still looks healthy, but Pexip cannot dial it.
# The note a change to it carries is config.fleet_policy.listenport_warning.
SIP_LISTENPORT_PATH = "SIP ListenPort"
NEUTRAL_POLICY = FleetPolicyConfig()


@dataclass
class RoomDrift:
    """One room's comparison against its committed snapshot. `unread` (no
    snapshot, or no answer) is never drift or a clean result."""
    name: str
    changed: list = field(default_factory=list)   # (path, committed, current)
    added: list = field(default_factory=list)     # (path, current)
    removed: list = field(default_factory=list)   # (path, committed)
    unread: str = None
    firmware_change: str = None
    # Set when the codec is not the one the snapshot came from, e.g.
    # "TC7.3.16.4943927 -> ce9.15.3.22". Replacement, not drift.
    device_change: str = None
    # fleet_policy.listenport_warning, added when SIP ListenPort changed.
    listenport_warning: str = ""

    @property
    def drifted(self):
        """Only a changed value is drift. Added/removed settings are what a
        firmware upgrade does; they are reported but do not alert."""
        return bool(self.changed)

    @property
    def reportable(self):
        """A value was edited, or the device is not the snapshot's."""
        return bool(self.changed) or bool(self.device_change)

    def message(self):
        """The alert body: the changed lines in codec form, plus context."""
        if self.device_change and not self.changed:
            # Replaced, not edited: do not list every differing setting.
            return (f"This is not the codec the snapshot came from: "
                    f"{self.device_change}. "
                    f"{len(self.added)} setting(s) present that the snapshot "
                    f"does not have, {len(self.removed)} missing. "
                    f"Nothing here was edited — re-snapshot and commit once "
                    f"the replacement is configured as the room needs.")
        lines = [f"{path}: {was} -> {now}"
                 for path, was, now in self.changed[:MAX_ALERT_LINES]]
        extra = len(self.changed) - len(lines)
        if extra > 0:
            lines.append(f"…and {extra} more changed setting"
                         f"{'' if extra == 1 else 's'}")
        if self.listenport_warning and any(
                path == SIP_LISTENPORT_PATH for path, _was, _now in self.changed):
            # Not subject to the MAX_ALERT_LINES slice.
            lines.append(self.listenport_warning)
        if self.device_change:
            lines.append(f"(and this is not the codec the snapshot came "
                         f"from: {self.device_change})")
        elif self.firmware_change:
            lines.append(f"(firmware changed since the snapshot: "
                         f"{self.firmware_change})")
        if self.added or self.removed:
            lines.append(f"({len(self.added)} setting(s) added, "
                         f"{len(self.removed)} removed since the snapshot — "
                         f"not counted as drift)")
        # Last and short: the panel shows the message on one line.
        lines.append("To accept: re-snapshot and commit.")
        return "\n".join(lines)


# Settings that move with room activity are config.fleet_policy's
# volatile_settings (#473); ignored by comparison only. This fleet's:
# `Audio Input HDMI 2 Mode` (CE) and `Audio 1 Input 1 HDMI 2 Mode 1` (TC7).


def is_volatile(path, policy=None):
    """True for a setting that moves by itself and must not read as drift."""
    return (policy or NEUTRAL_POLICY).is_volatile(path)


def _firmware_family(version):
    """The alphabetic prefix of a firmware string, case-sensitive: `TC` for
    "TC7.3.16.4943927", `ce` for "ce9.15.3.22.8ebef840687"."""
    match = re.match(r"^([A-Za-z]+)", (version or "").strip())
    return match.group(1) if match else ""


def compare(name, current_lines, committed_text, policy=None):
    """One room's live settings against its committed snapshot text; None
    means no snapshot, which is unread."""
    if committed_text is None:
        return RoomDrift(name=name, unread=NO_SNAPSHOT)

    policy = policy or NEUTRAL_POLICY
    committed = snapshot_settings(committed_text)
    current = settings_from_lines(current_lines)
    result = RoomDrift(name=name, listenport_warning=policy.listenport_warning)
    for path, value in sorted(current.items()):
        if policy.is_volatile(path):
            continue
        if path not in committed:
            result.added.append((path, value))
        elif committed[path] != value:
            result.changed.append((path, committed[path], value))
    for path, value in sorted(committed.items()):
        if policy.is_volatile(path):
            continue
        if path not in current:
            result.removed.append((path, value))

    live_text = "\n".join(current_lines)
    # Prefer serial over firmware family when both sides have one.
    was_serial = snapshot_header(committed_text, "serial")
    now_serial = snapshot_header(live_text, "serial")
    same_box = bool(was_serial and now_serial and was_serial == now_serial)
    if was_serial and now_serial and not same_box:
        result.device_change = f"serial {was_serial} -> {now_serial}"
        return result

    was_version = snapshot_header(committed_text, "version")
    # read_settings carries the live identity in the `# key: value` header.
    now_version = snapshot_header(live_text, "version")
    if was_version and now_version and was_version != now_version:
        if same_box:
            # Same serial: an upgrade, even across families.
            result.firmware_change = f"{was_version} -> {now_version}"
        elif _firmware_family(was_version) != _firmware_family(now_version):
            # A different family means a replaced box.
            result.device_change = f"{was_version} -> {now_version}"
        else:
            result.firmware_change = f"{was_version} -> {now_version}"
    return result


def read_snapshot(configs_dir, name):
    """The committed snapshot text for a room, or None if there is none."""
    path = configs_dir / f"{slug(name)}.txt"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def check_devices(devices, configs_dir, client_factory, read_fn=read_settings,
                  policy=None):
    """Compare each device against its snapshot. Returns [RoomDrift].
    `read_fn` is injectable for tests and callers holding the settings."""
    results = []
    for device in devices:
        lines, error = read_fn(device, client_factory())
        if lines is None:
            results.append(RoomDrift(name=device.name, unread=error))
            continue
        results.append(compare(device.name, lines,
                               read_snapshot(configs_dir, device.name), policy))
    return results


def raise_alerts(results, db, alerter, log_fn=None):
    """Turn comparison results into at most one open alert per room.

    Idempotent; unread rooms are untouched. Alerts are unscoped (no
    `device_name`) so a reboot's recovery cannot auto-resolve them.
    Returns {"raised": n, "unchanged": n, "resolved": n}.
    """
    open_by_room = {}
    for row in db.alerts.active_alerts(limit=1000):
        if row["title"] == DRIFT_ALERT_TITLE:
            open_by_room.setdefault(_room_of(row["message"]), []).append(row)

    counts = {"raised": 0, "unchanged": 0, "resolved": 0}
    for result in results:
        if result.unread:
            continue
        existing = open_by_room.get(result.name, [])
        body = (f"{result.name}:\n{result.message()}"
                if result.reportable else None)

        stale = [row["id"] for row in existing if row["message"] != body]
        if stale:
            counts["resolved"] += db.alerts.resolve_alerts(stale, how="recovered")
        if not result.reportable:
            continue
        if len(stale) < len(existing):
            counts["unchanged"] += 1
            continue

        alerter.notify(DRIFT_ALERT_TITLE, body, severity=SEV_WARNING)
        counts["raised"] += 1
        if log_fn:
            if result.device_change and not result.changed:
                log_fn(f"Config drift: {result.name} is answering from a "
                       f"different codec than its snapshot "
                       f"({result.device_change})")
            else:
                log_fn(f"Config drift: {result.name} has "
                       f"{len(result.changed)} setting(s) that differ from "
                       f"the committed snapshot")
    return counts


def _room_of(message):
    """The room an existing drift alert is about: its message opens with
    "<room>:\\n"."""
    return (message or "").split(":\n", 1)[0]


def summarize(results):
    """One-line-per-outcome summary for a CLI run."""
    drifted = [r for r in results if r.drifted]
    unread = [r for r in results if r.unread]
    swapped = [r for r in results if r.device_change and not r.unread]
    clean = [r for r in results
             if not r.reportable and not r.unread]
    return {
        "at": datetime.now().isoformat(),
        "drifted": [r.name for r in drifted],
        "swapped": [r.name for r in swapped],
        "clean": [r.name for r in clean],
        "unread": {r.name: r.unread for r in unread},
    }
