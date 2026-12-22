"""The file form of the schedule: five CSVs plus a metadata file.

Pure (imports nothing from `db`). Two rules are load-bearing: `write_csv` is
byte-stable (pinned dialect, callers sort rows) so diffs show only real
changes, and the fingerprint is a function of the five CSV bodies alone.
"""

import csv
import difflib
import hashlib
import io
import re


CLASSES_FILE = "classes.csv"
NO_SCHOOL_FILE = "no_school_days.csv"
CANCELLATIONS_FILE = "cancellations.csv"
ROOMS_FILE = "rooms.csv"
OUTSIDE_FILE = "outside_destinations.csv"
METADATA_FILE = "EXPORTED_FROM.json"

# Alphabetical by filename; also the order the fingerprint hashes them in.
CSV_FILES = (
    CANCELLATIONS_FILE,
    CLASSES_FILE,
    NO_SCHOOL_FILE,
    OUTSIDE_FILE,
    ROOMS_FILE,
)

# csv_import.TEMPLATE_COLUMNS plus `key`, `paused`, `host_view`, minus `date`:
# a one-off exports with start_date == end_date.
CLASS_COLUMNS = (
    "key",
    "name",
    "vmr_alias",
    "destination",
    "external_mode",
    "start_time",
    "end_time",
    "days_of_week",
    "start_date",
    "end_date",
    "participants",
    "auto_reconnect",
    "paused",
    "host_view",
    "outside_participant_expected",
)
# A blank `district` means every district; last so LEGACY_COLUMNS reads older
# files. A blank `until` is all day; "HH:MM" is a delayed opening (#535).
NO_SCHOOL_COLUMNS = ("date", "reason", "district", "until")
CANCELLATION_COLUMNS = ("class_key", "date", "reason")
ROOM_COLUMNS = (
    "name",
    "alias",
    "pin",
    "host_view",
    "guest_view",
    "managed_by_sentinel",
)
OUTSIDE_COLUMNS = ("name", "destination")

COLUMNS = {
    CANCELLATIONS_FILE: CANCELLATION_COLUMNS,
    CLASSES_FILE: CLASS_COLUMNS,
    NO_SCHOOL_FILE: NO_SCHOOL_COLUMNS,
    OUTSIDE_FILE: OUTSIDE_COLUMNS,
    ROOMS_FILE: ROOM_COLUMNS,
}


# Older headers accepted on read; retired columns are discarded, missing ones blank.
LEGACY_COLUMNS = {
    CLASSES_FILE: (CLASS_COLUMNS[:-1],),
    NO_SCHOOL_FILE: (("date", "reason", "district"), ("date", "reason")),
    ROOMS_FILE: (("name", "alias", "pin", "host_view", "guest_view",
                  "lifecycle", "managed_by_sentinel"),),
}

# Trailing columns a row may leave off, reading as blank (see read_csv).
OPTIONAL_TRAILING = {
    CLASSES_FILE: 1,
    NO_SCHOOL_FILE: 2,
}


def read_schedule_csv(filename, text):
    """read_csv against this file's columns, accepting a legacy header;
    rows always carry every current column."""
    columns = COLUMNS[filename]
    optional = OPTIONAL_TRAILING.get(filename, 0)
    try:
        return read_csv(text, columns, optional)
    except ValueError as current_error:
        for legacy in LEGACY_COLUMNS.get(filename, ()):
            # The same columns stay optional; the dropped ones are blank.
            legacy_optional = max(0, optional - (len(columns) - len(legacy)))
            try:
                rows = read_csv(text, legacy, legacy_optional)
            except ValueError as legacy_error:
                # A matching legacy header with a bad row: that row's error.
                if str(legacy_error).startswith("header"):
                    continue
                raise legacy_error from None
            return [{c: row.get(c, "") for c in columns} for row in rows]
        raise current_error


def class_key(name, taken):
    """A slug for `name` not in `taken` (which is not modified).

    Names are not unique and hand-added rows have no id, so the export mints
    this once and keeps it in `series.source_key`.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    if not slug:
        # Name with no Latin letters or digits.
        slug = "class"
    if slug not in taken:
        return slug
    suffix = 2
    while f"{slug}-{suffix}" in taken:
        suffix += 1
    return f"{slug}-{suffix}"


def write_csv(columns, rows):
    """Header plus `rows` (dicts, in the order given) as byte-stable CSV text.

    A missing key or None is an empty cell; booleans raise TypeError because
    the format spells flags `yes`/`no`.
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(columns)
    for row in rows:
        cells = []
        for column in columns:
            value = row.get(column)
            if isinstance(value, bool):
                raise TypeError(
                    f"{column}: booleans are not accepted; write 'yes'/'no'")
            cells.append("" if value is None else str(value))
        writer.writerow(cells)
    return buf.getvalue()


def read_csv(text, columns, optional_trailing=0):
    """Parse CSV `text` into one dict per row.

    The header must equal `columns` (ValueError names missing and extra
    columns). BOM, blank rows and cell whitespace are stripped; up to
    `optional_trailing` trailing cells may be left off and read as blank.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = [cell.strip() for cell in next(reader)]
    except StopIteration:
        raise ValueError("the file is empty; it needs a header row") from None
    if tuple(header) != tuple(columns):
        missing = [c for c in columns if c not in header]
        extra = [c for c in header if c not in columns]
        problems = []
        if missing:
            problems.append("missing " + ", ".join(missing))
        if extra:
            problems.append("unexpected " + ", ".join(extra))
        if not problems:
            problems.append("columns are out of order")
        raise ValueError("header " + "; ".join(problems))

    rows = []
    # Line numbers match the spreadsheet (header is line 1).
    for line_no, raw in enumerate(reader, start=2):
        cells = [cell.strip() for cell in raw]
        if not any(cells):
            continue
        short = len(columns) - len(cells)
        if 0 < short <= optional_trailing:
            cells += [""] * short
        if len(cells) != len(columns):
            raise ValueError(
                f"row {line_no}: expected {len(columns)} columns, "
                f"found {len(cells)}")
        rows.append(dict(zip(columns, cells, strict=True)))
    return rows


def schedule_fingerprint(files):
    """SHA-256 hex of the five CSV bodies in CSV_FILES order; other keys
    in `files` (EXPORTED_FROM.json) are ignored."""
    digest = hashlib.sha256()
    for filename in CSV_FILES:
        if filename not in files:
            raise KeyError(f"a fingerprint needs {filename}")
        digest.update(files[filename].encode("utf-8"))
    return digest.hexdigest()


def diff_text(live, on_disk):
    """A unified diff, per CSV, of the files against the live schedule
    (EXPORTED_FROM.json excluded, as in the fingerprint)."""
    chunks = []
    for filename in CSV_FILES:
        before = on_disk.get(filename, "")
        after = live.get(filename, "")
        if before == after:
            continue
        chunks.extend(difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"{filename} (your files)",
            tofile=f"{filename} (live server)"))
    return "".join(chunks)
