"""Release version strings ("2.12.0") as comparable tuples."""

import re

_VERSION_RE = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)\s*$")


def parse(text):
    """`"2.12.0"` -> (2, 12, 0); anything else raises ValueError."""
    match = _VERSION_RE.match(str(text or ""))
    if not match:
        raise ValueError(f"not a release version: {text!r}")
    return tuple(int(part) for part in match.groups())


def newer(a, b):
    """True when version `a` is later than version `b`."""
    return parse(a) > parse(b)
