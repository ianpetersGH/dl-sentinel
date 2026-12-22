"""Request fields naming what a class or a call dials: the dates and rooms
of a series, a VMR alias or a registered external room, a Zoom block."""

from flask import abort

from .. import validate
from ..destinations import (KIND_EXTERNAL, KIND_VMR, MODE_BRIDGED,
                            MODE_DIRECT, ZOOM_CRC_DOMAIN, DestinationError,
                            build_zoom_crc, canonical_destination, classify,
                            destination_keys, parse_zoom_crc, expects_outside_participant)
from ..constants import MAX_NAME_LEN
from .common import (class_today, layout_options, required_str, valid_date,
                     valid_days, valid_flag, valid_layout, valid_time)


def valid_when(body):
    """(start_date, end_date, days_of_week, one_off) from a series request.

    A one-off is a series spanning one date; `date` sets both ends and the
    weekday.
    """
    if "date" in body:
        for key in ("start_date", "end_date", "days_of_week"):
            if key in body:
                abort(400, description="Pass either date (a one-off class) or "
                                       "start_date/end_date/days_of_week (a "
                                       "recurring series), not both.")
        date = valid_date(body, "date")
        return date, date, str(validate.to_date(date).weekday()), True

    start_date = valid_date(body, "start_date")
    end_date = valid_date(body, "end_date")
    if end_date < start_date:
        abort(400, description="end_date must not be before start_date.")
    return start_date, end_date, valid_days(body), False


def valid_participants(body, service, key="participants"):
    value = body.get(key)
    if not isinstance(value, list) or not value:
        abort(400, description="Select at least one room.")
    known = {d.name: d for d in service.config.devices}
    names = []
    for entry in value:
        if not isinstance(entry, str):
            abort(400, description="participants must be a list of device names.")
        dev = known.get(entry)
        if dev is None:
            abort(400, description=f"Unknown device: {entry}")
        if dev.type != "codec":
            abort(400, description=f"Not a codec: {entry}")
        if entry not in names:
            names.append(entry)
    return names


def zoom_block_destination(zoom):
    """The dial string a `{"meeting_id", "passcode", "host_key", "domain"}`
    block means, or DestinationError.

    Round-tripped through the parser so a regional CRC domain is kept and
    validated rather than defaulted to `zoomcrc.com`.
    """
    domain = zoom.get("domain")
    # Before the default, so a falsy non-string is refused, not swallowed.
    if domain is not None and not isinstance(domain, str):
        raise DestinationError("A Zoom domain must be a CRC host, "
                               f"for example {ZOOM_CRC_DOMAIN}.")
    domain = (domain or "").strip() or ZOOM_CRC_DOMAIN
    built = build_zoom_crc(zoom.get("meeting_id"), zoom.get("passcode"),
                           zoom.get("host_key"), domain=domain)
    return build_zoom_crc(**parse_zoom_crc(built))


def connect_destination(body, service):
    """(destination, kind) for a connect request.

    Exactly one of `external_destination_id` (resolved now, so a deleted room
    is a 400), a `zoom` block, or a raw `destination` (classified); `zoom`
    takes precedence over `destination`.
    """
    dest_id = _external_destination_id(body)
    if dest_id is not None:
        raw = body.get("destination")
        addressed = body.get("zoom") is not None or (
            raw is not None and (not isinstance(raw, str) or raw.strip()))
        if addressed:
            abort(400, description=(
                "Pass either external_destination_id, for a registered "
                "external room, or a destination / zoom block — not both."))
        room = service.db.schedule.get_external_destination(dest_id)
        if room is None:
            # 400, not 404: the id is a referenced room, not the resource.
            abort(400, description=f"Unknown external room: {dest_id}")
        # Always external, whatever the row's stored kind: registry rows
        # are someone else's bridge.
        return room["destination"], KIND_EXTERNAL

    zoom = body.get("zoom")
    if zoom is not None:
        if not isinstance(zoom, dict):
            abort(400, description="zoom must be an object with a meeting_id.")
        try:
            destination = zoom_block_destination(zoom)
        except DestinationError as e:
            abort(400, description=str(e))
        return destination, KIND_EXTERNAL

    destination = body.get("destination")
    if not isinstance(destination, str) or not destination.strip():
        abort(400, description="A destination is required: a VMR alias, a SIP "
                               "URI, or a Zoom meeting.")
    destination = destination.strip()
    if len(destination) > MAX_NAME_LEN:
        abort(400, description=f"destination is too long (max {MAX_NAME_LEN} "
                               f"characters).")
    return destination, classify(destination)


def registry_destination(body):
    """(destination, kind) for an external-room registry row.

    A confirmed `zoom` block or a pasted Zoom `destination` both round-trip
    through the CRC parser to one canonical string. Other destinations are
    checked loosely (`user@host`, printable) and canonicalized.
    """
    zoom = body.get("zoom")
    if zoom is not None:
        if not isinstance(zoom, dict):
            abort(400, description="zoom must be an object with a meeting_id.")
        try:
            return zoom_block_destination(zoom), KIND_EXTERNAL
        except DestinationError as e:
            abort(400, description=str(e))

    destination = required_str(body, "destination")
    kind = classify(destination)
    if kind == KIND_EXTERNAL:
        try:
            return _canonical_zoom(destination), kind
        except DestinationError as e:
            abort(400, description=str(e))
    user, _, host = destination.partition("@")
    # isprintable() rejects control characters; isspace() then catches spaces.
    if (not user or not host or not destination.isprintable()
            or any(c.isspace() for c in destination)):
        abort(400, description="A destination looks like name@host — for "
                               "example 12345678901@zoomcrc.com.")
    return canonical_destination(destination), kind


def _canonical_zoom(text):
    """One spelling per Zoom meeting, or DestinationError (unlike
    `canonical_destination`, which never raises)."""
    return build_zoom_crc(**parse_zoom_crc(text))


def _valid_external_mode(body, existing=None, key="external_mode"):
    """How an external class is held: direct or bridged.

    On create, absent or null means direct. On edit, absent keeps the
    class's current mode, so a save that omits it cannot unbridge the class.
    An unknown value is refused.
    """
    value = body.get(key)
    if value is None:
        current = (existing or {}).get("external_mode")
        return current if current in (MODE_DIRECT, MODE_BRIDGED) \
            else MODE_DIRECT
    if not isinstance(value, str) or value.strip() not in (MODE_DIRECT,
                                                           MODE_BRIDGED):
        abort(400, description=f"{key} must be '{MODE_DIRECT}' or "
                               f"'{MODE_BRIDGED}'.")
    return value.strip()


def _external_destination_id(body, key="external_destination_id"):
    """The registry id in a series body (an int or its digits), or None."""
    value = body.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        abort(400, description=f"{key} must be the id of a registered "
                               f"external room.")
    try:
        dest_id = int(value)
    except ValueError:
        abort(400, description=f"{key} must be the id of a registered "
                               f"external room.")
    if not 0 < dest_id < 2 ** 63:   # sqlite INTEGER range
        abort(400, description=f"{key} must be the id of a registered "
                               f"external room.")
    return dest_id


def series_destination(body, service, existing):
    """What a series points at: `(vmr_alias, kind, dest_id, mode, keys)`.

    Exactly one of `vmr_alias` or `external_destination_id` (present and
    not blank) is required. A bridged class's alias is reused on edit or
    allocated by `next_free_vmr_alias`; a direct class stores `''`. `keys`
    is the `{key: label}` mapping for `check_conflict` (None for a VMR
    class, which derives it from the alias).
    """
    alias_value = body.get("vmr_alias")
    if isinstance(alias_value, str):
        alias_given = bool(alias_value.strip())
    else:
        alias_given = alias_value is not None
    dest_id = _external_destination_id(body)

    if alias_given and dest_id is not None:
        abort(400, description=(
            "Pass either vmr_alias, for a class on one of our own VMRs, or "
            "external_destination_id, for a class on a registered external "
            "room — not both."))
    if not alias_given and dest_id is None:
        abort(400, description=(
            "A class needs a destination: vmr_alias for one of our own VMRs, "
            "or external_destination_id naming a registered external room."))

    if dest_id is None:
        # The destination fields are still returned, so an external class
        # edited with a VMR body becomes a VMR class.
        return required_str(body, "vmr_alias"), KIND_VMR, None, None, None

    room = service.db.schedule.get_external_destination(dest_id)
    if room is None:
        # 400, not 404: the id is a referenced room, not the resource.
        abort(400, description=f"Unknown external room: {dest_id}")

    mode = _valid_external_mode(body, existing)
    if mode == MODE_BRIDGED:
        vmr_alias = ((existing or {}).get("vmr_alias") or "").strip()
        vmr_alias = vmr_alias or service.db.schedule.next_free_vmr_alias()
    else:
        vmr_alias = ""

    subject = {"destination_kind": KIND_EXTERNAL,
               "external_destination_id": dest_id,
               "vmr_alias": vmr_alias,
               "external_mode": mode}
    labels = {f"ext:{dest_id}": f"External room {room['name']}",
              f"vmr:{vmr_alias}": f"VMR alias {vmr_alias}"}
    keys = {key: labels[key] for key in destination_keys(subject)}
    return vmr_alias, KIND_EXTERNAL, dest_id, mode, keys


def series_fields(body, service, existing, *, allowed_layouts=None):
    """(fields, destination_keys) for a series create or edit, checked in
    the order an operator fixes them; the keys are `series_destination`'s."""
    name = required_str(body, "name")
    # Resolved first: it decides what the class occupies.
    (vmr_alias, destination_kind, external_destination_id,
     external_mode, subject_keys) = series_destination(body, service, existing)
    start_time = valid_time(body, "start_time")
    end_time = valid_time(body, "end_time")
    if end_time <= start_time:
        abort(400, description="end_time must be after start_time.")
    start_date, end_date, days, one_off = valid_when(body)
    # A past one-off can never run; a past recurring end_date is fine.
    if one_off and end_date < class_today(service):
        abort(400, description=f"{end_date} has already passed. A one-off "
                               f"class can only be booked for today or later.")
    participants = valid_participants(body, service)
    # On edit, default to preserving the existing paused state.
    paused_default = bool(existing.get("paused", 0)) if existing else False
    fields = {
        "name": name, "vmr_alias": vmr_alias,
        "start_time": start_time, "end_time": end_time,
        "days_of_week": days, "start_date": start_date, "end_date": end_date,
        "participants": participants,
        # Default on: recover dropped rooms unless told otherwise.
        "auto_reconnect": valid_flag(body, "auto_reconnect", default=True),
        "paused": valid_flag(body, "paused", default=paused_default),
        # None means "use pexip.default_host_view at provisioning time".
        "host_view": valid_layout(
            body, "host_view",
            allowed=({v for v, _ in layout_options(service)}
                     if allowed_layouts is None else allowed_layouts)),
        "destination_kind": destination_kind,
        "external_destination_id": external_destination_id,
        "external_mode": external_mode,
        "outside_participant_expected": valid_flag(
            body, "outside_participant_expected",
            default=expects_outside_participant(existing or {
                "destination_kind": destination_kind})),
    }
    return fields, subject_keys
