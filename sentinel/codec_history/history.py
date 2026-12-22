"""Codec config history (#537): what each room's configuration was, when it
was last read, and whether it still matches the committed baseline.

Read-only towards codecs. The baseline is the `codec_configs/` the package
ships (git stays the record of what is approved); this keeps every distinct
config a room has had since, and the dates a pass last backed it up and
last confirmed it unchanged. An unread room keeps its last good version and
is never "unchanged" or "drifted".
"""

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from .. import drift
from ..codec import CodecClient
from ..codec_config import (LINE_PREFIX, MIN_PLAUSIBLE_SETTINGS, VALUE_SEP,
                            _sort_key, read_fleet_settings, render_snapshot,
                            slug)
from ..constants import CODEC_CONFIGS_DIR
from ..timeutil import now_utc
from .store import CodecConfigStore

SOURCE_BASELINE = "baseline"
SOURCE_READ = "read"

STATUS_MATCHES = "matches"
STATUS_DRIFTED = "drifted"
STATUS_DIFFERENT_CODEC = "different_codec"
STATUS_UNREAD = "unread"
STATUS_NEVER_READ = "never_read"
STATUS_NO_BASELINE = "no_baseline"
# A codec whose monitor flag is off: the nightly pass leaves it alone and it
# is not counted as unread or never read.
STATUS_PAUSED = "paused"
STATUSES = (STATUS_MATCHES, STATUS_DRIFTED, STATUS_DIFFERENT_CODEC,
            STATUS_UNREAD, STATUS_NEVER_READ, STATUS_NO_BASELINE,
            STATUS_PAUSED)

IDENTITY_KEYS = ("product", "version", "serial")
MANIFEST_NAME = "_manifest.json"


def stamp(when=None):
    """UTC for current/aware observations; preserve naive legacy wall text."""
    when = when or now_utc()
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc)
    return when.isoformat(timespec="seconds")


def _iso(value):
    """A manifest time cut to the second, or None if it is not one."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp(parsed)


def _compare_times(left, right):
    """Order comparable timestamps; mixed legacy/aware bases are unknown.

    Legacy-to-legacy ordering preserves wall-text chronology, not an exact
    elapsed interval or a claim about the DST fold.
    """
    left, right = _iso(left), _iso(right)
    if not left or not right:
        return None
    a, b = datetime.fromisoformat(left), datetime.fromisoformat(right)
    if (a.tzinfo is None) != (b.tzinfo is None):
        return None
    return (a > b) - (a < b)


def _newer(candidate, previous):
    return bool(candidate) and (not previous or _compare_times(candidate, previous) == 1)


def normalize(lines):
    """(text, identity, settings) for a snapshot file's lines or a live
    read's: the `# product/version/serial` header and the xConfiguration
    lines, nothing else, so a file and a read of the same codec compare
    byte for byte."""
    identity, settings = {}, []
    for line in lines:
        if line.startswith("#"):
            key, sep, value = line.lstrip("#").strip().partition(":")
            key = key.strip().lower()
            if sep and key in IDENTITY_KEYS and value.strip():
                identity[key] = value.strip()
            continue
        if line.startswith(LINE_PREFIX) and VALUE_SEP in line:
            settings.append(line)
    header = [f"# {key}: {identity[key]}" for key in IDENTITY_KEYS
              if key in identity]
    return "\n".join(header + settings) + "\n", identity, settings


def settings_of(text):
    """{path: value} for a stored version's text."""
    out = {}
    for line in text.splitlines():
        if line.startswith(LINE_PREFIX) and VALUE_SEP in line:
            path, value = line[len(LINE_PREFIX):].split(VALUE_SEP, 1)
            out[path] = value
    return out


def content_hash(identity, settings, policy=None):
    """What makes two configs "the same": firmware and every setting that
    does not move by itself. The serial is checked separately, because a
    read that could not get it must not look like a new codec."""
    parts = [f"product={identity.get('product', '')}",
             f"version={identity.get('version', '')}"]
    for line in settings:
        path = line[len(LINE_PREFIX):].split(VALUE_SEP, 1)[0]
        if not drift.is_volatile(path, policy):
            parts.append(line)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _serial_moved(version, identity):
    was, now = version.get("serial"), identity.get("serial")
    return bool(was and now and was != now)


def _line(path, value):
    return f"{LINE_PREFIX}{path}{VALUE_SEP}{value}"


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def compare_settings(a, b, show_all=False, hide_added_removed=False,
                     policy=None):
    """Differences from settings dict `a` to `b`, grouped by top section.

    Returns (sections, counts). Volatile settings are left out unless
    `show_all`; so are added/removed settings when `hide_added_removed`
    (a firmware difference) and not `show_all`. Hidden ones are counted.
    """
    counts = {"changed": 0, "added": 0, "removed": 0,
              "hidden_volatile": 0, "hidden_firmware": 0}
    sections = {}
    for path in sorted(set(a) | set(b), key=lambda p: _sort_key(p.split())):
        was, now = a.get(path), b.get(path)
        if was == now:
            continue
        if drift.is_volatile(path, policy) and not show_all:
            counts["hidden_volatile"] += 1
            continue
        if was is not None and now is not None:
            kind = "changed"
        else:
            kind = "added" if was is None else "removed"
            if hide_added_removed and not show_all:
                counts["hidden_firmware"] += 1
                continue
        counts[kind] += 1
        entry = {"path": path, "a": was, "b": now,
                 "line_a": _line(path, was) if was is not None else None,
                 "line_b": _line(path, now) if now is not None else None}
        section = sections.setdefault(
            path.split(" ", 1)[0],
            {"changed": [], "added": [], "removed": []})
        section[kind].append(entry)
    return ([{"name": name, **body} for name, body in sorted(sections.items())],
            counts)


class CodecHistory:
    """The history over the database, the baseline directory and the fleet.

    `config` is the service's live config (reloads mutate it in place).
    """

    def __init__(self, db, config, log_fn, alerter=None,
                 baseline_dir=CODEC_CONFIGS_DIR, now_fn=now_utc,
                 client_factory=CodecClient):
        self.db = db
        self.store = CodecConfigStore(db)
        self.config = config
        self.log = log_fn
        self.alerter = alerter
        self.baseline_dir = Path(baseline_dir)
        self.now = now_fn
        # Read-only GETs only; tests pass a fake.
        self.client_factory = client_factory
        # A paused room is one the dashboard has stopped monitoring; the
        # sandbox overrides this, as it does client_factory.
        self.is_paused = lambda device: not device.monitor
        self._seed_lock = threading.Lock()
        self._seeded_for = None

    def codec_devices(self):
        return [d for d in self.config.devices if d.type == "codec"]

    def monitored_devices(self):
        """Codec rooms the nightly pass and Check now read: not paused."""
        return [d for d in self.codec_devices() if not self.is_paused(d)]

    def device(self, name):
        return next((d for d in self.codec_devices() if d.name == name), None)

    # -- the baseline -------------------------------------------------

    def ensure_seeded(self):
        """Load the shipped baselines once per fleet (again after a reload
        adds a room, or the baseline directory changes)."""
        key = (frozenset(d.name for d in self.codec_devices()),
               str(self.baseline_dir))
        with self._seed_lock:
            if self._seeded_for == key:
                return
            self.seed_baselines()
            self._seeded_for = key

    def _manifest(self):
        try:
            data = json.loads((self.baseline_dir / MANIFEST_NAME).read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        devices = data.get("devices") if isinstance(data, dict) else None
        return devices if isinstance(devices, dict) else {}

    def seed_baselines(self):
        """Make each room's shipped `codec_configs/<room>.txt` its baseline
        version, and take the snapshot tool's manifest dates where they are
        newer than what the service has. Returns the rooms whose baseline
        was (re)loaded."""
        manifest = self._manifest()
        states = self.store.rooms()
        loaded = []
        for device in self.codec_devices():
            path = self.baseline_dir / f"{slug(device.name)}.txt"
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            normalized, identity, settings = normalize(text.splitlines())
            if not settings:
                continue
            record = manifest.get(device.name)
            record = record if isinstance(record, dict) else {}
            state = states.get(device.name) or {}
            digest = content_hash(identity, settings, self.config.fleet_policy)
            current = (self.store.version(state["baseline_version_id"],
                                          with_text=False)
                       if state.get("baseline_version_id") else None)
            fields = {}
            vid = current["id"] if current else None
            if (current is None or current["content_hash"] != digest
                    or _serial_moved(current, identity)):
                set_at = (_iso(record.get("last_changed"))
                          or stamp(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)))
                vid = self.store.add_version(
                    device.name, SOURCE_BASELINE, set_at, digest,
                    identity.get("product"), identity.get("version"),
                    identity.get("serial"), len(settings), normalized)
                fields.update(baseline_version_id=vid, baseline_set_at=set_at,
                              baseline_source=f"codec_configs/{path.name}",
                              # Confirmed against the old baseline, not this.
                              last_confirmed_unchanged=None)
                loaded.append(device.name)
            fields.update(self._manifest_dates(record, state, vid))
            self.store.update_room(device.name, **fields)
        if loaded:
            self.log(f"Codec configs: loaded the shipped baseline for "
                     f"{_plural(len(loaded), 'room')}")
        return loaded

    @staticmethod
    def _manifest_dates(record, state, baseline_id):
        """The snapshot tool's dates, only where they move the service's
        forward. Its last_verified read found the file's own content, so
        it backed the room up and confirmed it unchanged at once."""
        fields = {}
        verified = _iso(record.get("last_verified"))
        attempted = _iso(record.get("last_attempt"))
        if _newer(verified, state.get("last_read_ok")):
            fields.update(last_read_ok=verified, latest_version_id=baseline_id,
                          last_confirmed_unchanged=verified)
        # An incomparable attempt keeps its stated failure evidence; it
        # cannot displace an existing timestamp on an invented time basis.
        newest = (attempted if attempted and (not verified or
                  _compare_times(attempted, verified) in (0, 1, None)) else verified)
        failed = bool(record.get("last_error")) and attempted == newest
        # Manifest success clears last_error. Explicit failure wins when
        # timestamps tie, including subsecond observations truncated by the
        # historical manifest representation. An equal successful import
        # cannot erase an existing failure without new read evidence.
        tied_failure = failed and _compare_times(newest, state.get("last_attempt")) == 0
        if _newer(newest, state.get("last_attempt")) or tied_failure:
            fields.update(last_attempt=newest,
                          last_error=str(record["last_error"]) if failed
                          else None)
        changed = _iso(record.get("last_changed"))
        if changed and not state.get("last_changed"):
            fields["last_changed"] = changed
        return fields

    # -- recording reads ----------------------------------------------

    def record_reads(self, readings, at=None):
        """Record one pass: {room: (lines, error)}, as read_fleet_settings
        returns. Returns [drift.RoomDrift], one per room, for raise_alerts."""
        self.ensure_seeded()
        at = at or stamp(self.now())
        results = []
        for name, (lines, error) in readings.items():
            state = self.store.room(name) or {}
            if lines is None:
                self.store.update_room(name, last_attempt=at,
                                       last_error=error or "no answer")
                results.append(drift.RoomDrift(name=name,
                                               unread=error or "no answer"))
                continue
            results.append(self._record_one(name, lines, state, at))
        return results

    def _record_one(self, name, lines, state, at):
        normalized, identity, settings = normalize(lines)
        digest = content_hash(identity, settings, self.config.fleet_policy)
        baseline = (self.store.version(state["baseline_version_id"])
                    if state.get("baseline_version_id") else None)
        prior_id = state.get("latest_version_id") or (
            baseline["id"] if baseline else None)
        prior = (self.store.version(prior_id, with_text=False)
                 if prior_id else None)
        fields = {"last_attempt": at, "last_read_ok": at, "last_error": None}
        if (prior is not None and prior["content_hash"] == digest
                and not _serial_moved(prior, identity)):
            self.store.touch_version(prior["id"], at)
            fields["latest_version_id"] = prior["id"]
        else:
            fields["latest_version_id"] = self.store.add_version(
                name, SOURCE_READ, at, digest, identity.get("product"),
                identity.get("version"), identity.get("serial"),
                len(settings), normalized)
            if prior is not None:
                fields["last_changed"] = at
        result = drift.compare(name, normalized.splitlines(),
                               baseline["text"] if baseline else None,
                               self.config.fleet_policy)
        if baseline is not None and not result.reportable:
            fields["last_confirmed_unchanged"] = at
        self.store.update_room(name, **fields)
        return result

    def record_capture_rows(self, rows, at=None):
        """Record the agent snapshot job's rows (capture_configurations)."""
        readings = {}
        for row in rows:
            settings = row.get("settings") or []
            if row.get("ok") and len(settings) >= MIN_PLAUSIBLE_SETTINGS:
                header = [f"# product: {row.get('product') or 'unknown'}",
                          f"# version: {row.get('version') or 'unknown'}"]
                if row.get("serial"):
                    header.append(f"# serial: {row['serial']}")
                readings[row["name"]] = (header + list(settings), None)
            elif row.get("ok"):
                readings[row["name"]] = (
                    None, f"implausibly short Configuration document "
                          f"({len(settings)} settings)")
            else:
                readings[row["name"]] = (None, row.get("error") or "no answer")
        return self.record_reads(readings, at=at)

    def finish_pass(self, results, how):
        """Raise or resolve drift alerts for a recorded pass and log one
        line. Returns the pass summary a job reports."""
        alerts = None
        if self.alerter is not None:
            alerts = drift.raise_alerts(results, self.db, self.alerter,
                                        log_fn=self.log)
        summary = summarize(results)
        self.log(f"Codec configs ({how}): {summary['read']} read, "
                 f"{len(summary['drifted'])} drifted, "
                 f"{len(summary['different_codec'])} on a different codec, "
                 f"{len(summary['unread'])} unread")
        summary["alerts"] = alerts
        return summary

    def check(self, devices, how="check now", workers=8):
        """Read `devices`, record what came back, and raise drift alerts.
        The job function behind Check now and the nightly pass."""
        readings = read_fleet_settings(devices, self.client_factory, workers)
        return self.finish_pass(self.record_reads(readings), how)

    def unread_rooms(self):
        """Monitored codec rooms whose latest attempt did not read them."""
        states = self.store.rooms()
        return [d for d in self.monitored_devices()
                if _attempt_failed(states.get(d.name) or {})]

    # -- what the page shows ------------------------------------------

    def rows(self):
        """One status row per codec room, for the Configs table."""
        self.ensure_seeded()
        states, cache = self.store.rooms(), {}
        return [self._row(device, states.get(device.name) or {}, cache)
                for device in self.codec_devices()]

    def room_row(self, name):
        device = self.device(name)
        if device is None:
            return None
        self.ensure_seeded()
        return self._row(device, self.store.room(name) or {}, {})

    def _text(self, version_id, cache):
        if version_id not in cache:
            version = self.store.version(version_id)
            cache[version_id] = version["text"] if version else None
        return cache[version_id]

    def _row(self, device, state, cache):
        baseline_id = state.get("baseline_version_id")
        latest_id = state.get("latest_version_id")
        latest = (self.store.version(latest_id, with_text=False)
                  if latest_id else None)
        row = {"room": device.name, "school": device.school, "ip": device.ip,
               "baseline_version_id": baseline_id,
               "latest_version_id": latest_id,
               "product": latest and latest["product"],
               "version": latest and latest["version"],
               "serial": latest and latest["serial"],
               "drift_count": 0, "added": 0, "removed": 0,
               "device_change": None, "firmware_change": None,
               "last_good_status": None}
        for key in ("baseline_set_at", "baseline_source", "last_attempt",
                    "last_read_ok", "last_confirmed_unchanged", "last_changed",
                    "last_error"):
            row[key] = state.get(key)

        if latest_id and baseline_id:
            result = drift.compare(device.name,
                                   self._text(latest_id, cache).splitlines(),
                                   self._text(baseline_id, cache),
                                   self.config.fleet_policy)
            row.update(drift_count=len(result.changed),
                       added=len(result.added), removed=len(result.removed),
                       device_change=result.device_change,
                       firmware_change=result.firmware_change)
            row["last_good_status"] = (
                STATUS_DIFFERENT_CODEC if result.device_change
                else STATUS_DRIFTED if result.changed else STATUS_MATCHES)

        if _attempt_failed(state):
            status = STATUS_UNREAD if state.get("last_read_ok") \
                else STATUS_NEVER_READ
        elif not state.get("last_read_ok"):
            status = STATUS_NEVER_READ
        elif not baseline_id:
            status = STATUS_NO_BASELINE
        else:
            status = row["last_good_status"]
        if self.is_paused(device):
            status = STATUS_PAUSED
        row["status"] = status
        row["status_text"] = status_text(row)
        return row

    def history(self, name):
        """The room's row and its versions, newest first, each with how
        many settings moved from the one before it."""
        row = self.room_row(name)
        if row is None:
            return None
        versions = self.store.versions(name, with_text=True)
        out, previous = [], None
        for version in versions:
            current = settings_of(version["text"])
            if previous is None:
                version["changes"] = None
            else:
                _, counts = compare_settings(previous, current,
                                             policy=self.config.fleet_policy)
                version["changes"] = {k: counts[k] for k in
                                      ("changed", "added", "removed")}
            previous = current
            del version["text"]
            version["is_baseline"] = version["id"] == row["baseline_version_id"]
            version["is_latest"] = version["id"] == row["latest_version_id"]
            out.append(version)
        return {"room": row, "versions": out[::-1]}

    # -- diffs and downloads ------------------------------------------

    def resolve(self, ref):
        """A version, with its text, from a reference: a version id, or
        `baseline:<room>` / `latest:<room>`. Raises LookupError."""
        ref = str(ref or "").strip()
        which, sep, name = ref.partition(":")
        if sep and which in ("baseline", "latest"):
            if self.device(name) is None:
                raise LookupError(f"Unknown codec room: {name}")
            self.ensure_seeded()
            state = self.store.room(name) or {}
            version_id = state.get(f"{which}_version_id")
            if not version_id:
                raise LookupError(f"{name} has no {which} config on file")
        elif ref.isdigit():
            version_id = int(ref)
        else:
            raise LookupError(f"Not a config reference: {ref!r} (use a version "
                              "id, baseline:<room> or latest:<room>)")
        version = self.store.version(version_id)
        if version is None:
            raise LookupError(f"No config version {version_id}")
        return version

    def diff(self, a_ref, b_ref, show_all=False):
        """Side-by-side differences from config `a` to config `b`."""
        a, b = self.resolve(a_ref), self.resolve(b_ref)
        firmware_differs = (a["version"] or "") != (b["version"] or "")
        sections, counts = compare_settings(
            settings_of(a["text"]), settings_of(b["text"]),
            show_all=show_all, hide_added_removed=firmware_differs,
            policy=self.config.fleet_policy)
        notes = []
        warning = self.config.fleet_policy.listenport_warning
        if warning and any(entry["path"] == drift.SIP_LISTENPORT_PATH
                           for section in sections for entry in section["changed"]):
            notes.append(warning)
        if a["serial"] and b["serial"] and a["serial"] != b["serial"]:
            notes.append(f"Different codecs: serial {a['serial']} and "
                         f"{b['serial']}.")
        if firmware_differs:
            notes.append(f"Different firmware: {a['version']} and "
                         f"{b['version']}.")
        if counts["hidden_firmware"]:
            notes.append(f"{_plural(counts['hidden_firmware'], 'setting')} "
                         f"only one firmware has are hidden; show all to "
                         f"list them.")
        if counts["hidden_volatile"]:
            notes.append(f"{_plural(counts['hidden_volatile'], 'setting')} "
                         f"that move by themselves are hidden.")
        return {"a": _describe(a), "b": _describe(b), "show_all": show_all,
                "firmware_differs": firmware_differs, "counts": counts,
                "sections": sections, "notes": notes}

    def download(self, version_id):
        """(filename, text) for one version in the committed file's form."""
        version = self.store.version(version_id)
        if version is None:
            return None
        device = self.device(version["room"])
        _, _, settings = normalize(version["text"].splitlines())
        text = render_snapshot(
            version["room"], device.ip if device else "unknown",
            version["product"] or "unknown", version["version"] or "unknown",
            version["serial"], settings)
        day = version["captured_at"][:10]
        return f"{slug(version['room'])}_{day}_v{version['id']}.txt", text


def _attempt_failed(state):
    attempt = state.get("last_attempt")
    return bool(state.get("last_error")) or _newer(attempt, state.get("last_read_ok"))


def _describe(version):
    out = {key: version[key] for key in (
        "id", "room", "source", "captured_at", "last_seen_at", "product",
        "version", "serial", "setting_count")}
    out["label"] = (f"{version['room']}, "
                    f"{'baseline' if version['source'] == SOURCE_BASELINE else 'read'} "
                    f"{version['captured_at'][:10]}")
    return out


def status_text(row):
    status = row["status"]
    if status == STATUS_MATCHES:
        return "Matches baseline"
    if status == STATUS_DRIFTED:
        return f"Drifted ({_plural(row['drift_count'], 'setting')})"
    if status == STATUS_DIFFERENT_CODEC:
        return "Different codec"
    if status == STATUS_UNREAD:
        return f"Unread since {row['last_read_ok'][:16].replace('T', ' ')}"
    if status == STATUS_NO_BASELINE:
        return "No baseline"
    if status == STATUS_PAUSED:
        return "Paused (not monitored)"
    return "Never read"


def summarize(results):
    """A pass in counts and names, from record_reads' results."""
    summary = {"read": 0, "matches": [], "drifted": [], "different_codec": [],
               "no_baseline": [], "unread": {}}
    for result in results:
        if result.unread and result.unread != drift.NO_SNAPSHOT:
            summary["unread"][result.name] = result.unread
            continue
        summary["read"] += 1
        if result.unread:
            summary["no_baseline"].append(result.name)
        elif result.device_change:
            summary["different_codec"].append(result.name)
        elif result.changed:
            summary["drifted"].append(result.name)
        else:
            summary["matches"].append(result.name)
    return summary
