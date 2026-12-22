"""Export the schedule from a `DB` as the `schedule_files` format.

Output is byte-identical for one database: every list is sorted by a total
order and no timestamp appears in a CSV. Only intent is exported, never
provisioning or occurrence state. The one write is backfilling
`series.source_key`, skipped when `persist_keys=False`.
"""

import io
import json
import os
import zipfile
from datetime import datetime

from . import schedule_files
from .destinations import KIND_EXTERNAL, MODE_BRIDGED, MODE_DIRECT, registry_row, expects_outside_participant

# Fixed zip entry time (the earliest a zip can express) for byte-stable output.
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


class ExportError(Exception):
    """The database holds something the file format cannot describe."""


def _yes_no(value):
    return "yes" if value else "no"


def _class_row(series, destinations):
    """One `classes.csv` row for one active series.

    VMR class: vmr_alias only. Direct external: destination only. Bridged
    external: both, since the rooms dial our alias and Pexip dials out.
    """
    kind = series.get("destination_kind") or ""
    alias = series.get("vmr_alias") or ""
    destination = ""
    mode = ""

    if kind == KIND_EXTERNAL:
        row = registry_row(destinations, series.get("external_destination_id"))
        if row is None:
            # A blank would turn the class into a VMR class on apply.
            raise ExportError(
                f"class {series.get('name')!r} is held on external "
                f"destination {series.get('external_destination_id')!r}, "
                f"which is no longer registered; re-point or retire the "
                f"class before exporting.")
        destination = row.get("name") or ""
        mode = (series.get("external_mode") or MODE_DIRECT)
        if mode != MODE_BRIDGED:
            mode = MODE_DIRECT
            alias = ""

    # Normalised so '4,0' and '0,4' export the same bytes.
    days = ",".join(
        str(d) for d in sorted(
            int(part) for part in
            (series.get("days_of_week") or "").split(",") if part.strip()))

    participants = json.loads(series.get("participants") or "[]")

    return {
        "key": series.get("source_key") or "",
        "name": series.get("name") or "",
        "vmr_alias": alias,
        "destination": destination,
        "external_mode": mode,
        "start_time": series.get("start_time") or "",
        "end_time": series.get("end_time") or "",
        "days_of_week": days,
        "start_date": series.get("start_date") or "",
        "end_date": series.get("end_date") or "",
        # Stored order: the UI shows the first name first.
        "participants": ";".join(participants),
        "auto_reconnect": _yes_no(series.get("auto_reconnect")),
        "paused": _yes_no(series.get("paused")),
        "host_view": series.get("host_view") or "",
        "outside_participant_expected": _yes_no(expects_outside_participant(series)),
    }


def _backfilled_series(db, persist_keys):
    """Active series, each with a `source_key`, minting missing keys.

    Keys are minted in `(start_time, name, id)` order so duplicate names get
    stable suffixes; retired series' keys stay taken (UNIQUE index).
    """
    everything = db.schedule.list_series(include_inactive=True)
    taken = {s["source_key"] for s in everything if s.get("source_key")}

    active = [s for s in everything if s.get("active")]
    for series in sorted(active,
                         key=lambda s: (s["start_time"], s["name"], s["id"])):
        if series.get("source_key"):
            continue
        key = schedule_files.class_key(series["name"], taken)
        taken.add(key)
        series["source_key"] = key
        if persist_keys:
            db.schedule.set_series_source_key(series["id"], key)
    return active


def export_files(db, persist_keys=True):
    """`{filename: csv text}` for the five schedule CSVs.

    `persist_keys=False` keeps newly minted keys in memory, so a fingerprint
    never writes. Raises `ExportError` for a class on a deleted destination.
    """
    destinations = db.schedule.list_external_destinations()
    series_rows = _backfilled_series(db, persist_keys)

    classes = sorted(
        (_class_row(s, destinations) for s in series_rows),
        key=lambda r: r["key"])

    # Cancellations of retired series are dropped.
    keys_by_series = {s["id"]: s["source_key"] for s in series_rows}
    cancellations = sorted(
        ({"class_key": keys_by_series[c["series_id"]],
          "date": c["date"],
          "reason": c["reason"] or ""}
         for c in db.schedule.get_cancellations()
         if c["series_id"] in keys_by_series),
        key=lambda r: (r["class_key"], r["date"]))

    # Past dates included. A blank district is every district.
    no_school = sorted(
        [{"date": date, "reason": reason or "", "district": "", "until": ""}
         for date, reason in db.schedule.get_exception_days().items()]
        + [{"date": c["date"], "reason": c["reason"] or "",
            "district": c["district"], "until": c["until"] or ""}
           for c in db.schedule.get_district_closures()],
        key=lambda r: (r["date"], r["district"]))

    rooms = sorted(
        ({"name": v["name"] or "",
          "alias": v["alias"] or "",
          "pin": v["pin"] or "",
          "host_view": v["host_view"] or "",
          "guest_view": v["guest_view"] or "",
          "managed_by_sentinel": _yes_no(v["managed_by_sentinel"])}
         for v in db.schedule.list_vmrs()),
        key=lambda r: r["alias"])

    # Case-sensitive sort (not the display NOCASE order) for a total order.
    outside = sorted(
        ({"name": d["name"] or "", "destination": d["destination"] or ""}
         for d in destinations.values()),
        key=lambda r: r["name"])

    rows = {
        schedule_files.CLASSES_FILE: classes,
        schedule_files.CANCELLATIONS_FILE: cancellations,
        schedule_files.NO_SCHOOL_FILE: no_school,
        schedule_files.ROOMS_FILE: rooms,
        schedule_files.OUTSIDE_FILE: outside,
    }
    return {
        filename: schedule_files.write_csv(
            schedule_files.COLUMNS[filename], rows[filename])
        for filename in schedule_files.CSV_FILES
    }


def fingerprint(db):
    """The SHA-256 the drift check compares. Never writes."""
    return schedule_files.schedule_fingerprint(
        export_files(db, persist_keys=False))


def export_metadata(fingerprint_hex, source_host, sentinel_version,
                    exported_at=None):
    """The `EXPORTED_FROM.json` payload; `exported_at` is host-local, naive."""
    return {
        "exported_at": exported_at or datetime.now().isoformat(
            timespec="seconds"),
        "fingerprint": fingerprint_hex,
        "sentinel_version": sentinel_version,
        "source_host": source_host,
    }


def metadata_text(metadata):
    """`EXPORTED_FROM.json`'s body: sorted keys, indented, trailing newline."""
    return json.dumps(metadata, indent=2, sort_keys=True) + "\n"


def write_export(directory, files, metadata):
    """Write the six files into `directory`, overwriting only those six."""
    os.makedirs(directory, exist_ok=True)
    written = []
    for filename in schedule_files.CSV_FILES:
        path = os.path.join(directory, filename)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(files[filename])
        written.append(path)
    path = os.path.join(directory, schedule_files.METADATA_FILE)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(metadata_text(metadata))
    written.append(path)
    return written


def zip_export(files, metadata):
    """The six files as zip bytes, in a fixed order with a fixed timestamp."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for filename in schedule_files.CSV_FILES:
            info = zipfile.ZipInfo(filename, date_time=_ZIP_EPOCH)
            archive.writestr(info, files[filename].encode("utf-8"))
        info = zipfile.ZipInfo(schedule_files.METADATA_FILE,
                               date_time=_ZIP_EPOCH)
        archive.writestr(info, metadata_text(metadata).encode("utf-8"))
    return buf.getvalue()
