"""Field checks shared by the JSON API, the schedule importers and tutoring.

Each check takes a value already pulled from a request body or a CSV cell and
returns its normal form, or raises ValueError carrying the operator-facing
message. The web layer turns that into a 400; an importer into a
`row N: ...` error through `cell`.
"""

from datetime import date, datetime

MIN_PIN_LEN = 4
MAX_PIN_LEN = 20


DATE_FORMAT = "%Y-%m-%d"
TIME_FORMAT = "%H:%M"

# A CSV yes/no cell; blank takes the caller's default.
TRUE_WORDS = frozenset({"yes", "y", "true", "t", "1", "on"})
FALSE_WORDS = frozenset({"no", "n", "false", "f", "0", "off"})

# A days_of_week cell's wording: a CSV cell is never a list.
DAYS_CELL_MESSAGE = ("days_of_week must be 0 (Mon) to 6 (Sun), "
                     "comma-separated.")


def to_date(text) -> date:
    """A 'YYYY-MM-DD' string as a date; ValueError (or TypeError) if not one."""
    return datetime.strptime(text, DATE_FORMAT).date()


def parse_date(text, key="date"):
    """A real calendar date, normalised to 'YYYY-MM-DD'."""
    try:
        return to_date(text).isoformat()
    except (TypeError, ValueError):
        raise ValueError(
            f"{key} must be a real date in YYYY-MM-DD form.") from None


def parse_time(text, key):
    """A 24-hour time, normalised to 'HH:MM'."""
    try:
        return datetime.strptime(text, TIME_FORMAT).strftime(TIME_FORMAT)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a time in HH:MM form.") from None


def bounded(text, key, max_len):
    """`text` unchanged, or ValueError when it is longer than `max_len`."""
    if len(text) > max_len:
        raise ValueError(f"{key} is too long (max {max_len} characters).")
    return text


def parse_days(value, key="days_of_week"):
    """'0,1,4' or [0, 1, 4] as a sorted, de-duplicated '0,1,4' (0 is Monday)."""
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, list):
        parts = [str(p).strip() for p in value if str(p).strip()]
    else:
        raise ValueError(f"{key} must be a list or comma-separated string.")
    days = set()
    for part in parts:
        try:
            day = int(part)
        except ValueError:
            raise ValueError(f"{key} contains a non-number: {part!r}") from None
        if not 0 <= day <= 6:
            raise ValueError(f"{key} values must be 0 (Mon) to 6 (Sun).")
        days.add(day)
    if not days:
        raise ValueError("Select at least one day of the week.")
    return ",".join(str(d) for d in sorted(days))


def parse_flag(value, key, default=True):
    """A JSON boolean; None means `default`, anything else not a bool refused."""
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false.")
    return value


def parse_yes_no(text, key, default=True):
    """A CSV yes/no cell; blank means `default`."""
    word = (text or "").strip().lower()
    if not word:
        return default
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise ValueError(f"{key} must be yes or no "
                     f"(blank means {'yes' if default else 'no'}).")


def parse_alias(text, key="alias"):
    """A VMR alias: digits only, since codec remotes dial numbers."""
    if not text.isdigit():
        raise ValueError(f"{key} must be numeric — it is what a room dials "
                         f"from the remote.")
    return text


def parse_pin(value, key="pin"):
    """An optional host PIN: None, '' or blank mean none; otherwise digits."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string of digits.")
    value = value.strip()
    if not value:
        return None
    if not value.isdigit() or not MIN_PIN_LEN <= len(value) <= MAX_PIN_LEN:
        raise ValueError(f"{key} must be {MIN_PIN_LEN}–{MAX_PIN_LEN} digits.")
    return value


def cell(row, key, row_num, errors, parse=None, *, required=True,
         max_len=None, message=None):
    """One CSV cell, stripped and checked by `parse(value, key)`.

    Returns the cell's normal form, or None with a `row N: ...` error
    appended to `errors`. A blank cell is None, and an error when
    `required`. `message` replaces the check's own wording.
    """
    value = (row.get(key) or "").strip()
    if not value:
        if required:
            errors.append(f"row {row_num}: missing required field: {key}")
        return None
    try:
        if max_len is not None:
            bounded(value, key, max_len)
        return parse(value, key) if parse else value
    except ValueError as e:
        errors.append(f"row {row_num}: {message or e}")
        return None


def yes_no_cell(row, key, row_num, errors, default=True):
    """A CSV yes/no cell: blank, or a refused word (with a row error),
    reads as `default`."""
    try:
        return parse_yes_no(row.get(key), key, default)
    except ValueError as e:
        errors.append(f"row {row_num}: {e}")
        return default
