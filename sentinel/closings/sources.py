"""The sources the closings watcher reads, and how often.

Valley News and Metro TV are the decision sources; Metro TV shares Valley News North's
database, so agreement between them is not independent confirmation. NWS is
weather context only. A ParentSquare popup is confirmation only, never a
verdict on its own.
"""

from dataclasses import dataclass

from .profile import PROFILE

# Every request names us generically; no personal contact details.
USER_AGENT = "DLSentinel-closings/2.10 (+school closings watcher)"

NORMAL = "normal"            # poll_interval_sec, morning_interval_sec 05:00-08:15
PARENTSQUARE = "parentsquare"  # parentsquare_interval_sec

KIND_DECISION = "decision"
KIND_CONTEXT = "context"
KIND_CONFIRM = "confirmation"

# Minimum seconds between two requests to one host (The news feed's robots.txt
# says 1; ParentSquare Smart Sites say 5, one request per site per pass).
HOST_SPACING_SEC = 1.0


@dataclass(frozen=True)
class Source:
    id: str
    url: str
    parser: str               # a key of parse.PARSERS
    cadence: str = NORMAL
    kind: str = KIND_DECISION
    label: str = ""
    county: str = ""          # Metro TV: the county page, for the directory check
    district: str = ""        # ParentSquare: the district the site belongs to


SOURCES = tuple(Source(**item) for item in PROFILE["sources"])
BY_ID = {s.id: s for s in SOURCES}
if len(BY_ID) != len(SOURCES) or any(not s.url.startswith("https://") for s in SOURCES):
    raise ValueError("Closings sources require unique IDs and HTTPS URLs")
TV_LISTING_EXPECTED = PROFILE["tv_listing_expected"]
