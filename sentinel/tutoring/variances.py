"""Where a tutoring session's Zoom meeting departed from its schedule.

no_meeting (state not_started; excludes the rest), late_start (delay over
the grace), early_end (ended over the grace early), short_together (over,
with 2+ people for under min_together_pct). `scheduled`, `waiting` and
`unknown` carry no flags. Minutes round towards zero.
"""

from ..timeutil import parse_stored_utc
from .states import (STATE_LIVE, STATE_NOT_STARTED, STATE_SCHEDULED,
                     STATE_UNKNOWN, STATE_WAITING, VARIANCE_EARLY_END,
                     VARIANCE_LATE_START, VARIANCE_NO_MEETING,
                     VARIANCE_SHORT_TOGETHER)

LABELS = {
    VARIANCE_NO_MEETING: "No meeting",
    VARIANCE_LATE_START: "Late start",
    VARIANCE_EARLY_END: "Ended early",
    VARIANCE_SHORT_TOGETHER: "Limited time together",
}

_NO_EVIDENCE = frozenset({STATE_SCHEDULED, STATE_WAITING, STATE_UNKNOWN})


def _window(row):
    """The scheduled (start, end) as aware UTC, or (None, None) when it
    cannot be read or does not run forwards."""
    start = parse_stored_utc(row.get("starts_at_utc"))
    end = parse_stored_utc(row.get("ends_at_utc"))
    if start is None or end is None or end <= start:
        return None, None
    return start, end


def measures(row):
    """The figures every session carries, flagged or not: `scheduled_min`,
    `end_early_min` (<= 0 when it ran to the end), and `together_sec`/
    `_min`/`_pct` (time with 2+ people, pct of the scheduled length, 0..100).
    """
    start, end = _window(row)
    duration = int((end - start).total_seconds()) if start else None
    actual_end = parse_stored_utc(row.get("actual_end_utc"))
    end_early_min = None
    if end is not None and actual_end is not None \
            and row.get("state") != STATE_LIVE:
        end_early_min = int((end - actual_end).total_seconds() / 60)
    together = row.get("together_sec")
    together_pct = None
    if together is not None and duration:
        # Towards zero, so a flagged session never shows its threshold.
        together_pct = min(100, max(0, int(100 * together / duration)))
    return {
        "scheduled_min": int(duration / 60) if duration else None,
        "end_early_min": end_early_min,
        "together_sec": together,
        "together_min": int(together / 60) if together is not None else None,
        "together_pct": together_pct,
    }


def _flag(code, minutes, text, **extra):
    flag = {"code": code, "label": LABELS[code], "minutes": minutes}
    flag.update(extra)
    flag["text"] = text
    return flag


def evaluate(row, settings, now):
    """The session's variances, in VARIANCES order: a list of
    {"code", "label", "minutes", ["pct",] "text"}; empty for none."""
    state = row.get("state")
    if state in _NO_EVIDENCE:
        return []
    start, end = _window(row)
    if start is None:
        return []
    over = row.get("finalized_at") is not None or now >= end

    if state == STATE_NOT_STARTED:
        # Provisional until the window closes: a late meeting may yet start.
        return [_flag(VARIANCE_NO_MEETING, None,
                      "No Zoom meeting during the session" if over
                      else "No meeting yet")]

    flags = []
    delay = row.get("start_delay_sec")
    if delay is not None and delay > settings.late_start_grace_min * 60:
        minutes = int(delay / 60)
        flags.append(_flag(VARIANCE_LATE_START, minutes,
                           f"Started {minutes} min late"))

    actual_end = parse_stored_utc(row.get("actual_end_utc"))
    if actual_end is not None and state != STATE_LIVE:
        early_sec = (end - actual_end).total_seconds()
        if early_sec > settings.early_end_grace_min * 60:
            minutes = int(early_sec / 60)
            flags.append(_flag(VARIANCE_EARLY_END, minutes,
                               f"Ended {minutes} min early"))

    threshold = settings.min_together_pct
    together = row.get("together_sec")
    duration = (end - start).total_seconds()
    # Integer comparison: below the threshold is flagged, at it is not.
    if threshold > 0 and over and row.get("actual_start_utc") \
            and together is not None \
            and together * 100 < threshold * duration:
        m = measures(row)
        if together <= 0:
            text = "Never two people in the meeting at once"
        else:
            text = (f"2+ people together {m['together_min']} of "
                    f"{m['scheduled_min']} min ({m['together_pct']}%)")
        flags.append(_flag(VARIANCE_SHORT_TOGETHER, m["together_min"], text,
                           pct=m["together_pct"]))
    return flags
