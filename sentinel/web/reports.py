"""The Reports page and its one endpoint for every report, as JSON or CSV."""

from datetime import datetime, timezone

from flask import Blueprint, Response, abort, jsonify, render_template, request

from .. import reports as reports_lib
from .. import validate
from .common import current_service

bp = Blueprint("reports", __name__)

# Bounds a report query so a mistyped URL cannot table-scan the host.
REPORT_RANGE_CAP_DAYS = 400


@bp.get("/reports")
def reports_ui():
    return render_template("reports.html")


def _valid_report_range():
    from_date = request.args.get("from")
    to_date = request.args.get("to")
    for label, value in (("from", from_date), ("to", to_date)):
        if not value:
            abort(400, description=f"{label} is required (YYYY-MM-DD).")
        try:
            validate.to_date(value)
        except ValueError:
            abort(400, description=f"{label} must be a date in YYYY-MM-DD form.")
    if to_date < from_date:
        abort(400, description="to must not be before from.")
    span_days = (validate.to_date(to_date)
                 - validate.to_date(from_date)).days + 1
    if span_days > REPORT_RANGE_CAP_DAYS:
        abort(400, description=f"Range is capped at {REPORT_RANGE_CAP_DAYS} days.")
    return from_date, to_date


def _parse_report_scope():
    raw = request.args.get("scope")
    if not raw or raw == "all":
        return None
    kind, sep, value = raw.partition(":")
    if not sep:
        abort(400, description="scope must be 'all' or 'kind:value' "
                               "(school:NAME, room:NAME, series:ID).")
    try:
        return reports_lib.parse_scope(kind, value)
    except ValueError as e:
        abort(400, description=str(e))


@bp.get("/api/reports/<name>")
def api_report(name):
    """One endpoint for every report; page and CSV share the query."""
    service = current_service()
    if name not in reports_lib.REPORTS:
        abort(404, description=f"Unknown report: {name}")
    from_date, to_date = _valid_report_range()
    scope = _parse_report_scope()
    group = request.args.get("group")
    fmt = request.args.get("format", "json")
    if fmt not in ("json", "csv"):
        abort(400, description="format must be json or csv.")

    try:
        result = reports_lib.run_report(name, service.db, service.config,
                                        from_date, to_date, scope=scope,
                                        group=group)
    except ValueError as e:
        abort(400, description=str(e))

    if fmt == "csv":
        filename = f"{name}_{from_date}_to_{to_date}.csv"
        return Response(
            reports_lib.to_csv(result), mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    # JSON only, so the CSV keeps the report's own columns.
    return jsonify({**result, "generated_at": datetime.now(timezone.utc).isoformat()})
