"""CSV import of bookings: a hand-filled template, validated in one pass.

`dry_run()` validates every row, including conflicts with earlier rows in the
same file, and writes nothing. `commit_import()` re-validates from scratch and
writes only if every row is clean: all-or-nothing per file.
"""

import csv
import io
import json
from difflib import get_close_matches

from . import validate
from .conflicts import find_conflict
from .constants import IMPORT_VMR_ALIAS_BASE, MAX_FIELD_LEN
from .destinations import next_free_alias
from .destinations import (KIND_EXTERNAL, KIND_VMR, MODE_BRIDGED, MODE_DIRECT,
                           DestinationError, destination_keys)
from .materialize import Materializer

# `destination` sits beside `vmr_alias` because it is the alternative to it.
TEMPLATE_COLUMNS = ["name", "vmr_alias", "destination", "external_mode",
                   "start_time", "end_time",
                   "days_of_week", "date", "start_date", "end_date",
                   "participants", "auto_reconnect", "outside_participant_expected"]

_EXAMPLE_ROW = {
    "name": "Spanish II", "vmr_alias": "12345", "destination": "",
    "external_mode": "", "start_time": "09:00",
    "end_time": "09:45", "days_of_week": "0,1,2,3,4", "date": "",
    "start_date": "2026-09-01", "end_date": "2027-06-01",
    "participants": "Room A;Room B", "auto_reconnect": "yes",
    "outside_participant_expected": "no",
}

def build_template(config):
    """Header, one example VMR-class row, then the exact codec room names
    for `participants`. External room names are not listed (config only)."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=TEMPLATE_COLUMNS)
    writer.writeheader()
    writer.writerow(_EXAMPLE_ROW)
    buf.write("\n")
    buf.write("Available rooms (use these exact names in participants; "
             "semicolon-separate more than one)\n")
    for dev in config.devices:
        if dev.type == "codec":
            buf.write(f"{dev.name}\n")
    return buf.getvalue()


def _read_data_rows(csv_text):
    """The header and data rows, stopping at the first blank line (the
    template's reference section follows it)."""
    reader = csv.reader(io.StringIO(csv_text))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        return [], []
    rows = []
    for raw in reader:
        if not raw or not any((cell or "").strip() for cell in raw):
            break
        rows.append(dict(zip(header, raw, strict=False)))
    return header, rows


def _external_room(row_num, dest_name, alias_cell, external_rooms, errors):
    """The registry row `destination` names (case-insensitively), or None.

    None with no new error means a VMR row; with an error, both columns were
    filled or the name is unknown (reported with its nearest match).
    """
    if not dest_name:
        return None
    if alias_cell:
        errors.append(f"row {row_num}: pass either vmr_alias, for a class on "
                      f"one of our own VMRs, or destination, naming a "
                      f"registered external room, not both.")
        return None
    room = external_rooms.get(dest_name.lower())
    if room is None:
        hint = get_close_matches(dest_name, [r["name"] for r in
                                             external_rooms.values()], n=1)
        suggestion = f" Did you mean {hint[0]!r}?" if hint else ""
        errors.append(f"row {row_num}: unknown external room: "
                      f"{dest_name!r}.{suggestion}")
    return room


def external_mode_cell(row_num, row, has_destination, errors):
    """`direct` / `bridged` for an external row (blank is direct), None for VMR."""
    mode = (row.get("external_mode") or "").strip().lower()
    if mode and mode not in (MODE_DIRECT, MODE_BRIDGED):
        errors.append(f"row {row_num}: external_mode must be {MODE_DIRECT} "
                      f"or {MODE_BRIDGED} (blank means {MODE_DIRECT}).")
    elif mode and not has_destination:
        errors.append(f"row {row_num}: external_mode only applies to a row "
                      f"with a destination.")
    if not has_destination:
        return None
    return mode or MODE_DIRECT


def _validate_row(row_num, row, known_rooms, external_rooms):
    """([error strings], parsed fields or None), errors prefixed by row number."""
    errors = []

    def required_str(key):
        return validate.cell(row, key, row_num, errors, max_len=MAX_FIELD_LEN)

    name = required_str("name")
    dest_cell = (row.get("destination") or "").strip()
    external = _external_room(row_num, dest_cell,
                              (row.get("vmr_alias") or "").strip(),
                              external_rooms, errors)
    mode = external_mode_cell(row_num, row, bool(dest_cell), errors)
    # '' tells materialize not to provision; _validate_file allocates a
    # bridged row's alias.
    vmr_alias = "" if dest_cell else required_str("vmr_alias")
    start_time = validate.cell(row, "start_time", row_num, errors,
                               validate.parse_time)
    end_time = validate.cell(row, "end_time", row_num, errors,
                             validate.parse_time)
    if start_time and end_time and end_time <= start_time:
        errors.append(f"row {row_num}: end_time must be after start_time.")

    start_date = end_date = days = None
    if (row.get("date") or "").strip():
        if any((row.get(key) or "").strip()
               for key in ("start_date", "end_date", "days_of_week")):
            errors.append(f"row {row_num}: pass either date (a one-off class) "
                          f"or start_date/end_date/days_of_week, not both.")
        else:
            start_date = end_date = validate.cell(
                row, "date", row_num, errors, validate.parse_date)
            if start_date:
                days = str(validate.to_date(start_date).weekday())
    else:
        start_date = validate.cell(row, "start_date", row_num, errors,
                                   validate.parse_date)
        end_date = validate.cell(row, "end_date", row_num, errors,
                                 validate.parse_date)
        if start_date and end_date and end_date < start_date:
            errors.append(f"row {row_num}: end_date must not be before "
                          f"start_date.")
        days = validate.cell(row, "days_of_week", row_num, errors,
                             validate.parse_days, message=validate.DAYS_CELL_MESSAGE)

    auto_reconnect = validate.yes_no_cell(row, "auto_reconnect", row_num,
                                          errors, default=True)

    outside_expected = validate.yes_no_cell(
        row, "outside_participant_expected", row_num, errors, default=bool(external))

    participants_raw = (row.get("participants") or "").strip()
    participants = []
    if not participants_raw:
        errors.append(f"row {row_num}: missing required field: participants")
    else:
        for part in participants_raw.split(";"):
            part = part.strip()
            if not part:
                continue
            if part not in known_rooms:
                # Always an error, never a silent skip.
                hint = get_close_matches(part, known_rooms, n=1)
                suggestion = f" Did you mean {hint[0]!r}?" if hint else ""
                errors.append(f"row {row_num}: unknown room: {part!r}.{suggestion}")
            elif part not in participants:
                participants.append(part)
        if not participants and not errors:
            errors.append(f"row {row_num}: participants must name at least "
                          f"one room.")

    if errors:
        return errors, None
    return [], {
        "name": name, "vmr_alias": vmr_alias, "start_time": start_time,
        "end_time": end_time, "days_of_week": days, "start_date": start_date,
        "end_date": end_date, "participants": participants,
        "auto_reconnect": auto_reconnect,
        "outside_participant_expected": outside_expected,
        "destination_kind": KIND_EXTERNAL if external else KIND_VMR,
        "external_destination_id": external["id"] if external else None,
        "external_mode": mode if external else None,
        # Not a series column: names the room in conflict messages.
        "external_room": external["name"] if external else None,
    }


def conflict_keys(data):
    """The `{key: label}` mapping `find_conflict` compares this row by.

    None (a VMR row) means "derive from the alias". An external row must
    supply its own, or two rows on one external room (both alias '') would
    not collide.
    """
    if data["destination_kind"] != KIND_EXTERNAL:
        return None
    labels = {f"ext:{data['external_destination_id']}":
                  f"External room {data['external_room']}",
              f"vmr:{data['vmr_alias']}": f"VMR alias {data['vmr_alias']}"}
    return {key: labels[key] for key in destination_keys(data)}


def _validate_file(db, config, csv_text):
    """(row reports, all_valid, parsed would-create rows, file error or None);
    the one pass both dry_run and commit_import use."""
    required_columns = ("name", "vmr_alias", "start_time", "end_time",
                        "participants")
    header, raw_rows = _read_data_rows(csv_text)
    # A `destination` column stands in for `vmr_alias`.
    missing = [c for c in required_columns if c not in header
               and not (c == "vmr_alias" and "destination" in header)]
    if missing:
        return [], False, [], f"Missing required column(s): {', '.join(missing)}"
    if not raw_rows:
        return [], False, [], "The file has no data rows."

    known_rooms = {d.name for d in config.devices if d.type == "codec"}
    external_rooms = {r["name"].strip().lower(): r
                      for r in db.schedule.list_external_destinations().values()}
    existing_series = db.schedule.list_series()
    pending = []          # fake series dicts, for conflicts within this file
    parsed = []
    rows_report = []
    all_valid = True
    # Aliases taken by earlier rows; the DB's set is read lazily, once.
    file_aliases = set()
    db_aliases = None

    for i, row in enumerate(raw_rows, start=1):
        errors, data = _validate_row(i, row, known_rooms, external_rooms)
        if errors:
            all_valid = False
            rows_report.append({"row": i, "status": "invalid", "errors": errors})
            continue

        allocated = None
        if data["external_mode"] == MODE_BRIDGED:
            # Allocate the bridged conference's alias now, from the import
            # band, so the conflict check below sees it. A later row may
            # still hand-type the same alias; overlaps are then refused.
            if db_aliases is None:
                db_aliases = db.schedule.taken_vmr_aliases()
            allocated = next_free_alias(db_aliases | file_aliases,
                                        IMPORT_VMR_ALIAS_BASE)
            data["vmr_alias"] = allocated
        if data["vmr_alias"]:
            file_aliases.add(data["vmr_alias"])
        # Reported only when the server chose it.
        allocated_report = {"vmr_alias": allocated} if allocated else {}

        conflict = find_conflict(
            existing_series + pending, None, data["vmr_alias"],
            data["start_time"], data["end_time"], data["days_of_week"],
            data["start_date"], data["end_date"], data["participants"],
            destination_keys=conflict_keys(data))
        if conflict:
            all_valid = False
            rows_report.append({"row": i, "status": "would_conflict",
                               "name": data["name"], "errors": [conflict],
                               **allocated_report})
            continue

        rows_report.append({"row": i, "status": "would_create",
                           "name": data["name"], "errors": [],
                           **allocated_report})
        parsed.append(data)
        pending.append({
            "id": None, "name": data["name"], "vmr_alias": data["vmr_alias"],
            "start_time": data["start_time"], "end_time": data["end_time"],
            "days_of_week": data["days_of_week"], "start_date": data["start_date"],
            "end_date": data["end_date"],
            "participants": json.dumps(data["participants"]),
            # destination_keys reads these for later rows' conflict checks.
            "destination_kind": data["destination_kind"],
            "external_destination_id": data["external_destination_id"],
            "external_mode": data["external_mode"],
        })

    return rows_report, all_valid, parsed, None


def dry_run(db, config, csv_text):
    """Per-row report (would_create / would_conflict / invalid); writes
    nothing. `valid` is True only if every row would create cleanly."""
    rows, valid, _parsed, file_error = _validate_file(db, config, csv_text)
    if file_error:
        return {"rows": [], "valid": False, "file_error": file_error}
    return {"rows": rows, "valid": valid}


def commit_import(db, config, csv_text, log_fn=None, pexip_client=None, alert_fn=None,
                  trigger_materialize=None):
    """Re-validate and, only if every row is clean, insert every series and
    materialize. Imported series are ordinary series afterwards."""
    rows = []
    try:
        with db.transaction():
            rows, valid, parsed, file_error = _validate_file(db, config, csv_text)
            if file_error:
                return {"rows": [], "valid": False, "file_error": file_error}
            if not valid:
                return {"rows": rows, "valid": False}

            # Validation, aliases and rows share the same owner transaction.
            for data in parsed:
                if data["external_mode"] == MODE_BRIDGED and data["vmr_alias"]:
                    db.schedule.claim_bridged_alias(data["name"], data["vmr_alias"],
                                                    adopt=False)

            created_ids = []
            for data in parsed:
                series_id = db.schedule.insert_series(
                    data["name"], data["vmr_alias"], data["start_time"], data["end_time"],
                    data["days_of_week"], data["start_date"], data["end_date"],
                    json.dumps(data["participants"]),
                    auto_reconnect=data["auto_reconnect"],
                    destination_kind=data["destination_kind"],
                    external_destination_id=data["external_destination_id"],
                    external_mode=data["external_mode"],
                    outside_participant_expected=data["outside_participant_expected"])
                created_ids.append(series_id)

    except DestinationError as e:
        return {"rows": rows, "valid": False,
                "file_error": f"{e} Nothing was imported; all claims were rolled back."}

    warnings = []
    try:
        if trigger_materialize is not None:
            trigger_materialize()
        else:
            mat = Materializer(db, log_fn=log_fn or (lambda m: None),
                               timezone_name=config.timezone,
                               devices=config.devices)
            mat.run()
            mat.sync_vmrs(pexip_client, alert_fn=alert_fn)
    except Exception as e:
        warnings.append(f"Schedule committed, but materialization failed: {e}")
        if log_fn:
            log_fn(warnings[-1])

    return {"rows": rows, "valid": True, "created_series_ids": created_ids,
            "warnings": warnings}
