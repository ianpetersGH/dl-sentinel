"""Saving one class series from the API: the conflict check, the claim on
a bridged class's conference, and the write.

A series write is a standing instruction to make codecs dial. The caller has
validated the fields (`web/fields.py`); this module decides whether the class
may occupy its rooms and its conference.
"""

from .conflicts import check_conflict
from .destinations import KIND_EXTERNAL, MODE_BRIDGED, DestinationError


class SeriesConflict(ValueError):
    """The class collides with another, or its conference was claimed since
    it was read; nothing was written."""


def save_series(db, fields, *, today, series_id=None, existing=None,
                destination_keys=None):
    """Create (`series_id` None) or edit a series; returns its id.

    `destination_keys` is the `{key: label}` mapping an external class is
    compared by (None for a VMR class, which derives it from the alias).
    Raises SeriesConflict.
    """
    with db.transaction():
        conflict = check_conflict(
            db, exclude_id=series_id, vmr_alias=fields["vmr_alias"],
            start_time=fields["start_time"], end_time=fields["end_time"],
            days=fields["days_of_week"], start_date=fields["start_date"],
            end_date=fields["end_date"], participants=fields["participants"],
            destination_keys=destination_keys,
        )
        if conflict:
            raise SeriesConflict(conflict)

        # Claim a bridged class's conference in `vmrs` (ScheduleStore.claim_bridged_alias),
        # whether the alias was just allocated or kept from a VMR class.
        if (fields["destination_kind"] == KIND_EXTERNAL
                and fields["external_mode"] == MODE_BRIDGED
                and fields["vmr_alias"]):
            try:
                db.schedule.claim_bridged_alias(
                    fields["name"], fields["vmr_alias"],
                    host_view=fields["host_view"],
                    previous_name=(existing or {}).get("name"))
            except DestinationError as e:
                # Claimed since the read.
                raise SeriesConflict(str(e)) from e

        return db.schedule.save_series(series_id, fields, today)
