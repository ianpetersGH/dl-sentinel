"""What a class dials: the VMRs DL Sentinel owns, the Pexip layouts they
offer, and the registry of external rooms (bridges someone else runs)."""

from flask import Blueprint, abort, jsonify

from ..auth import bearer_allowed
from ..destinations import (DestinationError, build_zoom_crc, is_zoom_crc_address,
                            describe, parse_zoom_crc)
from ..schedule_apply import delete_retired_room
from .common import (current_service, json_body,
                     layout_options, required_str, valid_alias, valid_layout,
                     valid_pin)
from .fields import registry_destination, zoom_block_destination

bp = Blueprint("destinations", __name__)


@bp.get("/api/schedule/layouts")
def api_get_layouts():
    """The VMR layouts a series can pick from, plus the default."""
    service = current_service()
    pexip_cfg = service.config.pexip
    return jsonify({
        "layouts": [{"value": v, "label": label}
                    for v, label in layout_options(service)],
        "default": (getattr(pexip_cfg, "default_host_view", "") or "")
                   if pexip_cfg else "",
    })


@bp.get("/api/vmrs")
def api_get_vmrs():
    """The VMRs DL Sentinel owns with their provisioning state, plus
    unmanaged aliases used by series. `series` counts active classes
    dialing each alias."""
    service = current_service()
    vmrs = service.db.schedule.list_vmrs()
    known = {v["alias"] for v in vmrs}
    counts = service.db.schedule.series_count_by_alias()

    out = []
    for v in vmrs:
        out.append({
            "id": v["id"],
            "name": v["name"],
            "alias": v["alias"],
            "has_pin": bool(v.get("pin")),
            "host_view": v.get("host_view") or None,
            "guest_view": v.get("guest_view") or None,
            "provision_state": v.get("provision_state") or "pending",
            "provision_error": v.get("provision_error") or None,
            "managed": bool(v.get("managed_by_sentinel", 1)),
            "series": counts.get(v["alias"], 0),
        })
    unmanaged = [
        {"id": None, "name": None, "alias": alias, "has_pin": None,
         "host_view": None, "guest_view": None,
         "provision_state": None, "provision_error": None,
         "managed": False, "series": count}
        for alias, count in sorted(counts.items()) if alias not in known
    ]
    return jsonify({"vmrs": out + unmanaged,
                    "suggested_alias": service.db.schedule.next_free_vmr_alias()})


@bp.post("/api/vmrs")
@bearer_allowed
def api_post_vmr():
    """Create or edit a VMR. No Pexip call here: the scheduler thread
    provisions it and reports via provision_state."""
    service = current_service()
    body = json_body()

    vmr_id = body.get("id")
    existing = None
    if vmr_id is not None:
        if not isinstance(vmr_id, int) or isinstance(vmr_id, bool):
            abort(400, description="id must be an integer.")
        existing = service.db.schedule.get_vmr(vmr_id)
        if existing is None or not existing.get("active", 1):
            abort(404, description=f"Unknown VMR: {vmr_id}")

    name = required_str(body, "name")
    pin = valid_pin(body)
    allowed = {v for v, _ in layout_options(service)}
    host_view = valid_layout(body, "host_view", allowed=allowed)
    guest_view = valid_layout(body, "guest_view", allowed=allowed)

    if existing is not None:
        # The alias is immutable (see ScheduleStore.update_vmr).
        if "alias" in body and str(body["alias"]).strip() != existing["alias"]:
            abort(400, description="A VMR's alias cannot be changed. "
                                   "Retire it and create a new one.")
        # On edit, an absent field is left alone (the PIN is never sent
        # to the browser); an explicit null clears it.
        changes = {key: value for key, value in
                   (("pin", pin), ("host_view", host_view),
                    ("guest_view", guest_view)) if key in body}
        service.db.schedule.update_vmr(vmr_id, name, **changes)
    else:
        alias = valid_alias(body)
        clash = service.db.schedule.get_vmr_by_alias(alias)
        if clash is not None:
            abort(409, description=(
                f"VMR {alias} already exists ({clash['name']})."
                if clash.get("active", 1) else
                f"VMR {alias} was used by a retired VMR "
                f"({clash['name']}). Pick another alias."))
        vmr_id = service.db.schedule.insert_vmr(
            name, alias, pin=pin, host_view=host_view,
            guest_view=guest_view)

    service.trigger_materialize()
    return jsonify({"id": vmr_id}), 201


@bp.delete("/api/vmrs/<int:vmr_id>")
@bearer_allowed
def api_delete_vmr(vmr_id):
    """Retire a VMR and delete its Pexip conference inline.

    Refused while an active class dials it. Inline because nothing
    reconciles a retired row afterwards.
    """
    service = current_service()
    vmr = service.db.schedule.get_vmr(vmr_id)
    if vmr is None or not vmr.get("active", 1):
        abort(404, description=f"Unknown VMR: {vmr_id}")

    users = service.db.schedule.series_using_alias(vmr["alias"])
    if users:
        names = ", ".join(s["name"] for s in users[:5])
        more = f" and {len(users) - 5} more" if len(users) > 5 else ""
        abort(409, description=(
            f"VMR {vmr['alias']} is still used by {len(users)} active "
            f"class(es): {names}{more}. Retire or repoint them first."))

    note = delete_retired_room(
        getattr(service.orchestrator, "pexip", None), vmr)
    service.db.schedule.retire_vmr(vmr_id)
    return jsonify({"ok": True, **({"note": note} if note else {})})


@bp.get("/api/external-destinations")
def api_get_external_destinations():
    """The bridges a class can be scheduled onto. `series` counts active
    classes on each; `destination_label` spells out the full dial string."""
    service = current_service()
    rooms = service.db.schedule.list_external_destinations()
    counts = service.db.schedule.series_count_by_external_destination()
    return jsonify({"external_destinations": [
        {"id": room["id"], "name": room["name"],
         "destination": room["destination"], "kind": room["kind"],
         "destination_label": describe(room["destination"], room["kind"]),
         "series": counts.get(room["id"], 0)}
        for room in rooms.values()]})


@bp.post("/api/external-destinations/parse")
@bearer_allowed
def api_parse_external_destination():
    """Split a pasted Zoom CRC address into its parts, saving nothing, so
    the operator confirms the split; or, given a `zoom` block of parts (as
    Connect Now holds them), the address those parts dial, by the rule
    /api/connect uses. The browser builds no Zoom address of its own.

    A DestinationError is a 400 whose `zoom` says whether the text was a
    Zoom address at all: a refused one is a typo that would never connect,
    anything else may be another bridge, saved as pasted."""
    body = json_body()
    zoom = body.get("zoom")
    try:
        if zoom is not None:
            if not isinstance(zoom, dict):
                raise DestinationError(
                    "zoom must be an object with a meeting_id.")
            parsed = parse_zoom_crc(zoom_block_destination(zoom))
        else:
            parsed = parse_zoom_crc(body.get("destination"))
    except DestinationError as e:
        return jsonify({"description": str(e),
                        "zoom": zoom is not None
                        or is_zoom_crc_address(body.get("destination"))}), 400
    # The canonical form, so the confirm step posts back what it showed.
    return jsonify({**parsed, "destination": build_zoom_crc(**parsed)})


@bp.post("/api/external-destinations")
@bearer_allowed
def api_post_external_destination():
    """Register a bridge a class can be scheduled onto (create only)."""
    service = current_service()
    body = json_body()
    name = required_str(body, "name")
    destination, kind = registry_destination(body)
    try:
        dest_id = service.db.schedule.create_external_destination(
            name, destination, kind)
    except DestinationError as e:
        # A duplicate name: 409, like a VMR alias clash.
        abort(409, description=str(e))
    return jsonify({"id": dest_id}), 201


@bp.patch("/api/external-destinations/<int:dest_id>")
@bearer_allowed
def api_patch_external_destination(dest_id):
    """Repoint a registered bridge at a new dial string, keeping its id
    and name; the classes that dial it are untouched."""
    service = current_service()
    if service.db.schedule.get_external_destination(dest_id) is None:
        abort(404, description=f"Unknown external room: {dest_id}")
    destination, _kind = registry_destination(json_body())
    try:
        service.db.schedule.update_external_destination(dest_id, destination)
    except DestinationError as e:
        abort(400, description=str(e))
    return jsonify({"id": dest_id, "destination": destination})


@bp.delete("/api/external-destinations/<int:dest_id>")
@bearer_allowed
def api_delete_external_destination(dest_id):
    """Remove a registered bridge (no network call). Refused with a 409
    while an active class dials it; past sessions froze their string."""
    service = current_service()
    if service.db.schedule.get_external_destination(dest_id) is None:
        abort(404, description=f"Unknown external room: {dest_id}")
    try:
        service.db.schedule.delete_external_destination(dest_id)
    except DestinationError as e:
        abort(409, description=str(e))
    return jsonify({"ok": True})
