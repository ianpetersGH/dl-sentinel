"""The reviewed exact-name map: which source names mean which district.

Matching is exact and case-sensitive after collapsing runs of whitespace.
Near misses are review hints only.
"""

import re

from .profile import PROFILE

DISTRICT_NAMES = PROFILE["district_names"]
MULTI_DISTRICT_NAMES = PROFILE["multi_district_names"]
UNCOVERED = tuple(PROFILE["uncovered"])

# Words too common to make a near miss.
_STOP_WORDS = {"csd", "sd", "central", "school", "schools", "district",
               "regional", "boces", "the", "of", "and", "ctr", "center",
               "valley", "county", "technical", "academy", "union", "free",
               "ufsd", "city", "north", "south", "east", "west", "elementary",
               "high", "middle", "jr", "sr", "occupational", "area", "su",
               "-", "&"}


def normalize(name):
    """Runs of whitespace collapsed, ends trimmed. Case is kept."""
    return re.sub(r"\s+", " ", name or "").strip()


def build_lookup(overrides=None):
    """{exact source name: [districts]}. `overrides` ({district: [names]},
    the config's closings.names) replaces the built-in names of the
    districts it lists."""
    table = {d: list(n) for d, n in DISTRICT_NAMES.items()}
    for district, names in (overrides or {}).items():
        table[district] = list(names)
    lookup = {}
    for district, names in table.items():
        for name in names:
            lookup.setdefault(normalize(name), []).append(district)
    for name, districts in MULTI_DISTRICT_NAMES.items():
        for district in districts:
            lookup.setdefault(normalize(name), [])
            if district not in lookup[normalize(name)]:
                lookup[normalize(name)].append(district)
    return lookup


def mapped_names(overrides=None):
    """Every exact name we expect a source directory to list."""
    return sorted(build_lookup(overrides))


def _words(text):
    return {w for w in re.split(r"[^a-z0-9]+", (text or "").lower())
            if w and w not in _STOP_WORDS and len(w) > 2}


def match(raw_name, lookup, districts=()):
    """(districts, match_kind) for one source name. match_kind is "exact",
    "near_miss" (a significant word shared with one of `districts`; review
    only, never a verdict) or "none"."""
    found = lookup.get(normalize(raw_name))
    if found:
        return list(found), "exact"
    words = _words(raw_name)
    for district in districts:
        if words & _words(district):
            return [], "near_miss"
    return [], "none"
