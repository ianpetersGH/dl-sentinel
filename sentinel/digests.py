"""Weekly and monthly digests, generated to the filesystem.

Written to reports/ as self-contained, print-styled HTML, pruned to the
newest REPORT_KEEP of each kind. A failed write raises an alert, as a failed
backup does.
"""

import html
from collections import Counter
from datetime import timedelta

from . import reports as reports_lib
from .constants import REPORTS_DIR

REPORT_KEEP = 12                  # newest N of each kind (weekly-, monthly-)

# Persisted markers, so a restart does not rewrite a digest already written.
LAST_WEEKLY_REPORT_SETTING = "last_weekly_report_date"
LAST_MONTHLY_REPORT_SETTING = "last_monthly_report_month"

# White background and dark text: this page is for printing.
_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ background: #fff; color: #1f2328; margin: 40px auto; max-width: 700px;
          font-family: Consolas, Menlo, monospace; font-size: 13px; }}
  h1 {{ font-size: 16px; border-bottom: 2px solid #1f2328; padding-bottom: 6px; }}
  pre {{ white-space: pre-wrap; line-height: 1.5; }}
  @media print {{ body {{ margin: 0; max-width: none; }} }}
</style>
</head>
<body>
<h1>{title}</h1>
<pre>{body}</pre>
</body>
</html>
"""


def _write_report(lines, filename, kind, alerter, log_fn,
                  reports_dir):
    """Render `lines` to reports/<filename>, prune old ones of this kind,
    and say so in the log — or alert if the write failed."""
    text = "\n".join(lines)
    try:
        reports_dir.mkdir(parents=True, exist_ok=True)
        path = reports_dir / filename
        path.write_text(_PAGE.format(title=html.escape(lines[0]),
                                     body=html.escape(text)),
                        encoding="utf-8")
        for stale in sorted(reports_dir.glob(f"{kind}-*.html"))[:-REPORT_KEEP]:
            stale.unlink()
    except OSError as e:
        if alerter:
            alerter.notify("Report Write Failed",
                           f"Could not write {filename} to {reports_dir}: {e}")
        return
    if log_fn:
        log_fn(f"{kind.capitalize()} report written to "
               f"{reports_dir.name}/{filename}")


def write_weekly_report(db, alerter, config, local, log_fn=None,
                        reports_dir=REPORTS_DIR):

    # 6 days back: the range is inclusive of both ends.
    start = (local - timedelta(days=6)).strftime("%Y-%m-%d")
    end = local.strftime("%Y-%m-%d")
    occurrences = db.schedule.get_occurrences(start, end)
    finished = [o for o in occurrences if reports_lib.finished_occurrence(o)]
    unfinished = sum(reports_lib.unfinished_occurrence(o) for o in occurrences)
    stats = Counter(o["status"] for o in finished)
    total = len(occurrences)

    lines = [f"DL Sentinel weekly report ({start} to {end})", ""]
    if not total:
        lines.append("No scheduled classes in this period.")
    else:
        lines.append(f"{total} scheduled class(es), {len(finished)} finished:")
        for status in ("completed", "degraded", "failed", "missed"):
            if stats.get(status):
                lines.append(f"  {status}: {stats[status]}")
        if unfinished:
            lines.append(f"  pending or unfinished: {unfinished}")
        problems = sorted(
            (o for o in finished
             if o["status"] in ("failed", "missed", "degraded")),
            key=lambda o: o["date"], reverse=True)[:20]
        if problems:
            lines += ["", "Needs attention:"]
            lines += [f"  {o['date']}  {o['name']}  [{o['status']}]"
                      for o in problems]

        # Per-room leg failures, which point at a specific codec.
        by_room = db.calls.leg_failure_counts(start, end)
        if by_room:
            lines += ["", "Failed legs by room:"]
            lines += [f"  {room}: {count}" for room, count in by_room]

        quality = (reports_lib.media_quality(db, config, start, end)["rows"]
                   if config else [])
        if quality:
            lines += ["", "Rooms with degraded media:"]
            lines += [f"  {row['device_name']}: {row['degraded_legs']} "
                      f"class(es), worst loss {row['worst_loss_pct']:.1f}%"
                      for row in quality]

    # The service's own uptime self-report.
    self_report = reports_lib.service_self_report(db, start, end)
    summary = self_report["summary"]
    lines += ["", "Service self-report:"]
    if summary["downtime_windows"] or summary["watchdog_alerts_fired"]:
        if summary["downtime_windows"]:
            lines.append(f"  Downtime windows: {summary['downtime_windows']}")
        if summary["watchdog_alerts_fired"]:
            lines.append(f"  Watchdog alerts fired: {summary['watchdog_alerts_fired']}")
    else:
        lines.append("  No downtime or watchdog alerts this period.")
    lines += [f"  {row['component']}: last heartbeat {row['last_heartbeat']}"
              for row in self_report["rows"]]

    _write_report(lines, f"weekly-{end}.html", "weekly",
                  alerter, log_fn, reports_dir)


def write_monthly_report(db, alerter, config, local, log_fn=None,
                         reports_dir=REPORTS_DIR):
    if not config:
        return

    last_day = local.replace(day=1) - timedelta(days=1)
    start = last_day.replace(day=1).strftime("%Y-%m-%d")
    end = last_day.strftime("%Y-%m-%d")

    delivery = reports_lib.class_delivery(db, config, start, end)
    usage = reports_lib.usage_minutes(db, config, start, end)
    uptime = reports_lib.endpoint_uptime(db, config, start, end)
    errors = reports_lib.errors_and_failures(db, config, start, end)

    totals = delivery["totals"]
    lines = [f"DL Sentinel monthly report ({start} to {end})", ""]
    if not totals["scheduled"]:
        lines.append("No finished classes in this period.")
    else:
        lines.append(f"{totals['scheduled']} scheduled class(es):")
        lines.append(f"  success rate: {totals['success_rate']}% "
                     f"(clean rate {totals['clean_rate']}%)")
        for status in ("clean", "degraded", "failed", "missed"):
            if totals.get(status):
                lines.append(f"  {status}: {totals[status]}")
        if totals["cancelled"]:
            lines.append(f"  cancelled by exception day: {totals['cancelled']}")

    if totals["still_to_run"]:
        lines.append(f"  pending or unfinished: {totals['still_to_run']}")

    lines += ["", "Usage minutes (delivered / observed):",
              f"  delivered: {usage['summary']['delivered_total_minutes']} "
              f"({usage['summary']['delivered_legs_estimated']} estimated)",
              f"  observed:  {usage['summary']['observed_total_minutes']}"]

    if uptime["rows"]:
        lines += ["", "Endpoint uptime (school hours):"]
        lines += [f"  {row['device_name']} ({row['school']}): "
                  f"{row['uptime_pct_school_hours']}%"
                  for row in uptime["rows"]]

    if errors["top_errors"]:
        lines += ["", "Top recurring errors:"]
        lines += [f"  {text} — {count}" for text, count in errors["top_errors"]]

    _write_report(lines, f"monthly-{last_day.strftime('%Y-%m')}.html",
                  "monthly", alerter, log_fn, reports_dir)
