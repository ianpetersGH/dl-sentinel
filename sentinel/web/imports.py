"""Schedule imports: the hand-filled CSV template and the course-database
export, each a dry run then a commit with the dry run's token."""

from flask import Blueprint, Response, abort, jsonify, request

from .. import csv_import, junction_import
from ..auth import bearer_allowed
from ..destinations import KIND_EXTERNAL, DestinationError
from .common import (confirmed_csv_text, csv_token, current_service,
                     json_body, uploaded_csv_text)
from .fields import zoom_block_destination

bp = Blueprint("imports", __name__)


@bp.get("/api/schedule/import/template")
def api_import_template():
    service = current_service()
    csv_text = csv_import.build_template(service.config)
    return Response(
        csv_text, mimetype="text/csv",
        headers={"Content-Disposition":
                'attachment; filename="dl_sentinel_import_template.csv"'})


def _dry_run(importer, **options):
    """One importer's dry run: validate every row, write nothing. A valid
    file gets a confirm_token (sha256 of the text) that the commit requires
    with the same file."""
    service = current_service()
    csv_text = uploaded_csv_text()
    result = importer.dry_run(service.db, service.config, csv_text,
                              **options)
    if result.get("valid"):
        result["confirm_token"] = csv_token(csv_text)
    return jsonify(result)


def _commit(importer, **options):
    """One importer's commit: the dry run's file and token, re-validated
    from scratch and written all-or-nothing."""
    service = current_service()
    csv_text = confirmed_csv_text()
    result = importer.commit_import(
        service.db, service.config, csv_text, **options,
        log_fn=service.log,
        pexip_client=service.orchestrator.pexip,
        alert_fn=service.alerter.notify,
        trigger_materialize=service.trigger_materialize)
    if not result["valid"]:
        # Valid at dry-run, not now; nothing was written.
        result["description"] = ("The file no longer validates; nothing was "
                                 "written. Run the dry-run again.")
        return jsonify(result), 409
    return jsonify(result), 201


@bp.post("/api/schedule/import/dry-run")
@bearer_allowed
def api_import_dry_run():
    """The hand-filled template's dry run."""
    return _dry_run(csv_import)


@bp.post("/api/schedule/import/commit")
@bearer_allowed
def api_import_commit():
    return _commit(csv_import)


def _include_proposed():
    """Proposed times import by default; `?include_proposed=false` hides
    them."""
    raw = (request.args.get("include_proposed")
           or request.form.get("include_proposed") or "").strip().lower()
    return raw not in ("false", "no", "0", "off")


@bp.get("/api/schedule/import/junction/sites")
def api_junction_sites():
    service = current_service()
    return jsonify({"sites": service.db.schedule.get_site_destinations()})


@bp.post("/api/schedule/import/junction/sites")
@bearer_allowed
def api_junction_save_site():
    """Save what to dial for a site the export names that no codec
    matches, so the next import resolves it."""
    service = current_service()
    body = json_body()
    site = body.get("site")
    zoom = body.get("zoom")
    try:
        if zoom:
            # Keeps a regional CRC domain.
            destination = zoom_block_destination(zoom)
            kind = KIND_EXTERNAL
        else:
            destination = body.get("destination")
            kind = body.get("kind")
        saved = junction_import.save_site_destination(
            service.db, site, destination, kind)
    except (DestinationError, junction_import.SiteResolutionError) as e:
        abort(400, description=str(e))
    return jsonify({"ok": True, **saved}), 201


@bp.post("/api/schedule/import/junction/dry-run")
@bearer_allowed
def api_junction_dry_run():
    """The course-database export's dry run."""
    return _dry_run(junction_import, include_proposed=_include_proposed())


@bp.post("/api/schedule/import/junction/commit")
@bearer_allowed
def api_junction_commit():
    return _commit(junction_import, include_proposed=_include_proposed())
