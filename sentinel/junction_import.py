"""Import a term's classes from the course-database catalog export.

The export lacks days, VMRs and codec identities, so this module bridges it:
trailing `Receive Site` / `Enrollment Number` pairs are read positionally;
days come from a token in the course name or default to M-F; one VMR alias is
allocated per course and reused on re-import; free-text sites are fuzzy-
matched to codecs, and the rest are answered once by the operator and saved.
`dry_run` writes nothing; `commit_import` re-validates, all-or-nothing.
"""

import json
import re
from datetime import datetime
from difflib import get_close_matches

from . import validate
from .conflicts import find_conflict
from .constants import IMPORT_VMR_ALIAS_BASE, MAX_FIELD_LEN
from .destinations import next_free_alias
from .destinations import KIND_EXTERNAL, KIND_VMR, classify
from .materialize import Materializer

COURSE_NAME = "Course Name"
RECEIVE_SITE = "Receive Site"

REQUIRED_COLUMNS = (COURSE_NAME, "Active", "Course Type", "Start Time",
                    "End Time", "Start Date", "End Date", "Host Site")

ACTIVE_VALUE = "active"
INTERACTIVE_VIDEO = "interactive video"

# A course meets every weekday unless its name says otherwise.
DEFAULT_DAYS = "0,1,2,3,4"

_DAY_INDEX = {"M": 0, "T": 1, "W": 2, "R": 3, "H": 3, "F": 4}
_RANGE_ORDER = [0, 1, 2, 3, 4]

# Day letters, slash-separated or one dash for a range (`M/W`, `M-TH`).
_DAY_WORD = re.compile(r"^[MTWRFH]+(?:[/][MTWRFH]+)*(?:-[MTWRFH]+)?$")


class SiteResolutionError(ValueError):
    """A site name that resolves to nothing we can dial."""


def _clean(value):
    return (value or "").strip()


def parse_time(value):
    """'12:18 pm' -> '12:18'; a 24-hour 'HH:MM' is accepted too."""
    text = _clean(value).upper().replace(".", "")
    text = re.sub(r"\s+", " ", text)
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError(f"{value!r} is not a time like '8:03 am'")


def _days_from_token(token):
    """The weekday set a single token names, or None.

    TH is Thursday. A one-letter token is ignored (more likely an initial).
    """
    if "-" in token:
        start, _, end = token.partition("-")
        first = _day_letters(start)
        last = _day_letters(end)
        if not first or not last or len(first) != 1 or len(last) != 1:
            return None
        lo, hi = min(first), max(last)
        if hi < lo:
            return None
        return {d for d in _RANGE_ORDER if lo <= d <= hi}

    letters = token.replace("/", "")
    if len(letters) < 2:
        return None
    return _day_letters(letters)


def _day_letters(letters):
    days = set()
    i = 0
    while i < len(letters):
        if letters[i:i + 2] == "TH":
            days.add(3)
            i += 2
            continue
        day = _DAY_INDEX.get(letters[i])
        if day is None:
            return None
        days.add(day)
        i += 1
    return days or None


def parse_days(course_name):
    """(days string, True if the name said so) for one course name.

    `Criminal Law M/W` -> ('0,2', True); no day token -> ('0,1,2,3,4', False).
    """
    for raw in re.split(r"[\s,]+", _clean(course_name).upper()):
        word = raw.strip("()[]#.").strip()
        if not word or not _DAY_WORD.match(word):
            continue
        days = _days_from_token(word)
        if days:
            return ",".join(str(d) for d in sorted(days)), True
    return DEFAULT_DAYS, False


def read_export(csv_text):
    """(header, rows); each row's trailing site pairs become `receive_sites`."""
    import csv
    import io

    reader = csv.reader(io.StringIO(csv_text))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        return [], []

    try:
        first_receive = header.index(RECEIVE_SITE)
    except ValueError:
        first_receive = len(header)

    rows = []
    for raw in reader:
        if not raw or not any(_clean(cell) for cell in raw):
            continue
        row = {}
        for name, value in zip(header[:first_receive], raw[:first_receive],
                               strict=False):
            row[name] = value
        receive = []
        # Trailing pairs: site, enrollment, ...; only the site is kept.
        for i in range(first_receive, len(raw), 2):
            site = _clean(raw[i])
            if site:
                receive.append(site)
        row["receive_sites"] = receive
        rows.append(row)
    return header, rows


def course_key(row):
    """A course's identity across re-imports: normalized name + course year."""
    name = re.sub(r"\s+", " ", _clean(row.get(COURSE_NAME))).lower()
    year = _clean(row.get("Course Year")).lower()
    return f"{name}|{year}"


def _match_site(site, known_rooms):
    """The codec this site names, or None: exact after normalizing, then fuzzy."""
    def norm(value):
        return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()

    target = norm(site)
    by_norm = {norm(r): r for r in known_rooms}
    if target in by_norm:
        return by_norm[target]
    hit = get_close_matches(target, list(by_norm), n=1, cutoff=0.85)
    return by_norm[hit[0]] if hit else None


def site_map_key(site):
    return re.sub(r"\s+", " ", _clean(site)).lower()


def _resolve_sites(row, known_rooms, site_map):
    """(participants, external sites, unresolved site names); an unresolved
    site is a question for the operator, not an error."""
    participants = []
    external = []
    unresolved = []
    seen = set()

    sites = [_clean(row.get("Host Site"))] + list(row.get("receive_sites") or [])
    for site in sites:
        if not site or site_map_key(site) in seen:
            continue
        seen.add(site_map_key(site))

        mapped = site_map.get(site_map_key(site))
        if mapped:
            if mapped["kind"] == KIND_VMR and mapped["destination"] in known_rooms:
                # The operator answered with one of our rooms.
                if mapped["destination"] not in participants:
                    participants.append(mapped["destination"])
            else:
                external.append({"site": site,
                                 "destination": mapped["destination"],
                                 "kind": mapped["kind"]})
            continue

        room = _match_site(site, known_rooms)
        if room:
            if room not in participants:
                participants.append(room)
            continue
        unresolved.append(site)

    return participants, external, unresolved


def _allocate_alias(taken):
    """The lowest free alias in the import band, away from hand-typed ones."""
    return next_free_alias(taken, IMPORT_VMR_ALIAS_BASE)


def _validate_row(row_num, row, known_rooms, site_map):
    """([errors], parsed fields or None, [unresolved site names])."""
    errors = []
    unresolved = []

    name = re.sub(r"\s+", " ", _clean(row.get(COURSE_NAME)))
    if not name:
        errors.append(f"row {row_num}: missing required field: {COURSE_NAME}")
    elif len(name) > MAX_FIELD_LEN:
        errors.append(f"row {row_num}: {COURSE_NAME} is too long "
                      f"(max {MAX_FIELD_LEN} characters).")

    times = {}
    for label, key in (("start_time", "Start Time"), ("end_time", "End Time")):
        try:
            times[label] = parse_time(row.get(key))
        except ValueError as e:
            errors.append(f"row {row_num}: {key}: {e}")
    if len(times) == 2 and times["end_time"] <= times["start_time"]:
        errors.append(f"row {row_num}: End Time must be after Start Time.")

    dates = {}
    for label, key in (("start_date", "Start Date"), ("end_date", "End Date")):
        value = validate.cell(row, key, row_num, errors, validate.parse_date)
        if value:
            dates[label] = value
    if len(dates) == 2 and dates["end_date"] < dates["start_date"]:
        errors.append(f"row {row_num}: End Date must not be before Start Date.")

    days, days_from_name = parse_days(name)
    participants, external, unresolved = _resolve_sites(row, known_rooms, site_map)
    if not participants and not external and not unresolved:
        errors.append(f"row {row_num}: no Host Site or Receive Site to dial.")

    if errors:
        return errors, None, unresolved

    return [], {
        "name": name,
        "course_key": course_key(row),
        "start_time": times["start_time"], "end_time": times["end_time"],
        "start_date": dates["start_date"], "end_date": dates["end_date"],
        "days_of_week": days, "days_from_name": days_from_name,
        "participants": participants, "external_sites": external,
        "time_status": _clean(row.get("Time Status")),
        "teacher": _clean(row.get("Teacher")),
        "department": _clean(row.get("Department")),
        "comments": _clean(row.get("Comments")),
    }, unresolved


def _skip_reason(row, include_proposed):
    """Why this catalog row isn't a class to schedule, or None.

    `proposed` times import unless excluded: most rows are proposed.
    """
    if _clean(row.get("Active")).lower() != ACTIVE_VALUE:
        return f"Active is {_clean(row.get('Active')) or 'blank'!r}"
    if _clean(row.get("Course Type")).lower() != INTERACTIVE_VIDEO:
        return (f"Course Type is "
                f"{_clean(row.get('Course Type')) or 'blank'!r}, not "
                f"Interactive Video")
    if not include_proposed and _clean(row.get("Time Status")).lower() == "proposed":
        return "Time Status is proposed"
    return None


def _validate_file(db, config, csv_text, include_proposed=True):
    """(row reports, all_valid, rows to write, unresolved sites, file error);
    the one pass both dry_run and commit_import use."""
    header, raw_rows = read_export(csv_text)
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        return [], False, [], [], (f"This does not look like a DL Junction "
                                   f"course export — missing column(s): "
                                   f"{', '.join(missing)}")
    if not raw_rows:
        return [], False, [], [], "The file has no data rows."

    known_rooms = {d.name for d in config.devices if d.type == "codec"}
    site_map = db.schedule.get_site_destinations()
    existing_series = db.schedule.list_series()
    by_id = {s["id"]: s for s in existing_series}

    # Series and declared VMRs, the same set ScheduleStore.next_free_vmr_alias counts.
    taken_aliases = db.schedule.taken_vmr_aliases()
    pending = []
    parsed = []
    rows_report = []
    unresolved_sites = []
    all_valid = True

    for i, row in enumerate(raw_rows, start=1):
        skip = _skip_reason(row, include_proposed)
        if skip:
            rows_report.append({
                "row": i, "status": "skipped",
                "name": _clean(row.get(COURSE_NAME)),
                "time_status": _clean(row.get("Time Status")),
                "errors": [], "detail": skip})
            continue

        errors, data, unresolved = _validate_row(i, row, known_rooms, site_map)
        for site in unresolved:
            if site not in unresolved_sites:
                unresolved_sites.append(site)

        if errors:
            all_valid = False
            rows_report.append({"row": i, "status": "invalid",
                                "name": _clean(row.get(COURSE_NAME)),
                                "errors": errors})
            continue

        if unresolved:
            # Sites with no codec: ask for a destination.
            all_valid = False
            rows_report.append({
                "row": i, "status": "needs_site", "name": data["name"],
                "time_status": data["time_status"],
                "days_of_week": data["days_of_week"],
                "unresolved_sites": unresolved,
                "errors": [f"No codec matches {', '.join(repr(s) for s in unresolved)}. "
                           f"Give each one a SIP URI or Zoom meeting."]})
            continue

        # Re-import updates the course's series in place.
        existing_id = db.schedule.get_imported_series_id(data["course_key"])
        existing = by_id.get(existing_id)
        if existing:
            data["series_id"] = existing["id"]
            data["vmr_alias"] = str(existing["vmr_alias"])
        else:
            data["series_id"] = None
            data["vmr_alias"] = _allocate_alias(taken_aliases)
            taken_aliases.add(data["vmr_alias"])

        # Site changes are part of this import's review. An unchanged site
        # list preserves an operator's explicit outside-participant choice.
        previous_outside = bool(existing["outside_participant_expected"]) if existing else None
        sites_changed = (not existing or json.loads(existing["external_sites"] or "[]")
                         != data["external_sites"])
        data["outside_participant_expected"] = (bool(data["external_sites"])
                                                if sites_changed else previous_outside)

        conflict = find_conflict(
            existing_series + pending, data["series_id"], data["vmr_alias"],
            data["start_time"], data["end_time"], data["days_of_week"],
            data["start_date"], data["end_date"], data["participants"],
            destination_keys=None)
        if conflict:
            all_valid = False
            rows_report.append({"row": i, "status": "would_conflict",
                                "name": data["name"],
                                "time_status": data["time_status"],
                                "errors": [conflict]})
            continue

        rows_report.append({
            "row": i,
            "status": "would_update" if data["series_id"] else "would_create",
            "name": data["name"], "vmr_alias": data["vmr_alias"],
            "time_status": data["time_status"],
            "start_time": data["start_time"], "end_time": data["end_time"],
            "start_date": data["start_date"], "end_date": data["end_date"],
            "days_of_week": data["days_of_week"],
            "days_from_name": data["days_from_name"],
            "participants": data["participants"],
            "external_sites": data["external_sites"],
            "outside_participant_expected": data["outside_participant_expected"],
            "previous_outside_participant_expected": previous_outside,
            "teacher": data["teacher"], "department": data["department"],
            "comments": data["comments"],
            "errors": []})
        parsed.append(data)
        pending.append({
            "id": data["series_id"], "name": data["name"],
            "vmr_alias": data["vmr_alias"],
            "start_time": data["start_time"], "end_time": data["end_time"],
            "days_of_week": data["days_of_week"],
            "start_date": data["start_date"], "end_date": data["end_date"],
            "participants": json.dumps(data["participants"]),
        })

    if not parsed and all_valid:
        all_valid = False
        rows_report.append({"row": 0, "status": "invalid", "name": "",
                            "errors": ["Every row in this export was skipped "
                                       "— nothing here is an active "
                                       "Interactive Video course with a time "
                                       "you have chosen to import."]})

    return rows_report, all_valid, parsed, unresolved_sites, None


def dry_run(db, config, csv_text, include_proposed=True):
    """Per-row report, writing nothing. `valid` is True only when every
    non-skipped row would create or update cleanly."""
    rows, valid, _parsed, unresolved, file_error = _validate_file(
        db, config, csv_text, include_proposed)
    if file_error:
        return {"rows": [], "valid": False, "file_error": file_error,
                "unresolved_sites": []}
    return {"rows": rows, "valid": valid, "unresolved_sites": unresolved}


def commit_import(db, config, csv_text, include_proposed=True, log_fn=None,
                  pexip_client=None, alert_fn=None, trigger_materialize=None,
                  today=None):
    """Re-validate from scratch and, only if everything is still clean,
    write every row: new courses inserted, courses seen in a previous import
    updated in place on the VMR they already have."""
    with db.transaction():
        rows, valid, parsed, unresolved, file_error = _validate_file(
            db, config, csv_text, include_proposed)
        if file_error:
            return {"rows": [], "valid": False, "file_error": file_error,
                    "unresolved_sites": []}
        if not valid:
            return {"rows": rows, "valid": False, "unresolved_sites": unresolved}

        from .timeutil import local_today
        today = today or local_today(config.timezone)

        created_ids = []
        updated_ids = []
        for data in parsed:
            participants = json.dumps(data["participants"])
            external = json.dumps(data["external_sites"]) if data["external_sites"] else None
            if data["series_id"]:
                db.schedule.update_series(
                    data["series_id"], data["name"], data["vmr_alias"],
                    data["start_time"], data["end_time"], data["days_of_week"],
                    data["start_date"], data["end_date"], participants, today,
                    external_sites=external,
                    outside_participant_expected=data["outside_participant_expected"])
                series_id = data["series_id"]
                updated_ids.append(series_id)
            else:
                series_id = db.schedule.insert_series(
                    data["name"], data["vmr_alias"], data["start_time"],
                    data["end_time"], data["days_of_week"], data["start_date"],
                    data["end_date"], participants, external_sites=external)
                created_ids.append(series_id)
            db.schedule.record_imported_course(data["course_key"], data["vmr_alias"], series_id)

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

    return {"rows": rows, "valid": True, "unresolved_sites": [],
            "warnings": warnings,
            "created_series_ids": created_ids,
            "updated_series_ids": updated_ids}


def save_site_destination(db, site, destination, kind=None):
    """Save what to dial for a site the export names but no codec is.

    `destination` may name a registered external room, which wins (stored
    as its dial string, kind external) unless `kind` is `vmr`; otherwise it
    is a codec name or a dial string. The saved string is a copy: editing
    the registry room later does not update it.
    """
    site = _clean(site)
    destination = _clean(destination)
    if not site:
        raise SiteResolutionError("A site name is required.")
    if not destination:
        raise SiteResolutionError("A destination is required.")
    room = None if kind == KIND_VMR else db.schedule.get_external_destination_by_name(
        destination)
    if room is not None:
        destination = room["destination"]
        kind = KIND_EXTERNAL
    if len(destination) > 255:
        raise SiteResolutionError("That destination is too long.")
    kind = kind or classify(destination)
    if kind not in (KIND_VMR, KIND_EXTERNAL):
        raise SiteResolutionError(f"Unknown destination kind {kind!r}.")
    db.schedule.set_site_destination(site_map_key(site), destination, kind)
    return {"site": site_map_key(site), "destination": destination, "kind": kind}
