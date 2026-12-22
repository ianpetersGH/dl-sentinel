"""Pure parsing: a feed body to entries, and one status string to its
status, scope, timing and the date it applies to. No I/O, no clock.

Parse states for one fetch:
    ok_empty         a healthy feed with nothing listed
    ok_entries       entries read
    unparsed_active  the page says something is active, and nothing parsed
    parse_error      the body is not the shape we expect
    fetch_error      the request failed (set by the watcher)
"""

import html
import json
import re
from datetime import date as date_cls, datetime, timedelta

OK_EMPTY = "ok_empty"
OK_ENTRIES = "ok_entries"
UNPARSED_ACTIVE = "unparsed_active"
PARSE_ERROR = "parse_error"
FETCH_ERROR = "fetch_error"

CLOSED = "closed"
DELAYED = "delayed"
EARLY = "early_dismissal"
REMOTE = "remote"
OTHER = "other"

WOULD_CLOSE = "would_close"
WOULD_DELAY = "would_delay"
WOULD_DISMISS_EARLY = "would_dismiss_early"
REVIEW = "review"
IGNORE = "ignore"
# A decision row whose sightings all disappeared.
WITHDRAWN = "withdrawn"
VERDICTS = (WOULD_CLOSE, WOULD_DELAY, WOULD_DISMISS_EARLY, REVIEW, IGNORE)

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday")
_DAY_ABBR = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3,
             "thurs": 3, "fri": 4, "sat": 5, "sun": 6}
_DAY_RE = (r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
           r"mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)\.?")

PROVISIONAL_WORDS = ("final decision", "decision by", "possible", "possibly",
                     "monitoring", "update by", "updates by", "tbd",
                     "to be determined", "will update", "pending",
                     "potential", "may ")
# A qualifier holding one of these is a closing of only part of the
# district. Anything not harmless is partial anyway; this list only names
# the reason.
PARTIAL_WORDS = ("only", "office", "offices", "administration", "pre-k",
                 "prek", "program", "building", "campus", "elementary",
                 "middle", "high school", "after school", "afterschool",
                 "activities", "evening", "sports")
# The quiet sentence, matched case-insensitively anywhere on the page. A
# fully quiet day says "There are currently no active closings or delays";
# a county with nothing while others have closings says "There are no active
# closings or delays in Central County to report at this time".
QUIET_TV_LISTING = "no active closings or delays"


class ParseError(ValueError):
    pass


# -- feeds ---------------------------------------------------------------

def parse_news_feed(body):
    """The news feed's closings JSON -> (state, [{name, status, expires}]).
    `[]` is a healthy empty feed."""
    try:
        data = json.loads(body.decode("utf-8") if isinstance(body, bytes)
                          else body)
    except (ValueError, UnicodeDecodeError) as e:
        raise ParseError(f"not JSON: {e}") from None
    if not isinstance(data, list):
        raise ParseError("expected a JSON list")
    entries = []
    for group in data:
        if not isinstance(group, dict) or not isinstance(
                group.get("closings", []), list):
            raise ParseError("expected {orgType, closings: [...]} groups")
        for c in group.get("closings") or []:
            if not isinstance(c, dict) or "accountName" not in c:
                raise ParseError("a closing without accountName")
            entries.append({"name": unescape(str(c.get("accountName") or "")),
                            "status": unescape(str(c.get("status") or "")),
                            "expires": c.get("expires")})
    return (OK_ENTRIES if entries else OK_EMPTY), entries


def unescape(text):
    """Entities decoded until stable: Valley News sometimes double-escapes
    ("North &amp;amp; South")."""
    text = text or ""
    for _ in range(4):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def _text(fragment):
    """An HTML fragment's text, entities decoded, whitespace collapsed. A
    <br> becomes ", " so a second line reads as a qualifier."""
    fragment = re.sub(r"<br\s*/?>", ", ", fragment, flags=re.I)
    no_tags = re.sub(r"<[^>]+>", " ", fragment)
    text = re.sub(r"\s+", " ", unescape(no_tags)).strip()
    return re.sub(r"\s*,\s*(,\s*)*", ", ", text).strip(" ,")


def parse_tv_listing(body):
    """A Metro TV county page -> (state, entries, directory).

    On a fully quiet day the page says there are no active closings and
    lists every organisation in the county, one per one-cell row: that list
    is `directory`. On a storm day a county with nothing to report says so
    in other words and lists no organisations. On an active day the list is
    gone and each active item is a two-cell row (name, status), after a
    one-cell date header. `directory` is None when the page lists none (not
    shown, so nothing can be checked against it). A page without the quiet
    sentence and with no two-cell row is `unparsed_active`, never
    `ok_empty`. The page is iso-8859-1.
    """
    text = body.decode("latin-1") if isinstance(body, bytes) else body
    if "<" not in text:
        raise ParseError("not an HTML page")
    quiet = QUIET_TV_LISTING.lower() in _text(text).lower()
    entries = []
    directory = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.I | re.S):
        cells = [_text(c) for c in re.findall(
            r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)]
        cells = [c for c in cells if c]
        if len(cells) == 2:
            entries.append({"name": cells[0], "status": cells[1],
                            "expires": None})
        elif len(cells) == 1 and quiet and len(cells[0]) < 80 \
                and not cells[0].lower().startswith(("there are", "this page")):
            directory.append(cells[0])
    directory = directory or None
    if entries:
        return OK_ENTRIES, entries, directory
    if quiet:
        return OK_EMPTY, [], directory
    return UNPARSED_ACTIVE, [], directory


def parse_nws(body):
    """api.weather.gov active alerts -> (state, [{name, status, ...}]).
    Context only: an NWS entry never makes a verdict."""
    try:
        data = json.loads(body.decode("utf-8") if isinstance(body, bytes)
                          else body)
    except (ValueError, UnicodeDecodeError) as e:
        raise ParseError(f"not JSON: {e}") from None
    if not isinstance(data, dict) or not isinstance(
            data.get("features"), list):
        raise ParseError("expected GeoJSON with features")
    entries = []
    for f in data["features"]:
        p = (f or {}).get("properties") or {}
        event = p.get("event") or "Alert"
        when = " to ".join(x for x in (p.get("onset") or p.get("effective"),
                                       p.get("ends") or p.get("expires")) if x)
        entries.append({"name": str(event),
                        "status": f"{p.get('areaDesc') or ''} | {when}".strip(),
                        "expires": p.get("ends") or p.get("expires")})
    return (OK_ENTRIES if entries else OK_EMPTY), entries


def parse_parentsquare(body):
    """A ParentSquare district site's /api/popup-alerts ->
    (state, [{name, status}]). `name` is the alert title, `status` its text.
    Confirmation only: never a verdict on its own."""
    try:
        data = json.loads(body.decode("utf-8") if isinstance(body, bytes)
                          else body)
    except (ValueError, UnicodeDecodeError) as e:
        raise ParseError(f"not JSON: {e}") from None
    alerts = data.get("alerts") if isinstance(data, dict) else data
    if not isinstance(alerts, list):
        raise ParseError("expected {alerts: [...]}")
    entries = []
    for a in alerts:
        if not isinstance(a, dict):
            continue
        title = _text(str(a.get("title") or a.get("name") or ""))
        message = _text(str(a.get("message") or a.get("body")
                            or a.get("content") or ""))
        entries.append({"name": title[:200] or "(untitled)",
                        "status": message[:500], "expires": None})
    return (OK_ENTRIES if entries else OK_EMPTY), entries


PARSERS = {"news_feed": parse_news_feed, "tv_listing": parse_tv_listing,
           "nws": parse_nws, "parentsquare": parse_parentsquare}


# -- one status string --------------------------------------------------

_LEAD_STATUS = re.compile(
    r"^\s*(closed|closing|delay|delayed|\d+(?:\.\d+)?\s*(?:hr|hour)|"
    r"early dismissal|dismissing early|remote|virtual|cancel)", re.I)


def looks_like_status(text):
    return bool(_LEAD_STATUS.match(text or ""))


def parse_clock(text, early=False):
    """'10a', '10:00', '10:00 AM', '1:30p', 'noon' -> 'HH:MM' or None.
    With no am/pm, an early-dismissal hour 1..6 is afternoon."""
    t = (text or "").strip().lower()
    if t.startswith("noon"):
        return "12:00"
    m = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(a\.?m?\.?|p\.?m?\.?)?(?![\d:])", t)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    suffix = (m.group(3) or "")[:1]
    if hour > 23 or minute > 59:
        return None
    if suffix == "p" and hour < 12:
        hour += 12
    elif suffix == "a" and hour == 12:
        hour = 0
    elif not suffix and early and 1 <= hour <= 6:
        hour += 12
    return f"{hour:02d}:{minute:02d}"


def _hours(text):
    """'2' -> 2.0, '4-1/2' / '4 1/2' / '4½' -> 4.5."""
    half = bool(re.search(r"1/2|½", text))
    whole = re.match(r"\d+(?:\.\d+)?", text).group(0)
    return float(whole) + (0.5 if half else 0.0)


def _weekday(word):
    word = word.lower().rstrip(".")
    if word in WEEKDAYS:
        return WEEKDAYS.index(word)
    return _DAY_ABBR.get(word)


def parse_status(raw_status, harmless=()):
    """One status string -> {status, delay_hours, at_time, scope,
    qualifiers, provisional, weekday, reasons}.

    The pick-list phrase leads; comma-separated qualifiers follow. Any
    qualifier not in `harmless` (case-insensitive) makes the scope
    partial. `weekday` is 0..6 when the text names a day."""
    text = re.sub(r"\s+", " ", raw_status or "").strip()
    parts = [p.strip() for p in text.split(",")]
    lead, qualifiers = parts[0], [q for q in parts[1:] if q]
    low = lead.lower()
    out = {"status": OTHER, "delay_hours": None, "at_time": None,
           "scope": "district", "qualifiers": qualifiers,
           "provisional": False, "weekday": None, "reasons": []}

    # Only the leading phrase names the day: a later note ("concert moved
    # to Thursday") must not move the closing.
    day = re.search(r"\b" + _DAY_RE + r"(?![a-z])", lead, re.I)
    if day:
        out["weekday"] = _weekday(day.group(1))

    rest = ""
    hours = r"(\d+(?:\.\d+)?(?:[- ]1/2|\s*½)?)"
    m = re.match(r"^(?:delayed|delay)\s+" + hours +
                 r"\s*(?:hrs?|hours?)\b\.?(.*)$", low)
    m2 = re.match(r"^" + hours + r"\s*(?:hr|hour)s?\.?\s+delay(?:ed)?\b(.*)$",
                  low)
    m3 = re.match(r"^(?:delayed|delay)\s+(?:opening\s+)?(?:until|till|to)\s+"
                  r"(.+?)$", low)
    m4 = re.match(r"^(?:closing early|early dismissal|dismissing early|"
                  r"early release)\b\s*(?:at\s*)?(.*)$", low)
    m5 = re.match(r"^closed\b(.*)$", low)
    m6 = re.match(r"^(?:remote|virtual)\b(.*)$", low)
    if m or m2:
        g = m or m2
        out["status"] = DELAYED
        out["delay_hours"] = _hours(g.group(1))
        rest = g.group(2)
    elif m3:
        out["status"] = DELAYED
        out["at_time"] = parse_clock(m3.group(1))
        if out["at_time"] is None:
            out["status"] = OTHER
        rest = re.sub(r"^\s*\d{1,2}(?::\d{2})?\s*(?:a\.?m?\.?|p\.?m?\.?)?",
                      "", m3.group(1))
    elif m4:
        out["status"] = EARLY
        out["at_time"] = parse_clock(m4.group(1), early=True)
        rest = re.sub(r"^\s*\d{1,2}(?::\d{2})?\s*(?:a\.?m?\.?|p\.?m?\.?)?",
                      "", m4.group(1))
    elif m5:
        out["status"] = CLOSED
        rest = m5.group(1)
    elif m6:
        out["status"] = REMOTE
        rest = m6.group(1)

    # What follows the phrase: a day name ("on Thursday") is fine; anything
    # else is a qualifier.
    rest = re.sub(r"^\s*(?:on\s+)?(?:" + _DAY_RE + r")?\s*", "", rest,
                  flags=re.I).strip(" .-")
    if rest:
        qualifiers = [rest] + qualifiers
        out["qualifiers"] = qualifiers

    # "Delayed, Will open at 10:00 a.m." / "Delayed, Opening at 10am".
    if out["status"] == OTHER and re.match(r"^(?:delayed|delay)$", low):
        for q in list(qualifiers):
            mo = re.match(r"^(?:will\s+)?open(?:s|ing)?\s+(?:at\s+)?(.+)$",
                          q.strip(), re.I)
            clock = parse_clock(mo.group(1)) if mo else None
            if clock:
                out.update(status=DELAYED, at_time=clock)
                qualifiers.remove(q)
                out["qualifiers"] = qualifiers
                break

    remaining = []
    for q in qualifiers:
        ql = q.lower()
        if out["status"] == CLOSED and re.search(r"\b(remote|virtual)\b", ql):
            out["status"] = REMOTE
            continue
        remaining.append(q)

    harmless_set = {h.strip().lower() for h in harmless}
    partial = [q for q in remaining if q.lower() not in harmless_set]
    if partial:
        out["scope"] = "partial"
        out["reasons"].append("qualifier: " + "; ".join(partial))

    if any(w in text.lower() for w in PROVISIONAL_WORDS):
        out["provisional"] = True
        out["reasons"].append("provisional wording")
    if out["status"] == OTHER:
        out["reasons"].append("status not recognised")
    if out["status"] == DELAYED and out["delay_hours"] is None \
            and out["at_time"] is None:
        out["status"] = OTHER
        out["reasons"].append("delay without a length")
    if out["status"] == EARLY and out["at_time"] is None:
        out["reasons"].append("early dismissal without a time")
    return out


# -- the date a notice applies to ----------------------------------------

def parse_expires(value):
    """The news feed's MM/DD/YYYY `expires` -> date, or None."""
    if not value:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value).strip()[:10], fmt).date()
        except ValueError:
            continue
    return None


def next_school_day(after, is_school_day):
    d = after + timedelta(days=1)
    for _ in range(14):
        if is_school_day(d):
            return d
        d += timedelta(days=1)
    return d


def applies_date(weekday, first_seen_local, is_school_day, early_at=None):
    """(date, basis): the date a notice applies to.

    1. A named weekday: the next date with that weekday, on or after the
       first sighting's date ("named_day").
    2. An early dismissal (`early_at`, "HH:MM") first seen on a school day
       before that time: that day ("early_dismissal_today"). It is posted
       the same day, often after noon.
    3. Else, first seen at or after 12:00 local: the next school day
       ("after_noon_next_school_day").
    4. Else the first sighting's date ("today").
    """
    seen_date = first_seen_local.date()
    if weekday is not None:
        ahead = (weekday - seen_date.weekday()) % 7
        return seen_date + timedelta(days=ahead), "named_day"
    if early_at and is_school_day(seen_date) \
            and first_seen_local.strftime("%H:%M") < early_at:
        return seen_date, "early_dismissal_today"
    if first_seen_local.hour >= 12:
        return next_school_day(seen_date, is_school_day), \
            "after_noon_next_school_day"
    return seen_date, "today"


def verdict_for(parsed, matched, applies, today, expires=None):
    """(verdict, reason) for one sighting.

    Exact match, whole district, not provisional, no date conflict and a
    clear status -> would_close / would_delay / would_dismiss_early.
    Everything else matched -> review. Unmatched -> ignore.
    """
    if not matched:
        return IGNORE, "no exact district match"
    if applies < today:
        return IGNORE, f"applies to {applies.isoformat()}, already past"
    exp = parse_expires(expires)
    if exp is not None and exp < today:
        return IGNORE, f"stale: expired {exp.isoformat()}"
    reasons = list(parsed["reasons"])
    if date_conflict(exp, applies):
        reasons.append(f"date conflict: expires {exp.isoformat()}, "
                       f"read as {applies.isoformat()}")
    if (applies - today).days > 3:
        reasons.append(f"applies {(applies - today).days} days ahead; "
                       "possibly stale")
    if parsed["status"] == EARLY and parsed["at_time"] is None:
        pass  # already in reasons
    if reasons or parsed["scope"] != "district" or parsed["provisional"] \
            or parsed["status"] == OTHER:
        return REVIEW, "; ".join(reasons) or "needs review"
    return {CLOSED: WOULD_CLOSE, REMOTE: WOULD_CLOSE, DELAYED: WOULD_DELAY,
            EARLY: WOULD_DISMISS_EARLY}[parsed["status"]], "clear notice"


def date_conflict(expires, applies):
    """The news feed's `expires` is the closing day or the day after (the
    2026-02-23 storm's entries all expired 02/24). Anything else conflicts."""
    if expires is None:
        return False
    return not (applies <= expires <= applies + timedelta(days=1))


def add_hours(hhmm, hours):
    h, m = (int(x) for x in hhmm.split(":"))
    total = h * 60 + m + int(round(hours * 60))
    total = min(total, 23 * 60 + 59)
    return f"{total // 60:02d}:{total % 60:02d}"


def is_weekday(d):
    return isinstance(d, date_cls) and d.weekday() < 5
