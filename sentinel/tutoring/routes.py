"""The Tutoring tab and its JSON API, as one Flask blueprint.

Behind sentinel/auth.py's default-deny gate; the only bearer writes are the
import pair, marked `@bearer_allowed`. Routes:

    GET    /tutoring                          the page
    GET    /api/tutoring/sessions             ?date= | ?week=, &status=,
                                              &variance=
    GET    /api/tutoring/sessions/<id>        one session + its segments
    GET    /api/tutoring/weeks                imported weeks
    DELETE /api/tutoring/weeks/<week_start>   remove one week
    POST   /api/tutoring/import/dry-run       multipart `file`
    POST   /api/tutoring/import/commit        multipart `file` + confirm_token
"""

from datetime import date as date_cls, datetime, timedelta

from flask import (Blueprint, abort, current_app, jsonify, render_template,
                   request)

from .. import validate
from ..auth import bearer_allowed
from ..web.common import (confirmed_csv_text, csv_token,
                          uploaded_csv_text)
from ..timeutil import get_zone, local_today, now_utc, parse_stored_utc
from .states import STATES, VARIANCE_ANY, VARIANCES
from .schedule_csv import parse_schedule, week_start_of
from .variances import evaluate, measures

tutoring_blueprint = Blueprint("tutoring", __name__)


def _service():
    return current_app.config["SERVICE"]


def _local_hhmm(stored, tz):
    when = parse_stored_utc(stored)
    return when.astimezone(tz).strftime("%H:%M") if when else None


def session_view(row, tz, settings, now):
    """A stored session as the API returns it, with local times and the
    variances judged at `now` (`settings` is the `tutoring` config block)."""
    delay = row.get("start_delay_sec")
    grace_min = settings.late_start_grace_min
    view = {
        "id": row["id"],
        "week_start": row["week_start"],
        "date": row["date"],
        "day": date_cls.fromisoformat(row["date"]).strftime("%A"),
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "starts_at_utc": row["starts_at_utc"],
        "ends_at_utc": row["ends_at_utc"],
        "course": row["course"],
        "district": row["district"],
        "tutor_name": row["tutor_name"],
        "tutor_email": row["tutor_email"],
        "meeting_id": row["meeting_id"],
        "state": row["state"],
        "state_detail": row["state_detail"],
        "final": row["finalized_at"] is not None,
        "actual_start": _local_hhmm(row["actual_start_utc"], tz),
        "actual_end": _local_hhmm(row["actual_end_utc"], tz),
        "actual_start_utc": row["actual_start_utc"],
        "actual_end_utc": row["actual_end_utc"],
        # Rounded towards zero, so 4m50s never reads as the 5m grace.
        "start_delay_min": int(delay / 60) if delay is not None else None,
        "late": delay is not None and delay > grace_min * 60,
        "participants_now": row["participants_now"],
        "peak_participants": row["peak_participants"],
        "distinct_participants": row["distinct_participants"],
        "last_polled_at": row["last_polled_at"],
        "finalized_at": row["finalized_at"],
    }
    # scheduled_min, end_early_min, together_sec/_min/_pct, then the flags.
    view.update(measures(row))
    view["variances"] = evaluate(row, settings, now)
    return view


def _iso_date(value, name):
    try:
        return validate.parse_date(value, name)
    except ValueError:
        abort(400, description=f"{name} must be a date, YYYY-MM-DD.")


def _status_filter():
    raw = request.args.get("status")
    if not raw:
        return None
    wanted = [s.strip().lower() for s in raw.split(",") if s.strip()]
    unknown = [s for s in wanted if s not in STATES]
    if unknown:
        abort(400, description=f"Unknown status: {', '.join(unknown)}. "
                               f"Valid values are {', '.join(STATES)}.")
    return set(wanted)


def _variance_filter():
    """`variance=` codes (comma-separated) or `any`; None when absent. An
    unknown code is a 400, never an empty result."""
    raw = request.args.get("variance")
    if not raw:
        return None
    wanted = [s.strip().lower() for s in raw.split(",") if s.strip()]
    if not wanted:
        return None
    unknown = [s for s in wanted if s not in VARIANCES and s != VARIANCE_ANY]
    if unknown:
        abort(400, description=f"Unknown variance: {', '.join(unknown)}. "
                               f"Valid values are {', '.join(VARIANCES)}, "
                               f"or {VARIANCE_ANY}.")
    return {VARIANCE_ANY} if VARIANCE_ANY in wanted else set(wanted)


def _flagged(view, wanted):
    codes = {flag["code"] for flag in view["variances"]}
    return bool(codes) if VARIANCE_ANY in wanted else bool(codes & wanted)


@tutoring_blueprint.get("/tutoring")
def tutoring_ui():
    return render_template("tutoring.html")


@tutoring_blueprint.get("/api/tutoring/sessions")
def api_sessions():
    """One day (`date`) or week (`week`, default current), filtered by
    `status` and `variance` (both must match)."""
    service = _service()
    tz = get_zone(service.config.timezone)
    today = local_today(service.config.timezone)
    day = request.args.get("date")
    week = request.args.get("week")
    if day and week:
        abort(400, description="Pass date or week, not both.")
    if day:
        from_date = to_date = _iso_date(day, "date")
        week_start = week_start_of(from_date)
    else:
        week_start = week_start_of(_iso_date(week, "week") if week else today)
        from_date = week_start
        to_date = (date_cls.fromisoformat(week_start)
                   + timedelta(days=6)).isoformat()
    rows = service.tutoring_store.sessions_between(from_date, to_date)
    wanted = _status_filter()
    flagged = _variance_filter()
    settings = service.config.tutoring
    now = now_utc()
    sessions = [session_view(r, tz, settings, now) for r in rows
                if wanted is None or r["state"] in wanted]
    if flagged is not None:
        sessions = [s for s in sessions if _flagged(s, flagged)]
    return jsonify({
        "generated_at": datetime.now().isoformat(),
        "sessions": sessions,
        "from": from_date,
        "to": to_date,
        "week_start": week_start,
        "today": today,
        "status_filter": sorted(wanted) if wanted else None,
        "variance_filter": sorted(flagged) if flagged else None,
        "states": list(STATES),
        "variances": list(VARIANCES),
        "monitor": service.tutoring_monitor.status(),
    })


@tutoring_blueprint.get("/api/tutoring/sessions/<int:session_id>")
def api_session(session_id):
    service = _service()
    row = service.tutoring_store.get_session(session_id)
    if row is None:
        abort(404, description=f"Tutoring session {session_id} not found.")
    tz = get_zone(service.config.timezone)
    view = session_view(row, tz, service.config.tutoring, now_utc())
    # Anonymous by construction: the table has no other columns.
    view["segments"] = [
        {"joined_at_utc": s["joined_at_utc"], "left_at_utc": s["left_at_utc"],
         "joined": _local_hhmm(s["joined_at_utc"], tz),
         "left": _local_hhmm(s["left_at_utc"], tz)}
        for s in service.tutoring_store.segments(session_id)]
    view["monitor"] = service.tutoring_monitor.status()
    return jsonify(view)


@tutoring_blueprint.get("/api/tutoring/weeks")
def api_weeks():
    return jsonify({"weeks": _service().tutoring_store.weeks()})


@tutoring_blueprint.delete("/api/tutoring/weeks/<week_start>")
def api_delete_week(week_start):
    """Remove one imported week, observations and all."""
    service = _service()
    week_start = week_start_of(_iso_date(week_start, "week_start"))
    removed = service.tutoring_store.delete_week(week_start)
    if not removed:
        abort(404, description=f"No tutoring sessions for the week of "
                               f"{week_start}.")
    service.log(f"Tutoring: week of {week_start} removed "
                f"({removed} session(s)).")
    return jsonify({"ok": True, "week_start": week_start, "removed": removed})


# -- import: dry run, then commit (the schedule import's pattern) ---------

def _parse(service, csv_text):
    # Today's week bounds how far back a date range reaches.
    return parse_schedule(csv_text,
                          today=date_cls.fromisoformat(
                              local_today(service.config.timezone)))


def _parse_report(result, summary=False):
    report = {
        "valid": result.valid,
        "errors": result.errors,
        "warnings": result.warnings,
        "courses": result.courses,
        "session_count": len(result.sessions),
        "first_date": result.sessions[0].date if result.sessions else None,
        "last_date": result.sessions[-1].date if result.sessions else None,
    }
    if not summary:
        report["sessions"] = [s.as_dict() for s in result.sessions]
    return report


@tutoring_blueprint.post("/api/tutoring/import/dry-run")
@bearer_allowed
def api_import_dry_run():
    """Parse and validate, write nothing: sessions, warnings, and per week
    what a commit would add, keep and remove. A valid file gets a
    confirm_token (sha256 of the text). `summary` replaces the session list
    with each course's `pattern`."""
    service = _service()
    csv_text = uploaded_csv_text()
    result = _parse(service, csv_text)
    summary = (request.form.get("summary") or "").strip().lower() in (
        "1", "true", "yes", "on")
    report = _parse_report(result, summary)
    if result.valid:
        plan = service.tutoring_store.plan_import(result.sessions,
                                                  result.weeks)
        report["weeks"] = [{"week_start": w, **plan[w]} for w in sorted(plan)]
        report["confirm_token"] = csv_token(csv_text)
    else:
        report["weeks"] = [{"week_start": w} for w in result.weeks]
    return jsonify(report)


@tutoring_blueprint.post("/api/tutoring/import/commit")
@bearer_allowed
def api_import_commit():
    """Replace the file's weeks with its sessions, keeping observations
    on matching sessions."""
    service = _service()
    csv_text = confirmed_csv_text()
    result = _parse(service, csv_text)
    if not result.valid:
        # Unreachable through a genuine dry run (same parser, same bytes),
        # but the token is only a hash and must not be trusted as validity.
        return jsonify({"description": "The file does not validate; nothing "
                                       "was written.",
                        **_parse_report(result, summary=True)}), 400
    counts = service.tutoring_store.replace_weeks(
        result.sessions, service.config.timezone,
        weeks_in_file=result.weeks)
    weeks = [{"week_start": w, **counts[w]} for w in sorted(counts)]
    service.tutoring_monitor.wake()
    service.log("Tutoring: schedule imported — " + "; ".join(
        f"week of {w['week_start']}: {w['added']} added, {w['kept']} kept, "
        f"{w['removed']} removed" for w in weeks))
    return jsonify({"ok": True, "valid": True, "weeks": weeks,
                    "sessions": len(result.sessions),
                    "warnings": result.warnings}), 201
