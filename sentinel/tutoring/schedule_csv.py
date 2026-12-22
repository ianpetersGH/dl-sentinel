"""The tutoring schedule CSV: parse, validate, resolve times.

Pure. `parse_schedule` returns the sessions, the errors that make the file
unimportable, and warnings; the dry run and the commit both call it. Shape:

    10/5/2026,TO,pending,Monday,Tuesday,Wednesday,Thursday,Friday,Total
    Course Title:,Math,,6:00-7:15,,8:45-10:00,8:45-10:00,,3.75
    Virtual Tutor:,A. Tutor,,,,,,,
    Virtual Tutor Email:,atutor@example.org,,,,,,,
    Zoom Link:,https://zoom.us/j/1234567890,,,,,,,
    District:,Northside,,,,,,,

* A header row opens a week (column A a Monday); day columns are found by
  name. ``TO,<date>`` makes it a date range whose blocks repeat weekly, never
  reaching back before the week of `today`.
* A ``Days Off:`` row lists dates or ranges on which no session is created.
* Course blocks: `Course Title:` with time ranges in the day columns, then
  detail rows in any order. A missing `District:` is only a warning. A day
  cell may hold several ranges.

AM/PM rule: with no meridiem written, a start hour of 7-11 is AM and 12 or
1-6 is PM; an explicit am/pm wins, 13-23 is 24-hour, and the end takes the
meridiem that puts it after the start. A Total mismatch is a warning. Errors
name their 1-based row; a file with errors imports nothing.
"""

import csv
import io
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday")
_DAY_LOOKUP = {}
for _offset, _name in enumerate(DAY_NAMES):
    _DAY_LOOKUP[_name.lower()] = _offset
    _DAY_LOOKUP[_name[:3].lower()] = _offset

# Row labels, matched case-insensitively with the trailing colon optional.
LABEL_COURSE = "course title"
LABEL_TUTOR = "virtual tutor"
LABEL_EMAIL = "virtual tutor email"
LABEL_LINK = "zoom link"
LABEL_DISTRICT = "district"
LABEL_DAYS_OFF = "days off"
_DETAIL_LABELS = {LABEL_TUTOR: "tutor_name", LABEL_EMAIL: "tutor_email",
                  LABEL_LINK: "zoom_link", LABEL_DISTRICT: "district",
                  "school district": "district"}

# A Total off by more than this many hours is reported.
TOTAL_TOLERANCE_HOURS = 0.01

# Zoom meeting IDs are 9 to 11 digits (personal meeting IDs are 10).
MEETING_ID_RE = re.compile(r"^\d{9,11}$")

# One "start-end" range. Each side is H, H:MM, with an optional am/pm
# ("a", "p", "am", "pm", "a.m."). The dash may be -, en or em dash, or "to".
# The lookahead stops the "a" of a following "and" being read as AM.
_TIME = r"(\d{1,2})(?::(\d{2}))?\s*(?:(a\.?m\.?|p\.?m\.?|a|p)(?![a-z]))?"
_RANGE_RE = re.compile(_TIME + r"\s*(?:-|–|—|to)\s*" + _TIME,
                       re.IGNORECASE)
# What may sit between two ranges in one cell.
_RANGE_GAP_RE = re.compile(r"^[\s,;/&]*(?:and)?[\s,;/&]*$", re.IGNORECASE)

# How a session's meridiem was decided — shown in the dry run.
RULE_AM = "am_rule"          # start hour 7-11, no am/pm written
RULE_PM = "pm_rule"          # start hour 12 or 1-6, no am/pm written
RULE_EXPLICIT = "explicit"   # am/pm written on the start, or taken from the end
RULE_24H = "24h"             # hour 13-23 written as 24-hour time


class TimeRangeError(ValueError):
    pass


class MeetingLinkError(ValueError):
    pass


@dataclass
class ParsedSession:
    """One tutoring session as the file describes it, times resolved."""
    week_start: str      # the header's Monday, YYYY-MM-DD
    date: str            # YYYY-MM-DD
    day: str             # "Monday"
    start_time: str      # local 24-hour HH:MM
    end_time: str
    course: str
    district: str        # the student's school district; "" when not given
    tutor_name: str
    tutor_email: str
    meeting_id: str
    row: int             # the course row it came from
    source: str          # the range as written, e.g. "6:00-7:15"
    rule: str            # RULE_* — how AM/PM was decided

    def key(self):
        """The identity a re-import matches on to keep observations."""
        return (self.date, self.start_time, self.end_time, self.course,
                self.meeting_id)

    def as_dict(self):
        return asdict(self)


@dataclass
class ParseResult:
    sessions: list
    errors: list           # [{"row": n, "message": "..."}]
    warnings: list         # same shape; row may be None for file-wide notes
    weeks: list            # sorted week_start strings present in the file
    courses: list          # one summary per course block

    @property
    def valid(self):
        return not self.errors and bool(self.sessions)


# -- meeting links -----------------------------------------------------------

def parse_meeting_id(text):
    """A Zoom join link (any subdomain, /j/, /s/, web-client or confno form)
    or a bare meeting ID with optional spaces or dashes, as the bare
    numeric ID. A passcode is discarded. A ``zoom.us/my/<name>`` link has no
    number and raises MeetingLinkError, as does anything unreadable.
    """
    if not isinstance(text, str) or not text.strip():
        raise MeetingLinkError("no Zoom link given")
    value = text.strip()

    bare = re.sub(r"[\s\-]", "", value)
    if bare.isdigit():
        if MEETING_ID_RE.match(bare):
            return bare
        raise MeetingLinkError(
            f"{value!r} is not a Zoom meeting ID (expected 9 to 11 digits)")

    candidate = value if "://" in value else "https://" + value
    parts = urlsplit(candidate)
    host = (parts.hostname or "").lower()
    if not (host == "zoom.us" or host.endswith(".zoom.us")):
        raise MeetingLinkError(f"{value!r} is not a zoom.us link")

    segments = [s for s in parts.path.split("/") if s]
    found = None
    if len(segments) >= 2 and segments[0].lower() in ("j", "s", "w"):
        found = segments[1]
    elif len(segments) >= 3 and segments[0].lower() == "wc" \
            and segments[1].lower() == "join":
        found = segments[2]                       # /wc/join/<id>
    elif len(segments) >= 2 and segments[0].lower() == "wc":
        found = segments[1]                       # /wc/<id>/join
    elif segments and segments[0].lower() == "my":
        raise MeetingLinkError(
            f"{value!r} is a personal link name, not a meeting ID; paste the "
            "link with the number in it (zoom.us/j/...)")
    if found is None:
        confno = parse_qs(parts.query).get("confno")
        if confno:
            found = confno[0]
    if found is None:
        raise MeetingLinkError(f"{value!r} has no meeting ID in it")
    found = re.sub(r"[\s\-]", "", found)
    if not MEETING_ID_RE.match(found):
        raise MeetingLinkError(
            f"{value!r}: {found!r} is not a Zoom meeting ID "
            "(expected 9 to 11 digits)")
    return found


# -- times -------------------------------------------------------------------

def _meridiem(token):
    if not token:
        return None
    return "pm" if token.strip().lower().startswith("p") else "am"


def _to_24h(hour, meridiem):
    """12-hour clock + meridiem -> hour 0-23."""
    if meridiem == "am":
        return 0 if hour == 12 else hour
    return 12 if hour == 12 else hour + 12


def _check_minutes(minutes, text):
    if minutes is not None and not 0 <= int(minutes) <= 59:
        raise TimeRangeError(f"{text!r}: minutes must be 00-59")
    return int(minutes or 0)


def _resolve_range(sh, sm, s_mer, eh, em, e_mer, text):
    """One written range -> (start_minutes, end_minutes, rule). The rule is
    the module docstring's; this is the only place it is applied."""
    sh, eh = int(sh), int(eh)
    sm, em = _check_minutes(sm, text), _check_minutes(em, text)
    s_mer, e_mer = _meridiem(s_mer), _meridiem(e_mer)
    for hour, mer in ((sh, s_mer), (eh, e_mer)):
        if hour == 0 or hour > 23:
            raise TimeRangeError(f"{text!r}: hour {hour} is not a clock hour")
        if hour > 12 and mer:
            raise TimeRangeError(
                f"{text!r}: {hour} is a 24-hour time and cannot also be am/pm")

    # The start.
    if sh > 12:
        start, rule = sh * 60 + sm, RULE_24H
    elif s_mer:
        start, rule = _to_24h(sh, s_mer) * 60 + sm, RULE_EXPLICIT
    elif e_mer and eh <= 12:
        # Only the end is marked: the start shares its meridiem if that
        # puts it first ("6:30-7:30am"), else takes the other ("11-1pm").
        end_guess = _to_24h(eh, e_mer) * 60 + em
        same = _to_24h(sh, e_mer) * 60 + sm
        other = _to_24h(sh, "pm" if e_mer == "am" else "am") * 60 + sm
        start = same if same < end_guess else other
        rule = RULE_EXPLICIT
    elif 7 <= sh <= 11:
        start, rule = sh * 60 + sm, RULE_AM
    else:                                    # 12, or 1-6
        start, rule = _to_24h(sh, "pm") * 60 + sm, RULE_PM

    # The end: as written, or the first reading that comes after the start.
    if eh > 12:
        end = eh * 60 + em
    elif e_mer:
        end = _to_24h(eh, e_mer) * 60 + em
    else:
        readings = sorted(_to_24h(eh, m) * 60 + em for m in ("am", "pm"))
        end = next((r for r in readings if r > start), readings[-1])
    if end <= start:
        raise TimeRangeError(
            f"{text!r}: ends at {_hhmm(end)}, not after its start "
            f"{_hhmm(start)}")
    return start, end, rule


def _hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_time_ranges(cell):
    """Every range in one day cell -> [(start_min, end_min, rule, text)].
    Anything in the cell that is not a range or a separator is an error."""
    text = (cell or "").strip()
    if not text:
        return []
    out = []
    pos = 0
    for match in _RANGE_RE.finditer(text):
        gap = text[pos:match.start()]
        if not _RANGE_GAP_RE.match(gap):
            raise TimeRangeError(f"can't read {gap.strip()!r} in {text!r}")
        written = match.group(0).strip()
        start, end, rule = _resolve_range(*match.groups(), written)
        out.append((start, end, rule, written))
        pos = match.end()
    if not out or not _RANGE_GAP_RE.match(text[pos:]):
        raise TimeRangeError(
            f"can't read {text!r} as time ranges (expected e.g. 3:05-3:30)")
    return out


# -- the file ----------------------------------------------------------------

def _label(cell):
    return (cell or "").strip().rstrip(":").strip().lower()


def _parse_week_date(cell):
    """A header or Days Off cell as a date, or None if it is not one."""
    value = (cell or "").strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y", "%m-%d-%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _range_end(row, days):
    """The date after a `TO` cell in a header row, or None: what makes the
    header a date range rather than one week. `TO,pending` gives None."""
    first_day = min(days)
    for index in range(1, first_day - 1):
        if row[index].strip().lower() == "to":
            return _parse_week_date(row[index + 1])
    return None


def _days_off(cells):
    """A Days Off row's cells -> (set of dates, [cells it could not read]).
    A cell is one date, or two joined by `to` or a dash."""
    found, bad = set(), []
    for cell in cells:
        text = cell.strip()
        if not text:
            continue
        one = _parse_week_date(text)
        if one is not None:
            found.add(one)
            continue
        parts = re.split(r"\s+to\s+|\s*[–—]\s*|(?<=\d)\s*-\s*(?=\d{1,2}/)",
                         text, flags=re.IGNORECASE)
        ends = [_parse_week_date(p) for p in parts]
        if len(ends) != 2 or None in ends or ends[1] < ends[0]:
            bad.append(text)
            continue
        day = ends[0]
        while day <= ends[1]:
            found.add(day)
            day += timedelta(days=1)
    return found, bad


def _header_columns(row):
    """{column index: day offset} and the Total column, if this row is a
    header: a date in column A and at least one weekday name after it."""
    days = {}
    total = None
    for index, cell in enumerate(row[1:], start=1):
        name = (cell or "").strip().lower()
        if name in _DAY_LOOKUP:
            days[index] = _DAY_LOOKUP[name]
        elif name == "total":
            total = index
    return days, total


def _cell(row, index):
    return row[index] if index is not None and index < len(row) else ""


class _Block:
    """One course block as it is read, before it is turned into sessions."""

    def __init__(self, row_num, course, week):
        self.row = row_num
        self.course = course
        self.week = week             # the _Week it sits under
        self.ranges = []             # (day offset, start, end, rule, text)
        self.total_cell = ""
        self.tutor_name = None
        self.tutor_email = None
        self.zoom_link = None
        self.link_row = None
        self.district = None


class _Week:
    """A header row: one week (`last` None), or the date range `first` to
    `last` whose blocks repeat weekly."""

    def __init__(self, row_num, first, days, total_col, last=None):
        self.row = row_num
        self.first = first
        self.last = last
        self.days = days
        self.total_col = total_col


def parse_schedule(text, today=None):
    """Parse a whole file. Never raises for bad content; everything wrong
    with the file comes back in `errors` with its row number. `today`, when
    given, is the date before whose week no date range is expanded."""
    errors, warnings = [], []

    def error(row, message):
        errors.append({"row": row, "message": f"Row {row}: {message}"
                       if row else message})

    def warn(row, message):
        warnings.append({"row": row, "message": f"Row {row}: {message}"
                         if row else message})

    if not isinstance(text, str):
        text = ""
    if text.startswith("﻿"):
        text = text[1:]
    rows = list(csv.reader(io.StringIO(text, newline="")))

    week = None
    block = None
    blocks = []
    weeks_seen = set()
    headers_seen = False
    days_off = set()

    def close(current):
        if current is not None:
            blocks.append(current)

    for row_num, raw in enumerate(rows, start=1):
        row = [(c or "").strip() for c in raw]
        if not any(row):
            continue                                  # blank row
        first = row[0]

        days, total_col = _header_columns(row)
        start = _parse_week_date(first)
        if start is not None and days:
            close(block)
            block = None
            headers_seen = True
            if 1 in days:
                # Column B holds every course's name; a day there would
                # read course names as times.
                error(row_num, f"{row[1]} is in column B, which holds the "
                               "course name; day columns must come after it")
                week = None
                continue
            last = _range_end(row, days)
            if last is not None:
                if last < start:
                    error(row_num, f"the range {first} TO {last:%m/%d/%Y} "
                                   "ends before it starts")
                    week = None
                    continue
                week = _Week(row_num, start, days, total_col, last)
                continue
            if start.weekday() != 0:
                error(row_num, f"the week-of date {first} is a "
                               f"{DAY_NAMES[start.weekday()]}, not a Monday")
                week = None
                continue
            week = _Week(row_num, start, days, total_col)
            weeks_seen.add(start.isoformat())
            continue

        label = _label(first)
        if label == LABEL_DAYS_OFF:
            found, bad = _days_off(row[1:])
            days_off |= found
            for cell in bad:
                error(row_num, f"Days Off: can't read {cell!r} as a date or "
                               "a range (e.g. 12/21/2026-1/1/2027)")
            continue
        if label == LABEL_COURSE:
            close(block)
            block = None
            if week is None:
                error(row_num, "a course comes before any week header row "
                               "(the row with the week-of date and the day "
                               "names)")
                continue
            course = row[1] if len(row) > 1 else ""
            if not course:
                error(row_num, "Course Title has no course name in column B")
                continue
            block = _Block(row_num, course, week)
            block.total_cell = _cell(row, week.total_col)
            for index, offset in sorted(week.days.items()):
                try:
                    found = parse_time_ranges(_cell(row, index))
                except TimeRangeError as e:
                    error(row_num, f"{DAY_NAMES[offset]}: {e}")
                    continue
                for start, end, rule, written in found:
                    block.ranges.append((offset, start, end, rule, written))
            continue

        if label in _DETAIL_LABELS:
            field = _DETAIL_LABELS[label]
            if block is None:
                error(row_num, f"{first} is not inside a course block "
                               "(it must follow a Course Title row)")
                continue
            if getattr(block, field) is not None:
                error(row_num, f"{first} appears twice for "
                               f"{block.course!r}")
                continue
            setattr(block, field, row[1] if len(row) > 1 else "")
            if field == "zoom_link":
                block.link_row = row_num
            continue

        if week is None and block is None:
            warn(row_num, f"ignored: {first or 'this row'} comes before the "
                          "first week header row")
        else:
            warn(row_num, f"ignored: unrecognised row label {first!r}")
    close(block)

    if not headers_seen and not errors:
        error(None, "No week header row found: expected a row like "
                    "\"10/5/2026,TO,pending,Monday,...,Friday,Total\".")

    sessions, courses = [], []
    for b in blocks:
        weeks_seen |= _finish_block(b, sessions, courses, error, warn,
                                    days_off, today)

    # The same session twice (a block pasted twice) imports once.
    unique = {}
    for s in sessions:
        if s.key() in unique:
            first = unique[s.key()]
            note = ""
            if s.district.lower() != first.district.lower():
                # The district is not part of a session's identity, so the
                # second block's district is the one that is lost.
                note = (f" as {first.district or 'no district'}, not "
                        f"{s.district or 'no district'}")
            warn(s.row, f"{s.course} {s.date} {s.start_time}-{s.end_time} "
                        f"duplicates row {first.row}; imported once{note}")
            continue
        unique[s.key()] = s
    sessions = sorted(unique.values(),
                      key=lambda s: (s.date, s.start_time, s.course))

    if not sessions and not errors:
        error(None, "The file describes no sessions.")

    return ParseResult(sessions=sessions, errors=errors, warnings=warnings,
                       weeks=sorted(weeks_seen), courses=courses)


def _block_days(week, today):
    """The weeks a block's header spans, each as (monday, first, last): the
    days of it the block's sessions may fall on. A single week is itself,
    whatever `today` is; a range starts no earlier than today's week."""
    if week.last is None:
        first, last = week.first, week.first + timedelta(days=6)
    else:
        first, last = week.first, week.last
        if today is not None:
            first = max(first, today - timedelta(days=today.weekday()))
    monday = first - timedelta(days=first.weekday())
    spans = []
    while monday <= last:
        spans.append((monday, max(first, monday),
                      min(last, monday + timedelta(days=6))))
        monday += timedelta(days=7)
    return spans


def _finish_block(b, sessions, courses, error, warn, days_off=(), today=None):
    """Validate one finished course block and expand it into sessions, one
    week of them per week its header spans. Returns the weeks spanned."""
    meeting_id = None
    if b.zoom_link is None or not b.zoom_link.strip():
        error(b.row, f"{b.course!r} has no Zoom Link row (or it is empty)")
    else:
        try:
            meeting_id = parse_meeting_id(b.zoom_link)
        except MeetingLinkError as e:
            error(b.link_row, f"Zoom Link for {b.course!r}: {e}")
    if not (b.tutor_name or "").strip():
        warn(b.row, f"{b.course!r} has no Virtual Tutor name")
    if not (b.tutor_email or "").strip():
        warn(b.row, f"{b.course!r} has no Virtual Tutor Email")
    if not (b.district or "").strip():
        warn(b.row, f"{b.course!r} has no District")

    minutes = sum(end - start for _o, start, end, _r, _t in b.ranges)
    total_hours = None
    if b.total_cell:
        try:
            total_hours = float(b.total_cell)
        except ValueError:
            warn(b.row, f"Total {b.total_cell!r} for {b.course!r} is not a "
                        "number; not checked")
    if total_hours is not None and \
            abs(minutes / 60 - total_hours) > TOTAL_TOLERANCE_HOURS:
        warn(b.row, f"{b.course!r}: the day cells add up to "
                    f"{minutes / 60:.2f} h but Total says {total_hours:g} h")
    if not b.ranges:
        warn(b.row, f"{b.course!r} has no session times this week")

    spans = _block_days(b.week, today)
    if b.week.last is not None and not spans:
        warn(b.row, f"{b.course!r} ends {b.week.last:%m/%d/%Y}, before this "
                    "week; nothing imported for it")
    made = []
    for monday, first, last in spans:
        for offset, start, end, rule, written in b.ranges:
            day = monday + timedelta(days=offset)
            if first <= day <= last and day not in days_off:
                made.append(ParsedSession(
                    week_start=monday.isoformat(), date=day.isoformat(),
                    day=DAY_NAMES[offset], start_time=_hhmm(start),
                    end_time=_hhmm(end), course=b.course,
                    district=(b.district or "").strip(), tutor_name=(b.tutor_name or "").strip(),
                    tutor_email=(b.tutor_email or "").strip(),
                    meeting_id=meeting_id, row=b.row, source=written,
                    rule=rule))

    summary = {
        "row": b.row, "week_start": (spans[0][0] if spans else
                                     b.week.first - timedelta(
                                         days=b.week.first.weekday())
                                     ).isoformat(),
        "course": b.course,
        "district": (b.district or "").strip(), "tutor_name": b.tutor_name or "", "meeting_id": meeting_id,
        "sessions": len(made), "scheduled_hours": round(minutes / 60, 2),
        "total_hours": total_hours,
        "first_date": made[0].date if made else None,
        "last_date": made[-1].date if made else None,
        # The block's week as resolved: what to read back to check the
        # AM/PM calls when the session list itself is left out (summary).
        "pattern": [{"day": DAY_NAMES[offset], "start_time": _hhmm(start),
                     "end_time": _hhmm(end), "source": written, "rule": rule}
                    for offset, start, end, rule, written in b.ranges],
    }
    if b.week.last is not None:
        summary["from"] = b.week.first.isoformat()
        summary["to"] = b.week.last.isoformat()
    courses.append(summary)
    if meeting_id is not None:
        sessions.extend(made)
    return {monday.isoformat() for monday, _f, _l in spans}


def week_start_of(value):
    """Any YYYY-MM-DD (or date) -> the Monday of its week, as YYYY-MM-DD."""
    if isinstance(value, str):
        value = date.fromisoformat(value)
    return (value - timedelta(days=value.weekday())).isoformat()
