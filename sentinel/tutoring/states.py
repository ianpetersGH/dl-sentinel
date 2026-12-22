"""Tutoring session states and variance codes. Imports nothing, so the MCP
adapter can validate filters against the same tuples."""

STATE_SCHEDULED = "scheduled"
STATE_WAITING = "waiting"
STATE_LIVE = "live"
STATE_COMPLETED = "completed"
STATE_LATE_START = "late_start"
STATE_NOT_STARTED = "not_started"
STATE_UNKNOWN = "unknown"
STATES = (STATE_SCHEDULED, STATE_WAITING, STATE_LIVE, STATE_COMPLETED,
          STATE_LATE_START, STATE_NOT_STARTED, STATE_UNKNOWN)

# Variance flags, in list order; a session can carry several.
VARIANCE_NO_MEETING = "no_meeting"
VARIANCE_LATE_START = "late_start"
VARIANCE_EARLY_END = "early_end"
VARIANCE_SHORT_TOGETHER = "short_together"
VARIANCES = (VARIANCE_NO_MEETING, VARIANCE_LATE_START, VARIANCE_EARLY_END,
             VARIANCE_SHORT_TOGETHER)
# The filter word for "at least one variance", accepted beside the codes.
VARIANCE_ANY = "any"
