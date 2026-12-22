"""HttpFeedback slot health: a Failed registration is an alert, not drift.

Slots are runtime status, invisible to config drift, and `Status: Failed`
needs no baseline. As in drift.py, an unreachable codec is `unread`, and
alerts are unscoped so a reboot's recovery cannot clear a broken slot.
codec_fixes.plan_for says whether a prepared repair exists.
"""

from dataclasses import dataclass, field

from .codec_fixes import plan_for, read_feedback
from .constants import SEV_WARNING

FEEDBACK_ALERT_TITLE = "HTTP feedback failure"


@dataclass
class RoomFeedback:
    """One room's feedback-slot health; `unread` says nothing about slots."""
    name: str
    failed: list = field(default_factory=list)    # (slot, url, status)
    unread: str = None
    actionable: bool = False                      # plan_for() found a fix

    @property
    def reportable(self):
        return bool(self.failed)

    def message(self):
        """The alert body: each failed slot, then the remedy."""
        lines = [f"slot {slot} {status}: {url}"
                 for slot, url, status in self.failed]
        if self.actionable:
            lines.append("A prepared repair is available "
                         "(prepare_http_feedback).")
        else:
            lines.append("No automatic slot repair applies; the registration "
                         "itself looks right, so check the server it posts "
                         "to.")
        return "\n".join(lines)


def check_devices(devices, codec, read_fn=read_feedback, retired=None):
    """Read each codec's feedback slots. Returns [RoomFeedback]. `read_fn`
    is injectable for tests; `retired` is config.http_feedback's
    {host: reason}, None for none."""
    results = []
    for device in devices:
        try:
            slots = read_fn(codec, device)
        except Exception as exc:
            results.append(RoomFeedback(
                name=device.name, unread=f"{type(exc).__name__}: {exc}"))
            continue
        failed = [(slot["slot"], slot["url"], slot["status"])
                  for slot in slots
                  if (slot.get("status") or "").strip().lower() == "failed"]
        removals, repairs = plan_for(slots, retired) if failed else ([], [])
        results.append(RoomFeedback(name=device.name, failed=failed,
                                    actionable=bool(removals or repairs)))
    return results


def raise_alerts(results, db, alerter, log_fn=None):
    """Turn slot-health results into at most one open alert per room, with
    drift.raise_alerts' idempotency. Returns {"raised": n, "unchanged": n,
    "resolved": n}."""
    open_by_room = {}
    for row in db.alerts.active_alerts(limit=1000):
        if row["title"] == FEEDBACK_ALERT_TITLE:
            open_by_room.setdefault(_room_of(row["message"]), []).append(row)

    counts = {"raised": 0, "unchanged": 0, "resolved": 0}
    for result in results:
        if result.unread:
            continue
        existing = open_by_room.get(result.name, [])
        body = (f"{result.name}:\n{result.message()}"
                if result.reportable else None)

        stale = [row["id"] for row in existing if row["message"] != body]
        if stale:
            counts["resolved"] += db.alerts.resolve_alerts(stale, how="recovered")
        if not result.reportable:
            continue
        if len(stale) < len(existing):
            counts["unchanged"] += 1
            continue

        alerter.notify(FEEDBACK_ALERT_TITLE, body, severity=SEV_WARNING)
        counts["raised"] += 1
        if log_fn:
            log_fn(f"Feedback health: {result.name} has "
                   f"{len(result.failed)} failed HttpFeedback slot(s)")
    return counts


def _room_of(message):
    """The room an existing alert is about: its message opens with
    "<room>:\\n"."""
    return (message or "").split(":\n", 1)[0]
