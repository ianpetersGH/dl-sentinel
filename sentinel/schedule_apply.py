"""Apply the five schedule CSVs to the database (the inverse of export).

Declarative: a class the files do not mention is retired, so applying the
same files twice is a no-op. `plan_apply` validates and writes nothing;
`apply_plan` refuses a plan with errors. Absence soft-retires, never deletes
(occurrences join back to `series`). The planner and writer never contact
Pexip (new rooms land `pending`); the writer owns an atomic transaction.
`apply_online` is the running server's path: stale check,
backup, apply, then retired rooms deleted from Pexip.
"""

import json
import logging
import re
import shutil
import socket
import sqlite3
import tempfile
import threading
from contextlib import closing, nullcontext
from datetime import datetime
from difflib import get_close_matches
from pathlib import Path
from types import SimpleNamespace

from . import __version__, closures, schedule_export
from . import schedule_files as sf
from .backup import flush_file, quarantine, verify_backup
from .conflicts import find_conflict
from .constants import (
    IMPORT_VMR_ALIAS_BASE,
    LIVE_OCCURRENCE_STATUSES,
    MAX_FIELD_LEN,
)
from .destinations import next_free_alias
from . import validate
from .csv_import import conflict_keys, external_mode_cell
from .db import parse_json_list
from .materialize import is_managed_tag
from .stores.schedule import ScheduleStore
from .timeutil import local_today
from .destinations import (KIND_EXTERNAL, KIND_VMR, MODE_BRIDGED, MODE_DIRECT,
                           DestinationError)

# Stops a class name typed into `key` being read as a new key.
_KEY_RE = re.compile(r"[a-z0-9-]+")

# (attribute, heading, action lists): drives is_noop, summary, render_plan.
_SECTIONS = (
    ("classes", "CLASSES", ("create", "reactivate", "update", "retire")),
    ("rooms", "ROOMS", ("create", "update", "retire")),
    ("outside", "OUTSIDE DESTINATIONS", ("create", "update", "remove")),
    ("no_school", "NO-SCHOOL DAYS", ("add", "remove")),
    ("cancellations", "CANCELLATIONS", ("add", "remove")),
)


class ApplyError(Exception):
    """The plan cannot be applied, or a write refused part way through."""


class Plan:
    """What applying these files would change, per file.

    Action entries carry a `label`, what `apply_plan` needs, and for an
    update a `changes` list of "field: before -> after". `unchanged` is a count.
    """

    def __init__(self):
        self.errors = []
        self.notes = []
        self.classes = {"create": [], "update": [], "reactivate": [],
                        "retire": [], "unchanged": 0}
        self.rooms = {"create": [], "update": [], "retire": [], "unchanged": 0}
        self.outside = {"create": [], "update": [], "remove": [],
                        "unchanged": 0}
        self.no_school = {"add": [], "remove": [], "unchanged": 0}
        self.cancellations = {"add": [], "remove": [], "unchanged": 0}

    def is_noop(self):
        """True when applying would write nothing; a plan with errors is never
        a no-op."""
        if self.errors:
            return False
        for attribute, _heading, actions in _SECTIONS:
            section = getattr(self, attribute)
            if any(section[action] for action in actions):
                return False
        return True

    def counts(self):
        """{section: {action: n, ..., 'unchanged': n}} — the summary shape."""
        summary = {}
        for attribute, _heading, actions in _SECTIONS:
            section = getattr(self, attribute)
            summary[attribute] = {action: len(section[action])
                                  for action in actions}
            summary[attribute]["unchanged"] = section["unchanged"]
        return summary


# -- small shared helpers -------------------------------------------------


def _required(row, key, row_num, errors):
    return validate.cell(row, key, row_num, errors, max_len=MAX_FIELD_LEN)


def _date_cell(row, key, row_num, errors):
    return validate.cell(row, key, row_num, errors, validate.parse_date)


def _collect(plan, filename, errors):
    """File-stamp a helper's row errors: 'classes.csv row 3: ...'."""
    plan.errors.extend(f"{filename} {message}" for message in errors)


def _yes(value):
    return "yes" if value else "no"


# -- outside_destinations.csv ---------------------------------------------


def _plan_outside(db, plan, rows):
    """Plan the registry; return the final set keyed by lowered name (the
    identity `classes.csv` resolves by, matched case-insensitively)."""
    existing = {row["name"].strip().lower(): row
                for row in db.schedule.list_external_destinations().values()}
    final = {}
    for row_num, row in enumerate(rows, start=1):
        errors = []
        name = _required(row, "name", row_num, errors)
        destination = (row.get("destination") or "").strip()
        if name and not destination:
            errors.append(f"row {row_num}: {name} needs something to dial.")
        if name and name.lower() in final:
            errors.append(f"row {row_num}: {name!r} appears more than once; "
                          f"a name identifies one room.")
        if errors:
            _collect(plan, sf.OUTSIDE_FILE, errors)
            continue

        current = existing.get(name.lower())
        final[name.lower()] = {
            "name": name, "destination": destination,
            "dest_id": current["id"] if current else None,
        }
        if current is None:
            plan.outside["create"].append(
                {"label": f"{name} -> {destination}", "name": name,
                 "destination": destination})
        elif current["destination"] != destination:
            plan.outside["update"].append(
                {"label": current["name"], "name": current["name"],
                 "dest_id": current["id"], "destination": destination,
                 "changes": [f"destination: {current['destination']!r} -> "
                             f"{destination!r}"]})
        else:
            plan.outside["unchanged"] += 1

    for key in sorted(existing):
        if key not in final:
            current = existing[key]
            plan.outside["remove"].append(
                {"label": f"{current['name']} ({current['destination']})",
                 "name": current["name"], "dest_id": current["id"]})
    return final


# -- rooms.csv ------------------------------------------------------------


def _parse_rooms(db, plan, rows):
    """Validate rooms.csv, plan creates and updates, return the final set.

    The alias is the identity, never the name. Retires are planned later,
    once the classes are known.
    """
    existing = {row["alias"]: row for row in db.schedule.list_vmrs(include_retired=True)}
    final = {}
    for row_num, row in enumerate(rows, start=1):
        errors = []
        name = _required(row, "name", row_num, errors)
        alias = _required(row, "alias", row_num, errors)
        managed = validate.yes_no_cell(row, "managed_by_sentinel", row_num,
                                      errors, default=True)
        if alias and alias in final:
            errors.append(f"row {row_num}: alias {alias} appears more than "
                          f"once.")
        if errors:
            _collect(plan, sf.ROOMS_FILE, errors)
            continue

        entry = {
            "label": f"{alias} ({name})", "name": name, "alias": alias,
            "pin": (row.get("pin") or "").strip(),
            "host_view": (row.get("host_view") or "").strip(),
            "guest_view": (row.get("guest_view") or "").strip(),
            "managed_by_sentinel": managed,
        }
        final[alias] = entry

        current = existing.get(alias)
        if current is None:
            plan.rooms["create"].append(dict(entry))
            continue
        if not current["active"]:
            # A retired row keeps its alias so numbers are never recycled.
            _collect(plan, sf.ROOMS_FILE, [
                f"row {row_num}: alias {alias} was used by a retired room "
                f"({current['name']}); pick another alias."])
            continue
        if bool(current["managed_by_sentinel"]) != managed:
            _collect(plan, sf.ROOMS_FILE, [
                f"row {row_num}: managed_by_sentinel cannot be changed for an "
                f"existing room (it is "
                f"{_yes(current['managed_by_sentinel'])} on the server)."])
            continue

        changes = []
        for column in ("name", "pin", "host_view", "guest_view"):
            before = current[column] or ""
            if before != entry[column]:
                changes.append(f"{column}: {before!r} -> {entry[column]!r}")
        if changes:
            plan.rooms["update"].append(
                dict(entry, vmr_id=current["id"], changes=changes))
        else:
            plan.rooms["unchanged"] += 1
    return existing, final


def _plan_room_retires(plan, existing, final, class_aliases):
    """Retire the active rooms the file no longer mentions; refused while a
    final class still dials the alias."""
    for alias in sorted(existing):
        current = existing[alias]
        if not current["active"] or alias in final:
            continue
        if alias in class_aliases:
            plan.errors.append(
                f"{sf.ROOMS_FILE}: alias {alias} ({current['name']}) is not "
                f"in the file, but {sf.CLASSES_FILE} still holds a class on "
                f"it: {', '.join(sorted(class_aliases[alias]))}.")
            continue
        # The online apply (web/schedule.py) replaces this note with Pexip's result.
        note = (f"Room {alias} ({current['name']}) was retired here; delete "
                f"the conference in the Management Node by hand.")
        plan.rooms["retire"].append(
            {"label": f"{alias} ({current['name']})", "alias": alias,
             "name": current["name"], "vmr_id": current["id"],
             "manual_note": note})
        plan.notes.append(note)


# -- classes.csv ----------------------------------------------------------


def _parse_class_row(row_num, row, known_rooms, outside_by_name, errors):
    """One classes.csv row as series fields, or None.

    VMR class: vmr_alias only. Direct external: destination only. Bridged
    external: destination plus vmr_alias, or a blank alias to allocate one.
    """
    key = (row.get("key") or "").strip()
    if key and not _KEY_RE.fullmatch(key):
        errors.append(f"row {row_num}: key must be lowercase letters, digits "
                      f"and dashes (leave it blank for a new class).")
        key = ""

    name = _required(row, "name", row_num, errors)

    dest_cell = (row.get("destination") or "").strip()
    alias_cell = (row.get("vmr_alias") or "").strip()
    external = None
    if dest_cell:
        external = outside_by_name.get(dest_cell.lower())
        if external is None:
            hint = get_close_matches(
                dest_cell, [r["name"] for r in outside_by_name.values()], n=1)
            suggestion = f" Did you mean {hint[0]!r}?" if hint else ""
            errors.append(f"row {row_num}: unknown external room: "
                          f"{dest_cell!r}. It must name a row in "
                          f"{sf.OUTSIDE_FILE}.{suggestion}")
    mode = external_mode_cell(row_num, row, bool(dest_cell), errors)

    if not dest_cell:
        vmr_alias = _required(row, "vmr_alias", row_num, errors)
    elif mode == MODE_BRIDGED:
        vmr_alias = alias_cell              # blank means "allocate one"
    else:
        if alias_cell:
            errors.append(f"row {row_num}: a {MODE_DIRECT} external class is "
                          f"dialled from each room and holds no conference of "
                          f"ours, so leave vmr_alias blank (or set "
                          f"external_mode to {MODE_BRIDGED}).")
        # '' makes materialize skip provisioning.
        vmr_alias = ""

    start_time = validate.cell(row, "start_time", row_num, errors,
                               validate.parse_time)
    end_time = validate.cell(row, "end_time", row_num, errors,
                             validate.parse_time)
    if start_time and end_time and end_time <= start_time:
        errors.append(f"row {row_num}: end_time must be after start_time.")

    start_date = _date_cell(row, "start_date", row_num, errors)
    end_date = _date_cell(row, "end_date", row_num, errors)
    if start_date and end_date and end_date < start_date:
        errors.append(f"row {row_num}: end_date must not be before "
                      f"start_date.")

    days = validate.cell(row, "days_of_week", row_num, errors,
                         validate.parse_days,
                         message=validate.DAYS_CELL_MESSAGE)

    auto_reconnect = validate.yes_no_cell(row, "auto_reconnect", row_num,
                                          errors, default=True)
    paused = validate.yes_no_cell(row, "paused", row_num, errors,
                                  default=False)

    # None (a blank cell, or a 2.15 file without the column) keeps a
    # stored class's value; _plan_classes resolves it once the key is known.
    outside_expected = None
    if (row.get("outside_participant_expected") or "").strip():
        outside_expected = validate.yes_no_cell(
            row, "outside_participant_expected", row_num, errors,
            default=bool(external))

    participants = []
    for part in (row.get("participants") or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if part not in known_rooms:
            # Never a silent skip; name the nearest match.
            hint = get_close_matches(part, sorted(known_rooms), n=1)
            suggestion = f" Did you mean {hint[0]!r}?" if hint else ""
            errors.append(f"row {row_num}: unknown room: "
                          f"{part!r}.{suggestion}")
        elif part not in participants:
            participants.append(part)
    if not participants and not errors:
        errors.append(f"row {row_num}: participants must name at least one "
                      f"room.")

    if errors:
        return None
    return {
        "key": key, "name": name, "vmr_alias": vmr_alias,
        "start_time": start_time, "end_time": end_time, "days_of_week": days,
        "start_date": start_date, "end_date": end_date,
        "participants": participants, "auto_reconnect": auto_reconnect,
        "paused": paused, "host_view": (row.get("host_view") or "").strip(),
        "outside_participant_expected": outside_expected,
        "destination_kind": KIND_EXTERNAL if external else KIND_VMR,
        # Registry id, or a placeholder for a room this apply creates;
        # equal placeholders still collide in `destination_keys`.
        "external_destination_id": (
            (external["dest_id"] or f"new:{external['name'].lower()}")
            if external else None),
        "external_mode": mode if external else None,
        "destination_name": external["name"] if external else "",
        # Not a series column: names the room in conflict messages.
        "external_room": external["name"] if external else None,
    }


def _class_changes(current, data, dest_rows):
    """The fields that differ between a stored series and a file row,
    compared normalised so a respelling is not an edit."""
    stored_dest = ""
    if (current.get("destination_kind") or KIND_VMR) == KIND_EXTERNAL:
        row = dest_rows.get(current.get("external_destination_id"))
        stored_dest = row["name"] if row else ""
    pairs = [
        ("name", current["name"], data["name"]),
        ("vmr_alias", current["vmr_alias"] or "", data["vmr_alias"]),
        ("destination", stored_dest, data["destination_name"]),
        ("external_mode", current.get("external_mode") or "",
         data["external_mode"] or ""),
        ("start_time", current["start_time"], data["start_time"]),
        ("end_time", current["end_time"], data["end_time"]),
        ("days_of_week", ",".join(sorted(current["days_of_week"].split(","))),
         data["days_of_week"]),
        ("start_date", current["start_date"], data["start_date"]),
        ("end_date", current["end_date"], data["end_date"]),
        ("participants", parse_json_list(current["participants"]) or [],
         data["participants"]),
        ("auto_reconnect", bool(current["auto_reconnect"]),
         data["auto_reconnect"]),
        ("paused", bool(current["paused"]), data["paused"]),
        ("outside_participant_expected", bool(current["outside_participant_expected"]),
         data["outside_participant_expected"]),
        ("host_view", current["host_view"] or "", data["host_view"]),
    ]
    return [f"{field}: {before!r} -> {after!r}"
            for field, before, after in pairs if before != after]


def _assign_keys(plan, parsed, taken):
    """Give every blank-key row a key, refusing a duplicate. Explicit keys
    are claimed first; `taken` includes retired series' keys."""
    seen = {}
    for row_num, data in parsed:
        key = data["key"]
        if not key:
            continue
        if key in seen:
            plan.errors.append(
                f"{sf.CLASSES_FILE} row {row_num}: key {key!r} is already "
                f"used by row {seen[key]}; a key identifies one class.")
            continue
        seen[key] = row_num
        taken.add(key)
    for _row_num, data in parsed:
        if not data["key"]:
            data["key"] = sf.class_key(data["name"], taken)
            taken.add(data["key"])


def _live_series(db, today):
    """{series_id: (date, status)} for classes on air from `today` on
    (bounded so an old `failed` occurrence does not block)."""
    live = {}
    for occ in db.schedule.get_occurrences(today, "9999-12-31"):
        if occ["status"] in LIVE_OCCURRENCE_STATUSES:
            live.setdefault(occ["series_id"], (occ["date"], occ["status"]))
    return live


def _refuse_live(plan, live, series, name):
    """True (and an error recorded) if this series is mid-class."""
    found = live.get(series["id"])
    if not found:
        return False
    date, status = found
    plan.errors.append(
        f"{sf.CLASSES_FILE}: {name!r} has an occurrence on {date} that is "
        f"{status}; wait for it to finish, then apply.")
    return True


def _plan_classes(db, plan, rows, config, outside_by_name, file_aliases,
                  today):
    """Plan classes.csv; return (the final entries, the aliases they dial).

    Conflicts are checked between file rows only, since the file is the
    final active set.
    """
    known_rooms = {d.name for d in config.devices if d.type == "codec"}
    stored = db.schedule.list_series(include_inactive=True)
    by_key = {s["source_key"]: s for s in stored if s.get("source_key")}
    dest_rows = db.schedule.list_external_destinations()
    live = _live_series(db, today)

    parsed = []
    for row_num, row in enumerate(rows, start=1):
        errors = []
        data = _parse_class_row(row_num, row, known_rooms, outside_by_name,
                                errors)
        if data is None:
            _collect(plan, sf.CLASSES_FILE, errors)
            continue
        parsed.append((row_num, data))
    _assign_keys(plan, parsed, set(by_key))

    db_aliases = None
    pending = []             # fake series dicts, for within-file conflicts
    class_aliases = {}       # alias -> {names of the classes dialling it}
    final = []
    for row_num, data in parsed:
        current = by_key.get(data["key"])
        if data["outside_participant_expected"] is None:
            data["outside_participant_expected"] = (
                bool(current["outside_participant_expected"]) if current
                else data["destination_kind"] == KIND_EXTERNAL)

        if data["external_mode"] == MODE_BRIDGED and not data["vmr_alias"]:
            kept = (current or {}).get("vmr_alias") or ""
            if kept:
                # A blank alias keeps the class's existing conference.
                data["vmr_alias"] = kept
            else:
                if db_aliases is None:
                    db_aliases = db.schedule.taken_vmr_aliases()
                data["vmr_alias"] = next_free_alias(
                    db_aliases | file_aliases, IMPORT_VMR_ALIAS_BASE)
                data["allocated_alias"] = data["vmr_alias"]
                plan.notes.append(
                    f"Class {data['name']} was given VMR alias "
                    f"{data['vmr_alias']} for its bridged conference.")
        if data["vmr_alias"]:
            file_aliases.add(data["vmr_alias"])
            class_aliases.setdefault(data["vmr_alias"], set()).add(data["name"])

        conflict = find_conflict(
            pending, None, data["vmr_alias"], data["start_time"],
            data["end_time"], data["days_of_week"], data["start_date"],
            data["end_date"], data["participants"],
            destination_keys=conflict_keys(data))
        if conflict:
            _collect(plan, sf.CLASSES_FILE, [f"row {row_num}: {conflict}"])
            continue
        pending.append({
            "id": None, "name": data["name"], "vmr_alias": data["vmr_alias"],
            "start_time": data["start_time"], "end_time": data["end_time"],
            "days_of_week": data["days_of_week"],
            "start_date": data["start_date"], "end_date": data["end_date"],
            "participants": json.dumps(data["participants"]),
            "destination_kind": data["destination_kind"],
            "external_destination_id": data["external_destination_id"],
            "external_mode": data["external_mode"],
        })

        entry = {"label": f"{data['name']} [{data['key']}]",
                 "key": data["key"], "name": data["name"], "data": data,
                 "series_id": current["id"] if current else None,
                 "allocated_alias": data.get("allocated_alias")}
        final.append(entry)

        if current is None:
            plan.classes["create"].append(entry)
            continue
        changes = _class_changes(current, data, dest_rows)
        if current["active"] and not changes:
            plan.classes["unchanged"] += 1
            continue
        if _refuse_live(plan, live, current, data["name"]):
            continue
        entry["changes"] = changes
        if current["active"]:
            plan.classes["update"].append(entry)
        else:
            plan.classes["reactivate"].append(entry)

    keys_in_file = {entry["key"] for entry in final}
    for series in stored:
        if not series["active"] or series.get("source_key") in keys_in_file:
            continue
        if _refuse_live(plan, live, series, series["name"]):
            continue
        plan.classes["retire"].append(
            {"label": f"{series['name']} [{series.get('source_key') or '-'}]",
             "key": series.get("source_key"), "name": series["name"],
             "series_id": series["id"]})
    return final, class_aliases


# -- no_school_days.csv and cancellations.csv -----------------------------


def _plan_no_school(db, plan, rows, districts, today):
    """Keyed by (date, district); district '' is the all-district day.

    A new closure dated before `today` is refused; an existing one is left
    alone so a plain export -> apply round-trips."""
    existing = {(date, ""): (reason or "", None)
                for date, reason in db.schedule.get_exception_days().items()}
    for c in db.schedule.get_district_closures():
        existing[(c["date"], c["district"])] = (c["reason"] or "",
                                                c["until"] or None)

    def label(date, district, reason, until=None):
        return " ".join(p for p in (date, district,
                                    f"until {until}" if until else "", reason)
                        if p)

    final = {}
    for row_num, row in enumerate(rows, start=1):
        errors = []
        date = _date_cell(row, "date", row_num, errors)
        reason = (row.get("reason") or "").strip()
        district = (row.get("district") or "").strip()
        until = validate.cell(row, "until", row_num, errors,
                              validate.parse_time, required=False)
        if closures.is_all(district):
            district = ""
            if until:
                errors.append(f"row {row_num}: a delayed opening (until) "
                              f"needs a district; add one row per district.")
        elif district not in districts:
            errors.append(f"row {row_num}: unknown district {district!r}; "
                          f"leave it blank for every district, or use one "
                          f"of: {', '.join(districts)}.")
        key = (date, district)
        if date and key in final:
            errors.append(f"row {row_num}: {label(date, district, '')} "
                          f"appears more than once.")
        if date and district and date < today and key not in existing:
            errors.append(f"row {row_num}: That date has passed; a district "
                          f"can only be closed today or later.")
        if errors:
            _collect(plan, sf.NO_SCHOOL_FILE, errors)
            continue
        final[key] = (reason, until)
        entry = {"label": label(date, district, reason, until), "date": date,
                 "district": district, "reason": reason, "until": until}
        if key not in existing:
            plan.no_school["add"].append({**entry, "was": None})
            continue
        was, was_until = existing[key]
        changes = []
        if was != reason:
            changes.append(f"reason: {was!r} -> {reason!r}")
        if was_until != until:
            changes.append(f"until: {was_until or 'all day'} -> "
                           f"{until or 'all day'}")
        if changes:
            plan.no_school["add"].append(
                {**entry, "was": was, "changes": changes})
        else:
            plan.no_school["unchanged"] += 1

    for key in sorted(existing):
        if key not in final:
            date, district = key
            plan.no_school["remove"].append(
                {"label": label(date, district, *existing[key]),
                 "date": date, "district": district})


def _plan_cancellations(db, plan, rows, final_classes):
    """Plan the per-instance cancellation rules, only for classes this file
    describes (rules on retired classes are not exported)."""
    by_key = {entry["key"] for entry in final_classes}
    series_to_key = {entry["series_id"]: entry["key"]
                     for entry in final_classes
                     if entry["series_id"] is not None}
    existing = {}
    for rule in db.schedule.get_cancellations():
        key = series_to_key.get(rule["series_id"])
        if key is not None:
            existing[(key, rule["date"])] = rule

    final = set()
    for row_num, row in enumerate(rows, start=1):
        errors = []
        class_key = (row.get("class_key") or "").strip()
        date = _date_cell(row, "date", row_num, errors)
        reason = (row.get("reason") or "").strip()
        if not class_key:
            errors.append(f"row {row_num}: missing required field: class_key")
        elif class_key not in by_key:
            errors.append(f"row {row_num}: no class in {sf.CLASSES_FILE} has "
                          f"the key {class_key!r}.")
        if date and (class_key, date) in final:
            errors.append(f"row {row_num}: {class_key} on {date} appears more "
                          f"than once.")
        if errors:
            _collect(plan, sf.CANCELLATIONS_FILE, errors)
            continue

        final.add((class_key, date))
        label = f"{class_key} on {date}" + (f" ({reason})" if reason else "")
        rule = existing.get((class_key, date))
        if rule is None:
            plan.cancellations["add"].append(
                {"label": label, "class_key": class_key, "date": date,
                 "reason": reason})
            continue
        was = rule["reason"] or ""
        if was != reason:
            plan.cancellations["add"].append(
                {"label": label, "class_key": class_key, "date": date,
                 "reason": reason,
                 "changes": [f"reason: {was!r} -> {reason!r}"]})
        else:
            plan.cancellations["unchanged"] += 1

    for pair in sorted(existing):
        if pair not in final:
            class_key, date = pair
            plan.cancellations["remove"].append(
                {"label": f"{class_key} on {date}", "class_key": class_key,
                 "date": date, "series_id": existing[pair]["series_id"]})


# -- the three public entry points ----------------------------------------


def plan_apply(db, config, files, today):
    """What applying `files` to `db` would do. Writes nothing.

    Every problem, including a missing file, lands in `plan.errors` as a
    'classes.csv row 3: ...' string; nothing raises for bad data.
    """
    plan = Plan()
    rows = {}
    for filename in sf.CSV_FILES:
        if filename not in files:
            plan.errors.append(f"{filename}: the file is missing.")
            continue
        try:
            rows[filename] = sf.read_schedule_csv(filename, files[filename])
        except ValueError as e:
            plan.errors.append(f"{filename}: {e}")
    if len(rows) != len(sf.CSV_FILES):
        # Partial parses would plan spurious retires.
        return plan

    outside_by_name = _plan_outside(db, plan, rows[sf.OUTSIDE_FILE])
    existing_rooms, final_rooms = _parse_rooms(db, plan, rows[sf.ROOMS_FILE])
    final_classes, class_aliases = _plan_classes(
        db, plan, rows[sf.CLASSES_FILE], config, outside_by_name,
        set(final_rooms), today)
    _plan_room_retires(plan, existing_rooms, final_rooms, class_aliases)

    # No guard here on removing an outside room a class needs: a class row
    # can only name a room this file keeps, and delete_external_destination
    # refuses while an active series dials it.

    _plan_no_school(db, plan, rows[sf.NO_SCHOOL_FILE],
                    closures.closable_districts(
                        config.devices, _excluded_schools(config)), today)
    _plan_cancellations(db, plan, rows[sf.CANCELLATIONS_FILE], final_classes)
    return plan


def _excluded_schools(config):
    """fleet_policy.closure_excluded_schools; tools that plan from a bare
    device list have no policy and exclude nothing."""
    policy = getattr(config, "fleet_policy", None)
    return getattr(policy, "closure_excluded_schools", ())


def _claim(db, entry):
    """Claim a bridged class's conference in `vmrs`, or raise ApplyError.

    `adopt` is True for an alias the file names (its room exists); an alias
    the plan allocated must still be free.
    """
    data = entry["data"]
    if data["external_mode"] != MODE_BRIDGED or not data["vmr_alias"]:
        return
    try:
        db.schedule.claim_bridged_alias(data["name"], data["vmr_alias"],
                                        host_view=data["host_view"] or None,
                                        adopt=not entry.get("allocated_alias"))
    except DestinationError as e:
        raise ApplyError(f"{data['name']}: {e}") from e


def _write_series(db, entry, dest_ids, today, series_id=None):
    """Insert or update one series from its plan entry; returns its id."""
    data = entry["data"]
    external = data["destination_kind"] == KIND_EXTERNAL
    dest_id = (dest_ids.get(data["destination_name"].lower())
               if external else None)
    if external and dest_id is None:
        raise ApplyError(
            f"{data['name']}: external room {data['destination_name']!r} was "
            f"not registered; nothing further was written.")
    fields = dict(
        auto_reconnect=data["auto_reconnect"],
        host_view=data["host_view"] or None,
        destination_kind=data["destination_kind"],
        external_destination_id=dest_id,
        external_mode=data["external_mode"],
        paused=data["paused"],
        outside_participant_expected=data["outside_participant_expected"])
    if series_id is None:
        return db.schedule.insert_series(
            data["name"], data["vmr_alias"], data["start_time"],
            data["end_time"], data["days_of_week"], data["start_date"],
            data["end_date"], json.dumps(data["participants"]), **fields)
    db.schedule.update_series(
        series_id, data["name"], data["vmr_alias"], data["start_time"],
        data["end_time"], data["days_of_week"], data["start_date"],
        data["end_date"], json.dumps(data["participants"]), today, **fields)
    return series_id


def apply_plan(db, plan, today):
    """Write the plan. Returns a summary dict of counts plus the notes.

    Order: destinations and rooms are created before classes; classes are
    retired before their rooms and destinations; cancellations come last.
    Every store write joins one owned transaction, including nested helpers.
    """
    if plan.errors:
        raise ApplyError("This schedule cannot be applied:\n  " +
                         "\n  ".join(plan.errors))

    with db.transaction():
        for entry in plan.outside["create"]:
            db.schedule.create_external_destination(entry["name"], entry["destination"])
        for entry in plan.outside["update"]:
            db.schedule.update_external_destination(entry["dest_id"], entry["destination"])
        dest_ids = {row["name"].strip().lower(): row["id"]
                    for row in db.schedule.list_external_destinations().values()}

        for entry in plan.rooms["create"]:
            db.schedule.insert_vmr(entry["name"], entry["alias"], pin=entry["pin"] or None,
                                   host_view=entry["host_view"] or None,
                                   guest_view=entry["guest_view"] or None,
                                   managed_by_sentinel=entry["managed_by_sentinel"])
        for entry in plan.rooms["update"]:
            db.schedule.update_vmr(entry["vmr_id"], entry["name"],
                                   pin=entry["pin"] or None,
                                   host_view=entry["host_view"] or None,
                                   guest_view=entry["guest_view"] or None)

        for entry in plan.classes["create"]:
            _claim(db, entry)
            db.schedule.set_series_source_key(
                _write_series(db, entry, dest_ids, today), entry["key"])
        for entry in plan.classes["reactivate"]:
            db.schedule.reactivate_series(entry["series_id"])
            _claim(db, entry)
            _write_series(db, entry, dest_ids, today, entry["series_id"])
        for entry in plan.classes["update"]:
            _claim(db, entry)
            _write_series(db, entry, dest_ids, today, entry["series_id"])
        for entry in plan.classes["retire"]:
            db.schedule.deactivate_series(entry["series_id"], today)

        for entry in plan.rooms["retire"]:
            db.schedule.retire_vmr(entry["vmr_id"])
        for entry in plan.outside["remove"]:
            db.schedule.delete_external_destination(entry["dest_id"])

        for entry in plan.no_school["add"]:
            if entry.get("district"):
                # An upsert; the next materialization rebuilds the date.
                db.schedule.add_district_closure(entry["date"], entry["district"],
                                                 entry["reason"], entry.get("until"))
                continue
            if entry["was"] is not None:
                # INSERT OR IGNORE: remove first so a new reason lands.
                db.schedule.remove_exception_day(entry["date"])
            db.schedule.add_exception_day(entry["date"], entry["reason"])
        for entry in plan.no_school["remove"]:
            if entry.get("district"):
                db.schedule.remove_district_closure(entry["date"], entry["district"])
            else:
                db.schedule.remove_exception_day(entry["date"])

        keyed = {s["source_key"]: s for s in db.schedule.list_series() if s.get("source_key")}
        for entry in plan.cancellations["add"]:
            series = keyed.get(entry["class_key"])
            if series is None:
                raise ApplyError(
                    f"{sf.CANCELLATIONS_FILE}: no class with key "
                    f"{entry['class_key']!r} exists after the classes were "
                    f"written.")
            db.schedule.add_cancellation(series["id"], entry["date"], entry["reason"])
        for entry in plan.cancellations["remove"]:
            series = keyed.get(entry["class_key"])
            # 'paused' so restoring a date does not re-arm a paused series.
            restore = "paused" if series and series["paused"] else "pending"
            db.schedule.remove_cancellation(entry["series_id"], entry["date"],
                                            restore_status=restore)

        summary = plan.counts()
        summary["notes"] = list(plan.notes)
        return summary


def render_plan(plan):
    """The plan as text: one section per file with counts, changed fields
    under each update, errors last."""
    lines = ["DL Sentinel schedule apply plan", "=" * 60]
    for attribute, heading, actions in _SECTIONS:
        section = getattr(plan, attribute)
        counts = ", ".join(f"{action} {len(section[action])}"
                           for action in actions)
        lines += ["", f"{heading} - {counts}, unchanged {section['unchanged']}"]
        for action in actions:
            for entry in section[action]:
                lines.append(f"    {action:<11}{entry['label']}")
                lines += [f"                 {change}"
                          for change in entry.get("changes", [])]

    if plan.notes:
        lines += ["", "NOTES - things this step cannot do for you:"]
        lines += [f"    {note}" for note in plan.notes]

    if plan.errors:
        lines += ["", f"ERRORS ({len(plan.errors)}) - nothing will be written "
                      f"until these are fixed:"]
        lines += [f"    {message}" for message in plan.errors]
    elif plan.is_noop():
        lines += ["", "Nothing to do - the database already matches these "
                      "files."]
    return "\n".join(lines)


# -- the online apply (POST /api/schedule/apply) -------------------------

# What `apply_online` reports, beside its result.
STALE = "stale"          # the base fingerprint no longer matches; 409
INVALID = "invalid"      # the plan has errors; 422
PLANNED = "planned"      # a dry run, or nothing to do
APPLIED = "applied"
FAILED = "failed"        # database write rolled back; 500

# Bulk applies used to serialize on the DB lock. Keep them serialized while
# releasing that lock for the copy, including retention of each active undo.
_APPLY_LOCK = threading.Lock()


def delete_retired_room(client, vmr):
    """Remove a retired VMR's conference from Pexip; a note if it stayed.

    Inline, because nothing reconciles a retired row afterwards; the row
    stays retired even if Pexip refuses, or the materializer would recreate
    the room. Shared with DELETE /api/vmrs/<id>.
    """
    conf_id = vmr.get("pexip_conference_id")
    if not vmr.get("managed_by_sentinel", 1):
        return ("This VMR was not created by DL Sentinel, so it was left "
                "on the Management Node.")
    if client is not None and not conf_id:
        # Before 2.17.0 a create's id was lost (Pexip answers 201 with an
        # empty body), so a room retired before the next sync had none.
        conf_id = _owned_conference_id(client, vmr.get("alias"))
    if client is None or not conf_id:
        return ("No matching room was deleted on Pexip — DL Sentinel has "
                "no record of provisioning one.")
    try:
        client.delete_conference(conf_id)
    except Exception as e:
        # Still retired, or the materializer would recreate the room.
        return (f"Retired here, but Pexip refused to delete the room: "
                f"{e}. Remove it in the Management Node.")
    return None


def _owned_conference_id(client, alias):
    """The id of the conference carrying `alias`, only if its tag says DL
    Sentinel made it; None otherwise or when the node cannot be read."""
    try:
        conf = client.conference_for_alias(alias)
    except Exception:
        return None
    if not conf:
        return None
    if not is_managed_tag(conf.get("tag")):
        return None
    return conf.get("id")


def _with_metadata(files):
    """`files` plus their EXPORTED_FROM.json, and that metadata."""
    metadata = schedule_export.export_metadata(
        sf.schedule_fingerprint(files), socket.gethostname(), __version__)
    return {**files, sf.METADATA_FILE: schedule_export.metadata_text(metadata)}, \
        metadata


def _backup(db, report):
    """A consistent undo copy and plan, without holding the shared DB lock.

    Publish only completed copies; separate applies never share a folder.
    """
    backups = db.path.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    # apply_online serializes the sole service writer before it enters here.
    # A hidden folder from an earlier attempt is never an active copy in this
    # process. Preserve it visibly, without guessing whether an apply ran.
    _recover_backup_staging(backups)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    pending = Path(tempfile.mkdtemp(prefix=f".schedule_apply_{stamp}_",
                                    dir=backups))
    try:
        db.backup_to(pending / db.path.name)
        verify_backup(pending / db.path.name)
        (pending / "apply_report.txt").write_text(report + "\n",
                                                  encoding="utf-8")
        flush_file(pending / db.path.name)
        flush_file(pending / "apply_report.txt")
        backup_dir = pending.with_name(pending.name[1:])
        pending.rename(backup_dir)
    except Exception:
        if pending.exists():
            try:
                saved = quarantine(pending)
                logging.getLogger(__name__).warning(
                    "Schedule backup failed; evidence retained at %s", saved)
            except OSError:
                logging.getLogger(__name__).warning(
                    "Schedule backup failed; staging retained at %s", pending)
        raise
    return backup_dir


def _recover_backup_staging(backups):
    """Retain interrupted staging for inspection; never resume its mutation."""
    for pending in sorted(backups.glob(".schedule_apply_*")):
        if not pending.is_dir() or pending.is_symlink():
            continue
        try:
            saved = quarantine(pending)
        except OSError as error:
            logging.getLogger(__name__).warning(
                "Could not recover schedule backup staging %s: %s", pending, error)
        else:
            logging.getLogger(__name__).warning(
                "Interrupted schedule backup retained at %s; apply outcome unknown", saved)


def _backup_fingerprint(path):
    """Read the saved schedule without running DB migrations on the copy."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                 uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        # ScheduleStore needs only these DB read primitives. This private
        # connection is used by one thread and cannot write to the backup.
        snapshot = SimpleNamespace(conn=conn, dict_cursor=conn.cursor,
                                   locked=lambda: nullcontext(conn))
        snapshot.schedule = ScheduleStore(snapshot)
        return schedule_export.fingerprint(snapshot)


def _verify_schedule_backup(path, db_name):
    verify_backup(path / db_name)
    report = path / "apply_report.txt"
    if report.is_symlink() or not report.is_file() or report.stat().st_size == 0:
        raise ValueError("missing schedule apply plan")


def _prune_backups(current, db_name):
    """Keep the newest ten completed schedule copies, including older names."""
    # An incomplete/corrupt directory must not count as a restore point and
    # cause the last real undo copies to be discarded.
    try:
        _verify_schedule_backup(current, db_name)
    except Exception as error:
        logging.getLogger(__name__).warning("Cannot verify current schedule backup %s: %s", current, error)
        return
    copies = []
    for path in sorted(current.parent.glob("schedule_apply_*"), reverse=True):
        if path == current or not path.is_dir() or path.is_symlink():
            continue
        try:
            _verify_schedule_backup(path, db_name)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Keeping unverified schedule backup %s: %s", path, error)
        else:
            copies.append(path)
    # This apply's undo is always kept, even after a wall-clock correction.
    for path in copies[9:]:
        try:
            shutil.rmtree(path)
        except OSError as e:
            # A retention failure must not turn a completed apply into an
            # error or discard its undo copy. Retry on the next apply.
            logging.getLogger(__name__).warning(
                "Could not prune schedule backup %s: %s", path, e)


def apply_online(service, files, *, base_fingerprint=None, force=False,
                 dry_run=False):
    """Apply the five files to the running server: `(outcome, result)`.

    The offline tool's planner and writer, under the DB lock, with a backup
    outside it. Check `base_fingerprint` (refused unless `force`), then
    revalidate after the copy even when forced. Retired rooms are deleted
    from Pexip outside the lock. An applied
    result carries the resulting files, so the caller can refresh
    schedule/. Raises schedule_export.ExportError when the live schedule
    cannot be exported.
    """
    with _APPLY_LOCK:
        return _apply_online(service, files, base_fingerprint=base_fingerprint,
                             force=force, dry_run=dry_run)


def _apply_online(service, files, *, base_fingerprint, force, dry_run):
    db = service.db
    today = local_today(service.config.timezone)

    with db.locked():
        live = schedule_export.export_files(db)
        live_fingerprint = sf.schedule_fingerprint(live)
        if (base_fingerprint and base_fingerprint != live_fingerprint
                and not force):
            return STALE, {
                "description": "The server's schedule has changed since "
                               "these files were exported. Nothing was "
                               "written. Re-export and reconcile, or "
                               "pass force to discard the changes in "
                               "the diff.",
                "stale": True,
                "live_fingerprint": live_fingerprint,
                "diff": sf.diff_text(live, files)}

        plan = plan_apply(db, service.config, files, today)
        result = {"plan": render_plan(plan), "counts": plan.counts(),
                  "notes": list(plan.notes), "errors": list(plan.errors),
                  "applied": False}
        if plan.errors:
            result["description"] = ("These files have errors; nothing was "
                                     "written.")
            return INVALID, result
        if dry_run or plan.is_noop():
            return PLANNED, result

    backup_dir = _backup(db, result["plan"])
    result["backup"] = str(backup_dir)
    backup_fingerprint = _backup_fingerprint(backup_dir / db.path.name)

    try:
        with db.transaction():
            current = schedule_export.export_files(db)
            current_fingerprint = sf.schedule_fingerprint(current)
            if (current_fingerprint != live_fingerprint
                    or backup_fingerprint != live_fingerprint):
                result.update(
                    description="The server's schedule changed during the "
                                "backup. Nothing was applied. Re-export and "
                                "reconcile before trying again.",
                    stale=True, live_fingerprint=current_fingerprint,
                    diff=sf.diff_text(current, files))
                return STALE, result

            # Occurrence state is not exported: a class may have gone on air
            # while the backup ran even when the schedule fingerprint matches.
            today = local_today(service.config.timezone)
            before_plan = plan
            plan = plan_apply(db, service.config, files, today)
            result.update(plan=render_plan(plan), counts=plan.counts(),
                          notes=list(plan.notes), errors=list(plan.errors))
            if plan.errors:
                result["description"] = ("These files have errors; nothing was "
                                         "written.")
                return INVALID, result
            if vars(plan) != vars(before_plan):
                # Retired classes and reserved aliases also affect the plan,
                # but are not all represented in an active-schedule export.
                result.update(
                    description="The schedule apply plan changed during the "
                                "backup. Nothing was applied. Review the new "
                                "plan before trying again.",
                    stale=True, live_fingerprint=current_fingerprint,
                    diff=sf.diff_text(current, files))
                return STALE, result
            retired = [(entry, db.schedule.get_vmr(entry["vmr_id"]))
                       for entry in plan.rooms["retire"]]
            apply_plan(db, plan, today)
            applied = schedule_export.export_files(db)

    except Exception as e:
        result["errors"] = [
            f"The schedule apply failed and was rolled back: {e}. "
            f"The previous schedule is unchanged; backup: {backup_dir}."]
        result["description"] = result["errors"][0]
        return FAILED, result

    # Only a committed apply may retire older restore points.
    _prune_backups(backup_dir, db.path.name)

    # Network I/O, so outside the lock.
    manual = {entry["manual_note"] for entry, _vmr in retired}
    notes = [note for note in plan.notes if note not in manual]
    pexip = getattr(service.orchestrator, "pexip", None)
    for entry, vmr in retired:
        note = delete_retired_room(pexip, vmr)
        if note:
            notes.append(f"Room {entry['label']}: {note}")
    try:
        service.trigger_materialize()
    except Exception as e:
        notes.append(f"Schedule committed, but materialization failed: {e}. "
                     "Retry materialization after fixing the reported error.")
    service.log(f"Schedule applied over the API: {backup_dir.name}")

    applied, metadata = _with_metadata(applied)
    result.update(applied=True, notes=notes, files=applied,
                  metadata=metadata)
    return APPLIED, result
