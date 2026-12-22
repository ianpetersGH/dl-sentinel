"""Reading and flattening a codec's xConfiguration document.

The snapshot writer and the drift check share this one flattening, so a
drift is a real change and never a formatting difference. Read-only towards
codecs: it may write local snapshot files, never a codec.
"""

import concurrent.futures
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

AUTO_ANSWER_PATH = "/getxml?location=/Configuration/Conference/AutoAnswer"

CODEC_CONFIG_PATH = "/getxml?location=/Configuration"

# A real Configuration is 600+ settings; a much shorter document is a
# truncated read or an error page, and counts as a failed read.
MIN_PLAUSIBLE_SETTINGS = 200

LINE_PREFIX = "xConfiguration "
VALUE_SEP = ": "


@dataclass
class SnapshotResult:
    """Structured outcome of one merge-only fleet snapshot pass."""

    changed: list
    unchanged: list
    kept: list
    unparseable: list
    elapsed: float
    manifest_path: Path


def localname(tag):
    return tag.split("}")[-1]


def slug(name):
    """Room name -> stable filename stem."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower()
    return s or "unnamed"


def _sort_key(segments):
    """Sort numerically where a path segment is an item index, so
    ARC 10 follows ARC 9 instead of ARC 1."""
    return [(1, int(s), "") if s.isdigit() else (0, 0, s.lower()) for s in segments]


def flatten(root, prefix=LINE_PREFIX):
    """Configuration XML -> sorted list of xConfiguration lines (`prefix`
    names another document's lines, e.g. "xStatus ")."""
    lines = []

    def walk(elem, segments):
        children = list(elem)
        if not children:
            value = (elem.text or "").strip()
            lines.append((segments, value))
            return
        for child in children:
            seg = [localname(child.tag)]
            item = child.get("item")
            if item is not None:
                seg.append(item)
            walk(child, segments + seg)

    walk(root, [])
    lines.sort(key=lambda pair: _sort_key(pair[0]))
    return [f"{prefix}{' '.join(segs)}{VALUE_SEP}{value}"
            for segs, value in lines]


def settings_from_lines(lines):
    """{setting path: value} for flattened lines, so a changed value reads
    as one changed setting rather than a removal plus an addition."""
    settings = {}
    for line in lines:
        if not line.startswith(LINE_PREFIX) or VALUE_SEP not in line:
            continue
        path, value = line[len(LINE_PREFIX):].split(VALUE_SEP, 1)
        settings[path] = value
    return settings


def snapshot_settings(text):
    """{setting path: value} for a snapshot file's text, skipping the `#`
    header."""
    return settings_from_lines(
        line for line in text.splitlines() if not line.startswith("#"))


def snapshot_header(text, key):
    """A value from the snapshot's `# key: value` header, or None."""
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        body = line.lstrip("#").strip()
        if body.lower().startswith(f"{key.lower()}:"):
            return body.split(":", 1)[1].strip()
    return None


def read_snapshot_sip(name, configs_dir="codec_configs"):
    """Read the SIP URI from a device's snapshot file, or None."""
    path = Path(configs_dir) / f"{slug(name)}.txt"
    try:
        text = path.read_text(encoding="utf-8")
        settings = snapshot_settings(text)
        return settings.get("SIP URI")
    except OSError:
        return None


CODEC_SERIAL_PATH = "/getxml?location=/Status/SystemUnit/Hardware/Module"


def read_serial(device, client):
    """The codec's hardware serial number, or None.

    A separate, best-effort request (/Configuration carries no serial); a
    failure here never makes a readable configuration unread.
    """
    try:
        body, _proto, _ms = client.get(device, CODEC_SERIAL_PATH)
    except Exception:
        return None
    match = re.search(rb"<SerialNumber[^>]*>([^<]+)<", body)
    return match.group(1).decode("ascii", "replace").strip() if match else None


def _find_text(element, names):
    for node in element.iter():
        if (localname(node.tag) in names and node.text
                and node.text.strip()):
            return node.text.strip()
    return None


def survey_auto_answer(config, client, progress_fn=None):
    """Read every codec's live AutoAnswer settings without writing."""
    devices = [d for d in config.devices if d.type == "codec"]
    rows = []
    for index, device in enumerate(devices, start=1):
        row = {"name": device.name, "school": device.school,
               "ip": device.ip,
               "configured_auto_answer": device.auto_answer}
        try:
            body, protocol, latency_ms = client.get(device, AUTO_ANSWER_PATH)
            root = ET.fromstring(body)
            mode = _find_text(root, {"Mode"})
            row.update(
                status=("confirmed" if mode is not None
                        else "reachable_no_autoanswer_field"),
                actual_auto_answer=(mode.strip().lower() == "on"
                                    if mode is not None else None),
                protocol=protocol, latency_ms=latency_ms,
                delay=_find_text(root, {"Delay"}),
                mute=_find_text(root, {"Mute"}))
        except ET.ParseError:
            row.update(status="reachable_unparseable",
                       actual_auto_answer=None)
        except Exception as exc:
            row.update(status="unreachable", actual_auto_answer=None,
                       error=f"{type(exc).__name__}: {exc}")
        rows.append(row)
        if progress_fn:
            progress_fn(index, len(devices), row)
    return rows


NO_IP = "no ip in sentinel_config.json"


def _read(device, client, path):
    """GET one path as (body, error); exactly one is None."""
    try:
        body, _proto, _ms = client.get(device, path)
    except Exception as e:
        code = getattr(e, "code", None)
        detail = f" (HTTP {code})" if code else ""
        return None, f"{type(e).__name__}{detail}: {str(e)[:150]}"
    return body, None


def read_settings(device, client):
    """Read one codec's live configuration as (lines, error); exactly one
    is None. An error means "unread", never "everything changed"."""
    if not (device.ip or "").strip():
        return None, NO_IP
    body, error = _read(device, client, CODEC_CONFIG_PATH)
    if error is not None:
        return None, error
    return _settings(body, read_serial(device, client))


def _settings(body, serial):
    """A Configuration document (and the codec's serial) as (lines, error)."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        return None, f"unparseable Configuration XML: {e}"
    lines = flatten(root)
    if len(lines) < MIN_PLAUSIBLE_SETTINGS:
        return None, (f"implausibly short Configuration document "
                      f"({len(lines)} settings)")
    # Identity goes in the snapshots' `# key: value` header form; product and
    # version are root attributes, not settings, so the comparison skips them.
    header = [f"# product: {root.get('product', 'unknown')}",
              f"# version: {root.get('version', 'unknown')}"]
    if serial:
        header.append(f"# serial: {serial}")
    return header + lines, None


def _now():
    return datetime.now().isoformat()


def render(device, root, lines, serial=None):
    """Render one per-room snapshot. The header holds only facts that change
    when something real does, so a routine re-read is byte-stable."""
    return render_snapshot(device.name, device.ip, root.get("product", "unknown"),
                           root.get("version", "unknown"), serial, lines)


def render_snapshot(name, ip, product, version, serial, lines):
    """The snapshot file text for one room's settings lines, in the form
    tools/snapshot_codec_configs.py commits."""
    head = [
        f"# {name}",
        f"# ip: {ip}",
        f"# product: {product}",
        f"# version: {version}",
    ]
    if serial:
        head.append(f"# serial: {serial}")
    head += [
        "#",
        "# Captured read-only from /getxml?location=/Configuration by",
        "# tools/snapshot_codec_configs.py. Passwords are returned masked",
        "# (***) by the codec itself. Do not hand-edit: this file is",
        "# regenerated, and edits here never reach a codec.",
        "",
    ]
    return "\n".join(head + list(lines)) + "\n"


def fetch_one(device, client_factory, path=CODEC_CONFIG_PATH):
    """Return ``(device, body|None, error|None, serial|None)`` for one codec,
    using its own client. The serial is read only when the body was."""
    if not (device.ip or "").strip():
        return device, None, NO_IP, None
    client = client_factory()
    body, error = _read(device, client, path)
    if error is not None:
        return device, None, error, None
    return device, body, None, read_serial(device, client)


def _parallel(devices, fn, workers):
    """fn(device) for every device on `workers` threads, in device order."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, devices))


def fetch_all(devices, path, client_factory, workers=8):
    """fetch_one for every device in parallel, each on its own client."""
    return _parallel(devices,
                     lambda device: fetch_one(device, client_factory, path),
                     workers)


def capture_configurations(devices, client_factory, workers=8):
    """Return full live configuration detail without writing snapshot files."""
    rows = []
    for device, body, error, serial in fetch_all(
            devices, CODEC_CONFIG_PATH, client_factory, workers):
        row = {"name": device.name, "school": device.school, "ip": device.ip,
               "ok": body is not None, "error": error, "serial": serial}
        if body is not None:
            try:
                root = ET.fromstring(body)
                lines = flatten(root)
                row.update(product=root.get("product"),
                           version=root.get("version"),
                           setting_count=len(lines), settings=lines,
                           raw_xml=body.decode("utf-8", "replace"))
                # The committed baseline file for this read, byte for byte
                # what tools/snapshot_codec_configs.py writes: how a room
                # the laptop cannot reach gets a new baseline. Only a
                # plausible read may become one.
                if len(lines) >= MIN_PLAUSIBLE_SETTINGS:
                    row["snapshot_file"] = {
                        "path": f"codec_configs/{slug(device.name)}.txt",
                        "text": render(device, root, lines, serial=serial)}
            except ET.ParseError as exc:
                row.update(ok=False, error=f"unparseable Configuration XML: {exc}")
        rows.append(row)
    return rows


def probe_one(device, client_factory):
    """Compare one codec's Configuration and Status readability."""
    client = client_factory()
    outcome = {"name": device.name, "ip": device.ip}
    paths = (("config", CODEC_CONFIG_PATH),
             ("status", "/getxml?location=/Status"))
    for label, path in paths:
        try:
            body, protocol, latency_ms = client.get(device, path)
            outcome[label] = {
                "ok": True,
                "bytes": len(body),
                "protocol": protocol,
                "ms": latency_ms,
            }
        except Exception as exc:
            outcome[label] = {
                "ok": False,
                "error": type(exc).__name__,
                "code": getattr(exc, "code", None),
                "message": str(exc)[:150],
            }
    return outcome


def probe_devices(devices, client_factory, workers=8):
    """Run the read-only Configuration-vs-Status diagnostic in parallel."""
    return _parallel(devices, lambda device: probe_one(device, client_factory),
                     workers)


def load_manifest(path):
    if path.exists():
        return json.loads(path.read_text())
    return {"devices": {}, "meta": {"created": _now(), "runs": []}}


def save_manifest(path, manifest, run_note):
    runs = manifest.setdefault("meta", {}).setdefault("runs", [])
    runs.append(run_note)
    del runs[:-20]
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def snapshot_devices(devices, out_dir, client_factory, workers=8,
                     keep_xml=False, dry_run=False):
    """Read and merge a fleet configuration snapshot into `out_dir`.

    Unreadable, unparseable or implausibly short responses never replace a
    prior good snapshot.
    """
    started = time.monotonic()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "_manifest.json"
    manifest = load_manifest(manifest_path)

    fetched = fetch_all(devices, CODEC_CONFIG_PATH, client_factory, workers)

    changed, unchanged, kept, unparseable = [], [], [], []
    for device, body, error, serial in sorted(
            fetched, key=lambda result: result[0].name):
        record = manifest["devices"].get(device.name, {})
        record["ip"] = device.ip
        record["school"] = device.school
        record["file"] = f"{slug(device.name)}.txt"

        if body is None:
            record["reachable"] = False
            record["last_error"] = error
            record["last_attempt"] = _now()
            manifest["devices"][device.name] = record
            kept.append((device.name, error))
            continue

        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            record["reachable"] = True
            record["last_error"] = f"unparseable Configuration XML: {exc}"
            record["last_attempt"] = _now()
            manifest["devices"][device.name] = record
            unparseable.append((device.name, str(exc)))
            continue

        lines = flatten(root)
        if len(lines) < MIN_PLAUSIBLE_SETTINGS:
            record["reachable"] = True
            record["last_error"] = (
                f"implausibly short Configuration document ({len(lines)} settings); "
                "prior snapshot kept")
            record["last_attempt"] = _now()
            manifest["devices"][device.name] = record
            kept.append((device.name, record["last_error"]))
            continue

        text = render(device, root, lines, serial=serial)
        target = out_dir / record["file"]
        prior = target.read_text(encoding="utf-8") if target.exists() else None

        record["reachable"] = True
        record["last_error"] = None
        record["last_verified"] = _now()
        record["product"] = root.get("product")
        record["version"] = root.get("version")

        if prior == text:
            unchanged.append(device.name)
        else:
            changed.append(device.name)
            record["last_changed"] = _now()
            if not dry_run:
                temporary = target.with_suffix(target.suffix + ".tmp")
                temporary.write_text(text, encoding="utf-8")
                temporary.replace(target)

        if keep_xml and not dry_run:
            (out_dir / f"{slug(device.name)}.xml").write_bytes(body)
        manifest["devices"][device.name] = record

    elapsed = time.monotonic() - started
    if not dry_run:
        save_manifest(manifest_path, manifest, {
            "at": _now(),
            "changed": len(changed),
            "unchanged": len(unchanged),
            "kept": len(kept),
            "unparseable": len(unparseable),
            "seconds": round(elapsed, 1),
        })

    return SnapshotResult(
        changed=changed,
        unchanged=unchanged,
        kept=kept,
        unparseable=unparseable,
        elapsed=elapsed,
        manifest_path=manifest_path,
    )


def read_fleet_settings(devices, client_factory, workers=8):
    """{device name: (lines, error)} for every device, read in parallel.
    Exactly one of each pair is None; `lines` carries the `# product`,
    `# version` (and `# serial`) header, as read_settings returns."""
    readings = {}
    for device, body, error, serial in fetch_all(
            devices, CODEC_CONFIG_PATH, client_factory, workers):
        readings[device.name] = ((None, error) if error is not None
                                 else _settings(body, serial))
    return readings


def check_drift_devices(devices, snapshot_dir, client_factory, workers=8,
                        policy=None):
    """Read live settings in parallel and compare them with committed files."""
    from . import drift as drift_lib

    readings = read_fleet_settings(devices, client_factory, workers)
    return drift_lib.check_devices(
        devices, snapshot_dir, lambda: None,
        read_fn=lambda device, _client: readings[device.name], policy=policy)
