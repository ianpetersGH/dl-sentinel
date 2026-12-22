"""The schedule: series, their occurrences, VMRs, external destinations,
no-school days, district closures, cancellations and the course import's
bookkeeping."""

import json
import sqlite3
from datetime import datetime

from ..constants import (
    CLASS_VMR_ALIAS_BASE,
    LIVE_OCCURRENCE_STATUSES,
    RETAINED_OCCURRENCE_STATUSES,
)
from ..destinations import next_free_alias, expects_outside_participant
from ..destinations import KIND_EXTERNAL, KIND_VMR, DestinationError
from . import Store

_KEEP = object()   # "leave this column alone" sentinel for partial updates

# The occurrence projection every reader uses. It carries the series'
# destination columns: without them a row reads as a VMR class.
OCC_SELECT = (
    "SELECT o.id as occurrence_id, o.date, o.status, o.session_id, "
    "o.starts_at_utc, o.ends_at_utc, o.ended_at, o.extended_by_sec, "
    "s.id as series_id, s.name, o.vmr_alias, s.start_time, s.end_time, "
    "s.participants, s.auto_reconnect, o.external_sites, "
    "o.destination_kind, o.external_destination_id, o.external_mode, "
    "o.destination_snapshot_source, "
    "s.paused, o.closed_rooms, o.closure_note, o.closure_cancelled, "
    "o.outside_participant_expected, "
    # The hand-made rule's reason first, else the closing district.
    "COALESCE(c.reason, CASE WHEN o.closure_cancelled = 1 "
    "THEN o.closure_note END) AS cancel_reason "
    "FROM occurrences o JOIN series s ON o.series_id = s.id "
    # LEFT JOIN: most occurrences have no cancellation rule.
    "LEFT JOIN cancellations c "
    "ON c.series_id = o.series_id AND c.date = o.date "
)


class ScheduleStore(Store):
    """`series`, `occurrences`, `vmrs`, `external_destinations`,
    `exception_days`, `district_closures`, `cancellations`,
    `site_destinations` and `imported_courses`."""

    # -- scheduling ----------------------------------------------------------

    def insert_series(self, name, vmr_alias, start_time, end_time, days_of_week, start_date, end_date, participants,
                      auto_reconnect=True, host_view=None, external_sites=None,
                      *, destination_kind=KIND_VMR,
                      external_destination_id=None, external_mode=None,
                      paused=False, outside_participant_expected=None):
        """Create a series. Destination fields are keyword-only so existing
        positional callers keep producing a VMR class."""
        if outside_participant_expected is None:
            outside_participant_expected = expects_outside_participant(
                {"destination_kind": destination_kind, "external_sites": external_sites})
        if not isinstance(outside_participant_expected, bool):
            raise ValueError("outside_participant_expected must be a boolean")
        with self.db.locked():
            cur = self.conn.execute(
                "INSERT INTO series (name, vmr_alias, start_time, end_time, days_of_week, start_date, end_date, participants, auto_reconnect, host_view, external_sites, destination_kind, external_destination_id, external_mode, paused, outside_participant_expected) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, vmr_alias, start_time, end_time, days_of_week, start_date, end_date, participants,
                 1 if auto_reconnect else 0, host_view or None, external_sites or None,
                 destination_kind or KIND_VMR, external_destination_id,
                 external_mode or None, 1 if paused else 0,
                 int(outside_participant_expected))
            )
            self.db.commit()
            return cur.lastrowid

    def update_series(self, series_id, name, vmr_alias, start_time, end_time,
                      days_of_week, start_date, end_date, participants, today,
                      auto_reconnect=True, host_view=None,
                      external_sites=_KEEP, *, destination_kind=_KEEP,
                      external_destination_id=_KEEP, external_mode=_KEEP,
                      paused=_KEEP, outside_participant_expected=_KEEP):
        """Edit a series and regenerate its future unfired occurrences only.

        Fired history is immutable, and an active occurrence must survive so
        the scheduler can still hang it up. `today` is the caller's local date.
        """
        with self.db.locked():
            # _KEEP, not None: an edit from the schedule UI must not erase
            # the import's external sites.
            sql = ("UPDATE series SET name = ?, vmr_alias = ?, start_time = ?, "
                   "end_time = ?, days_of_week = ?, start_date = ?, "
                   "end_date = ?, participants = ?, auto_reconnect = ?, "
                   "host_view = ?")
            params = [name, vmr_alias, start_time, end_time, days_of_week,
                       start_date, end_date, participants,
                       1 if auto_reconnect else 0, host_view or None]
            if external_sites is not _KEEP:
                sql += ", external_sites = ?"
                params.append(external_sites or None)
            # Destination fields default to _KEEP too, so an ordinary edit
            # cannot turn an external class back into a VMR class. A stale
            # external_destination_id is inert: resolution keys off
            # destination_kind alone.
            if destination_kind is not _KEEP:
                sql += ", destination_kind = ?"
                params.append(destination_kind or KIND_VMR)
            if external_destination_id is not _KEEP:
                sql += ", external_destination_id = ?"
                params.append(external_destination_id)
            if external_mode is not _KEEP:
                sql += ", external_mode = ?"
                params.append(external_mode or None)
            if outside_participant_expected is not _KEEP:
                if not isinstance(outside_participant_expected, bool):
                    raise ValueError("outside_participant_expected must be a boolean")
                sql += ", outside_participant_expected = ?"
                params.append(int(outside_participant_expected))
            if paused is not _KEEP:
                sql += ", paused = ?"
                params.append(1 if paused else 0)
            self.conn.execute(sql + " WHERE id = ?", params + [series_id])
            # 'cancelled' rows go too: materialization rebuilds them at the
            # new time and the `cancellations` rule re-cancels them.
            self.conn.execute(
                "DELETE FROM occurrences WHERE series_id = ? "
                "AND status IN ('pending', 'paused', 'cancelled') AND date >= ?",
                (series_id, today)
            )
            self.db.commit()

    def list_series(self, include_inactive=False):
        """Active series only by default; retired series drive nothing."""
        with self.db.locked():
            cur = self._dict_cursor()
            if include_inactive:
                cur.execute("SELECT * FROM series ORDER BY start_time, name")
            else:
                cur.execute("SELECT * FROM series WHERE active = 1 "
                            "ORDER BY start_time, name")
            return [dict(r) for r in cur.fetchall()]

    def get_series(self, series_id):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT * FROM series WHERE id = ?", (series_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def set_series_paused(self, series_id, paused, today):
        """Pause or unpause a series.

        A paused series stays visible but gets no automated dialling. Future
        pending occurrences become 'paused'; resuming restores 'pending'.
        Returns (occurrences_affected, had_live_occurrence), or None if not
        found or retired.
        """
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT id, active, paused FROM series WHERE id = ?",
                (series_id,)
            )
            row = cur.fetchone()
            if not row or not row[1]:  # not found or retired (active == 0)
                return None

            paused_int = 1 if paused else 0
            self.conn.execute(
                "UPDATE series SET paused = ? WHERE id = ?",
                (paused_int, series_id)
            )

            placeholders = ", ".join("?" for _ in LIVE_OCCURRENCE_STATUSES)
            live = self.conn.execute(
                f"SELECT 1 FROM occurrences WHERE series_id = ? AND status IN "
                f"({placeholders}) LIMIT 1",
                (series_id, *LIVE_OCCURRENCE_STATUSES)
            ).fetchone() is not None

            if paused:
                cur = self.conn.execute(
                    "UPDATE occurrences SET status = 'paused' "
                    "WHERE series_id = ? AND status = 'pending' AND date >= ?",
                    (series_id, today)
                )
            else:
                cur = self.conn.execute(
                    "UPDATE occurrences SET status = 'pending' "
                    "WHERE series_id = ? AND status = 'paused' AND date >= ?",
                    (series_id, today)
                )
            affected = cur.rowcount
            self.db.commit()
            return affected, live

    def deactivate_series(self, series_id, today):
        """Soft delete: retire the series and cancel everything not yet run,
        keeping the row and its fired occurrences (the call log joins to it).

        Anything already on air runs to its end. `today` is the caller's
        local date. Returns (cancelled_count, had_live_occurrence).
        """
        with self.db.locked():
            cur = self.conn.execute(
                "DELETE FROM occurrences WHERE series_id = ? "
                "AND status IN ('pending', 'paused', 'cancelled') AND date >= ?",
                (series_id, today)
            )
            cancelled = cur.rowcount
            placeholders = ", ".join("?" for _ in LIVE_OCCURRENCE_STATUSES)
            live = self.conn.execute(
                f"SELECT 1 FROM occurrences WHERE series_id = ? AND status IN "
                f"({placeholders}) LIMIT 1",
                (series_id, *LIVE_OCCURRENCE_STATUSES)
            ).fetchone() is not None
            self.conn.execute(
                "UPDATE series SET active = 0, deactivated_at = ? WHERE id = ?",
                (today, series_id))
            self.db.commit()
            return cancelled, live

    def reactivate_series(self, series_id):
        """Un-retire a series and clear deactivated_at, which reports read to
        tell exception days from dates after retirement."""
        with self.db.locked():
            self.conn.execute(
                "UPDATE series SET active = 1, deactivated_at = NULL "
                "WHERE id = ?", (series_id,))
            self.db.commit()

    def set_series_source_key(self, series_id, key):
        """Record this series' golden-schedule key; written once, then kept
        stable across exports."""
        with self.db.locked():
            self.conn.execute(
                "UPDATE series SET source_key = ? WHERE id = ?",
                (key or None, series_id))
            self.db.commit()

    # -- VMRs --------------------------------------------------------------

    def insert_vmr(self, name, alias, pin=None, host_view=None,
                   guest_view=None,
                   managed_by_sentinel=True, created_at=None):
        """Declare a VMR. Provisioning is the materializer's job — the row
        lands as 'pending' and the next reconciliation pass creates it."""
        with self.db.locked():
            cur = self.conn.execute(
                "INSERT INTO vmrs (name, alias, pin, host_view, guest_view, "
                "managed_by_sentinel, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, alias, pin or None, host_view or None,
                 guest_view or None,
                 1 if managed_by_sentinel else 0,
                 created_at or datetime.now().isoformat()),
            )
            self.db.commit()
            return cur.lastrowid

    def update_vmr(self, vmr_id, name, pin=_KEEP, host_view=_KEEP,
                   guest_view=_KEEP):
        """Edit a VMR's own settings. The alias is not editable: codecs and
        series dial it, so retire and re-create instead. provision_state is
        kept; the materializer PATCHes the change on its next pass."""
        with self.db.locked():
            sql = "UPDATE vmrs SET name = ?"
            params = [name]
            for column, value in (("pin", pin), ("host_view", host_view),
                                  ("guest_view", guest_view)):
                if value is not _KEEP:
                    sql += f", {column} = ?"
                    params.append(value or None)
            self.conn.execute(sql + " WHERE id = ?", params + [vmr_id])
            self.db.commit()

    def set_vmr_provision_state(self, vmr_id, state, error=None,
                                conference_id=_KEEP):
        """Record what the last reconciliation pass found or did."""
        with self.db.locked():
            sql = "UPDATE vmrs SET provision_state = ?, provision_error = ?"
            params = [state, error or None]
            if conference_id is not _KEEP:
                sql += ", pexip_conference_id = ?"
                params.append(str(conference_id) if conference_id is not None
                              else None)
            self.conn.execute(sql + " WHERE id = ?", params + [vmr_id])
            self.db.commit()

    def list_vmrs(self, include_retired=False):
        with self.db.locked():
            cur = self._dict_cursor()
            if include_retired:
                cur.execute("SELECT * FROM vmrs ORDER BY alias")
            else:
                cur.execute("SELECT * FROM vmrs WHERE active = 1 "
                            "ORDER BY alias")
            return [dict(r) for r in cur.fetchall()]

    def get_vmr(self, vmr_id):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT * FROM vmrs WHERE id = ?", (vmr_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def get_vmr_by_alias(self, alias):
        """Includes retired rows: the alias is UNIQUE, so a caller
        checking "is this alias already spoken for" has to see them."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT * FROM vmrs WHERE alias = ?", (str(alias),))
            row = cur.fetchone()
            return dict(row) if row else None

    def taken_vmr_aliases(self):
        """Every alias anything has claimed: declared VMRs and series, retired
        included. Batch allocators read this once and add to it as they go."""
        with self.db.locked():
            taken = {str(r[0]) for r in self.conn.execute(
                "SELECT alias FROM vmrs")}
            taken |= {str(r[0]) for r in self.conn.execute(
                "SELECT vmr_alias FROM series")}
        return taken

    def next_free_vmr_alias(self, base=CLASS_VMR_ALIAS_BASE):
        """A numeric alias nothing has claimed. Retired aliases are never
        recycled: their conference may still exist on the node."""
        return next_free_alias(self.taken_vmr_aliases(), base)

    def claim_bridged_alias(self, name, alias, host_view=None,
                            previous_name=None, adopt=True):
        """Record a bridged class's conference in `vmrs`; returns the row id.

        The alias on the series row is not a claim (a later edit overwrites
        it while the conference stays on Pexip); a `vmrs` row, even retired,
        keeps the alias out of the free pool.

        `adopt=True` accepts an existing row at the alias (a VMR class moving
        onto an external room keeps its conference); `adopt=False` refuses
        it, for callers whose alias came from the allocator. `previous_name`
        renames the row only while it still carries the class's old name.
        Raises DestinationError if the alias was claimed between the read and
        the insert, or is claimed already and `adopt` is False.
        """
        claimed = self.get_vmr_by_alias(alias)
        if claimed is None:
            try:
                return self.insert_vmr(name, alias, host_view=host_view)
            except sqlite3.IntegrityError as e:
                raise DestinationError(
                    f"VMR alias {alias} was claimed by something else while "
                    f"this class was being saved. Try again.") from e
        if not adopt:
            raise DestinationError(
                f"VMR alias {alias} was chosen as free and claimed by "
                f"something else before this class could be written. "
                f"Try again.")
        if (previous_name is not None and name != previous_name
                and claimed.get("name") == previous_name):
            self.update_vmr(claimed["id"], name)
        return claimed["id"]

    def retire_vmr(self, vmr_id):
        """Soft delete. Deleting the conference on Pexip is the caller's job;
        DB does no network I/O."""
        with self.db.locked():
            self.conn.execute("UPDATE vmrs SET active = 0 WHERE id = ?",
                              (vmr_id,))
            self.db.commit()

    def series_using_alias(self, alias, include_inactive=False):
        """Series that dial this alias, active only by default."""
        with self.db.locked():
            cur = self._dict_cursor()
            sql = "SELECT * FROM series WHERE vmr_alias = ?"
            if not include_inactive:
                sql += " AND active = 1"
            cur.execute(sql + " ORDER BY start_time, name", (str(alias),))
            return [dict(r) for r in cur.fetchall()]

    # -- external destinations registry -----------------------------------

    def list_external_destinations(self):
        """{id: {id, name, destination, kind}} for every registered bridge,
        ordered by name; resolve_series_destination takes this map."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT id, name, destination, kind "
                        "FROM external_destinations "
                        "ORDER BY name COLLATE NOCASE")
            return {r["id"]: dict(r) for r in cur.fetchall()}

    def get_external_destination(self, dest_id):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT id, name, destination, kind "
                        "FROM external_destinations WHERE id = ?", (dest_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def get_external_destination_by_name(self, name):
        """The destination with this name, case-insensitively (the UNIQUE
        index is case-sensitive, so this is also the duplicate pre-check)."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT id, name, destination, kind "
                        "FROM external_destinations "
                        "WHERE name = ? COLLATE NOCASE",
                        ((name or "").strip(),))
            row = cur.fetchone()
            return dict(row) if row else None

    def create_external_destination(self, name, destination,
                                    kind=KIND_EXTERNAL):
        """Register a bridge; returns its id.

        `kind` is floored to KIND_EXTERNAL whatever is passed: a row here is
        never a conference on our node, and storing KIND_VMR would make the
        orchestrator treat the bridge as one. A duplicate name raises
        DestinationError naming the clash; the IntegrityError catch covers
        the race between the check and the insert.
        """
        name = (name or "").strip()
        destination = (destination or "").strip()
        kind = KIND_EXTERNAL
        if not name:
            raise DestinationError("A name for this external room is required.")
        if not destination:
            raise DestinationError(f"{name} needs something to dial.")
        with self.db.locked():
            clash = self.get_external_destination_by_name(name)
            if clash is not None:
                raise DestinationError(
                    f"An external room named {clash['name']} already exists "
                    f"({clash['destination']}).")
            try:
                cur = self.conn.execute(
                    "INSERT INTO external_destinations "
                    "(name, destination, kind) VALUES (?, ?, ?)",
                    (name, destination, kind))
            except sqlite3.IntegrityError as e:
                raise DestinationError(
                    f"An external room named {name} already exists.") from e
            self.db.commit()
            return cur.lastrowid

    def update_external_destination(self, dest_id, destination):
        """Repoint a registered bridge at a new dial string. The name is the
        identity classes resolve by, so it never changes here. A blank dial
        string is refused as create_external_destination refuses it."""
        destination = (destination or "").strip()
        if not destination:
            raise DestinationError("That external room needs something to dial.")
        with self.db.locked():
            self.conn.execute(
                "UPDATE external_destinations SET destination = ? "
                "WHERE id = ?", (destination, dest_id))
            self.db.commit()

    def series_using_external_destination(self, dest_id,
                                          include_inactive=False):
        """Series that dial this registered bridge, active ones by default."""
        with self.db.locked():
            cur = self._dict_cursor()
            sql = ("SELECT * FROM series WHERE destination_kind = ? "
                   "AND external_destination_id = ?")
            if not include_inactive:
                sql += " AND active = 1"
            cur.execute(sql + " ORDER BY start_time, name",
                        (KIND_EXTERNAL, dest_id))
            return [dict(r) for r in cur.fetchall()]

    def delete_external_destination(self, dest_id):
        """Remove a registered bridge, unless an active class still dials it.

        Retired series do not block: history reads the dialled string from
        call_sessions.destination, not from this row.
        """
        with self.db.locked():
            blocking = self.series_using_external_destination(dest_id)
            if blocking:
                names = ", ".join(s["name"] for s in blocking[:3])
                if len(blocking) > 3:
                    names += f", and {len(blocking) - 3} more"
                raise DestinationError(
                    f"That external room is still used by {names}. "
                    f"Delete or repoint those classes first.")
            self.conn.execute(
                "DELETE FROM external_destinations WHERE id = ?", (dest_id,))
            self.db.commit()

    def add_exception_day(self, date_str, reason=""):
        """Record a no-school day and delete its unfired occurrences.

        Materialization only inserts, so existing rows must go here. Returns
        the pending/paused rows removed; hand-cancelled rows for the date are
        removed too but not counted.
        """
        with self.db.locked():
            self.conn.execute(
                "INSERT OR IGNORE INTO exception_days (date, reason) VALUES (?, ?)",
                (date_str, reason)
            )
            cur = self.conn.execute(
                "DELETE FROM occurrences WHERE date = ? AND status IN ('pending', 'paused')",
                (date_str,)
            )
            cancelled = cur.rowcount
            self.conn.execute(
                "DELETE FROM occurrences WHERE date = ? AND status = 'cancelled'",
                (date_str,)
            )
            self.db.commit()
            return cancelled

    def remove_exception_day(self, date_str):
        with self.db.locked():
            self.conn.execute("DELETE FROM exception_days WHERE date = ?", (date_str,))
            self.db.commit()

    # -- District closures -------------------------------------------------
    # These drop the date's unfired rows and let the next materialization
    # pass rebuild them through closures.closure_plan, where the rule lives.

    def _drop_unfired(self, date_str):
        return self.conn.execute(
            "DELETE FROM occurrences WHERE date = ? AND ended_at IS NULL "
            "AND status IN ('pending', 'paused', 'cancelled')",
            (date_str,)).rowcount

    def add_district_closure(self, date_str, district, reason="", until=None):
        """Close one district on one date: all day, or with `until`
        ('HH:MM') only for classes starting before it (a delayed opening).
        An existing closure for the same district and date has its reason
        and until replaced."""
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO district_closures (date, district, reason, until) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(date, district) DO UPDATE SET "
                "reason = excluded.reason, until = excluded.until",
                (date_str, district, reason or "", until or None))
            self._drop_unfired(date_str)
            self.db.commit()

    def remove_district_closure(self, date_str, district):
        """Reopen a district. Returns True if it had been closed."""
        with self.db.locked():
            existed = self.conn.execute(
                "DELETE FROM district_closures WHERE date = ? AND district = ?",
                (date_str, district)).rowcount > 0
            if existed:
                self._drop_unfired(date_str)
            self.db.commit()
            return existed

    def get_district_closures(self, since_date=None):
        """[{date, district, reason, until}], by date then district."""
        with self.db.locked():
            cur = self._dict_cursor()
            sql = "SELECT date, district, reason, until FROM district_closures"
            params = []
            if since_date:
                sql += " WHERE date >= ?"
                params.append(since_date)
            cur.execute(sql + " ORDER BY date, district", params)
            return [dict(r) for r in cur.fetchall()]

    def closures_by_date(self, since_date=None):
        """{date: {district: {"reason", "until"}}} — the shape closure_plan
        takes."""
        out = {}
        for c in self.get_district_closures(since_date):
            out.setdefault(c["date"], {})[c["district"]] = {
                "reason": c["reason"] or "", "until": c["until"] or None}
        return out

    def get_exception_days(self, since_date=None):
        with self.db.locked():
            query = "SELECT date, reason FROM exception_days"
            params = []
            if since_date:
                query += " WHERE date >= ?"
                params.append(since_date)
            query += " ORDER BY date"
            cur = self.conn.execute(query, params)
            return {r[0]: r[1] for r in cur.fetchall()}

    # -- Per-instance cancellation -----------------------------------------
    # The `cancellations` rule is the truth; the occurrence row is its
    # projection, rebuilt on each materialization pass.

    def add_cancellation(self, series_id, date_str, reason="",
                         cancelled_at=None):
        """Call off one class on one date, and mark its occurrence.

        Upserts the reason; `cancelled_at` keeps its first value. Only a
        'pending' or 'paused' occurrence is flipped. Returns the number of
        occurrence rows flipped: 0 or 1.
        """
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO cancellations (series_id, date, reason, "
                "cancelled_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(series_id, date) DO UPDATE SET "
                "reason = excluded.reason",
                (series_id, date_str, reason or "",
                 cancelled_at or datetime.now().isoformat()))
            cur = self.conn.execute(
                "UPDATE occurrences SET status = 'cancelled' "
                "WHERE series_id = ? AND date = ? "
                "AND status IN ('pending', 'paused')",
                (series_id, date_str))
            self.db.commit()
            return cur.rowcount

    def remove_cancellation(self, series_id, date_str,
                            restore_status="pending"):
        """Un-cancel: drop the rule and restore the occurrence to
        `restore_status` (the caller knows whether the series is paused).
        Returns True if a rule existed."""
        with self.db.locked():
            cur = self.conn.execute(
                "DELETE FROM cancellations WHERE series_id = ? AND date = ?",
                (series_id, date_str))
            existed = cur.rowcount > 0
            # A closure's cancellation is left standing.
            self.conn.execute(
                "UPDATE occurrences SET status = ? "
                "WHERE series_id = ? AND date = ? AND status = 'cancelled' "
                "AND closure_cancelled = 0",
                (restore_status, series_id, date_str))
            self.db.commit()
            return existed

    def get_cancellations(self, series_id=None, since_date=None):
        """The cancellation rules as [{series_id, date, reason,
        cancelled_at}], oldest date first."""
        with self.db.locked():
            cur = self._dict_cursor()
            sql = ("SELECT series_id, date, reason, cancelled_at "
                   "FROM cancellations")
            where = []
            params = []
            if series_id is not None:
                where.append("series_id = ?")
                params.append(series_id)
            if since_date:
                where.append("date >= ?")
                params.append(since_date)
            if where:
                sql += " WHERE " + " AND ".join(where)
            cur.execute(sql + " ORDER BY date, series_id", params)
            return [dict(r) for r in cur.fetchall()]

    # -- course import -----------------------------------------------------

    def get_site_destinations(self):
        """{site_key: {destination, kind}} for every site the operator has
        answered for, read whole."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT site_key, destination, kind FROM site_destinations")
            return {r["site_key"]: {"destination": r["destination"],
                                    "kind": r["kind"]}
                    for r in cur.fetchall()}

    def set_site_destination(self, site_key, destination, kind):
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO site_destinations (site_key, destination, kind) "
                "VALUES (?, ?, ?) ON CONFLICT(site_key) DO UPDATE SET "
                "destination = excluded.destination, kind = excluded.kind",
                (site_key, destination, kind))
            self.db.commit()

    def get_imported_series_id(self, course_key):
        """The series a previous import made for this course, or None."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT series_id FROM imported_courses WHERE course_key = ?",
                (course_key,))
            row = cur.fetchone()
            return row[0] if row else None

    def record_imported_course(self, course_key, vmr_alias, series_id):
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO imported_courses (course_key, vmr_alias, series_id) "
                "VALUES (?, ?, ?) ON CONFLICT(course_key) DO UPDATE SET "
                "vmr_alias = excluded.vmr_alias, series_id = excluded.series_id",
                (course_key, str(vmr_alias), series_id))
            self.db.commit()

    def get_occurrences(self, from_date, to_date):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute(
                OCC_SELECT +
                "WHERE o.date >= ? AND o.date <= ? ORDER BY o.date, s.start_time",
                (from_date, to_date)
            )
            return [dict(r) for r in cur.fetchall()]

    def get_pending_occurrences_for_day(self, date_str):
        with self.db.locked():
            cur = self._dict_cursor()
            placeholders = ", ".join("?" for _ in RETAINED_OCCURRENCE_STATUSES)
            # ended_at IS NULL: a torn-down class keeps 'failed'/'degraded',
            # so status alone cannot exclude it.
            cur.execute(
                OCC_SELECT +
                f"WHERE o.date = ? AND o.status IN ({placeholders}) "
                "AND o.ended_at IS NULL "
                "ORDER BY s.start_time",
                (date_str, *RETAINED_OCCURRENCE_STATUSES)
            )
            return [dict(r) for r in cur.fetchall()]

    def get_stale_occurrences(self, before_date):
        """Occurrences from earlier days still in a live state, swept on
        startup and at date rollover."""
        with self.db.locked():
            cur = self._dict_cursor()
            placeholders = ", ".join("?" for _ in RETAINED_OCCURRENCE_STATUSES)
            cur.execute(
                OCC_SELECT +
                f"WHERE o.date < ? AND o.status IN ({placeholders}) "
                "AND o.ended_at IS NULL "
                "ORDER BY o.date, s.start_time",
                (before_date, *RETAINED_OCCURRENCE_STATUSES)
            )
            return [dict(r) for r in cur.fetchall()]

    def add_occurrence(self, series_id, date_str, starts_at_utc=None,
                       ends_at_utc=None, status="pending", closed_rooms=None,
                       closure_note=None, closure_cancelled=False,
                       outside_participant_expected=None):
        """Materialize one occurrence, idempotently: an existing row is never
        changed."""
        with self.db.locked():
            series = self.get_series(series_id) or {}
            if outside_participant_expected is None:
                outside_participant_expected = expects_outside_participant(series)
            if not isinstance(outside_participant_expected, bool):
                raise ValueError("outside_participant_expected must be a boolean")
            self.conn.execute(
                "INSERT INTO occurrences (series_id, date, status, starts_at_utc, "
                "ends_at_utc, closed_rooms, closure_note, closure_cancelled, outside_participant_expected, "
                "vmr_alias, destination_kind, external_destination_id, external_mode, external_sites, "
                "destination_snapshot_source) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'materialized' WHERE NOT EXISTS ("
                "SELECT 1 FROM occurrences WHERE series_id = ? AND date = ?)",
                (series_id, date_str, status, starts_at_utc, ends_at_utc,
                 closed_rooms, closure_note, 1 if closure_cancelled else 0,
                 int(outside_participant_expected), series.get("vmr_alias"),
                 series.get("destination_kind"), series.get("external_destination_id"),
                 series.get("external_mode"), series.get("external_sites"), series_id, date_str)
            )
            self.db.commit()

    def occurrences_without_instants(self):
        """Occurrences missing a stored UTC start or end, with their series'
        local times: (occurrence id, date, start_time, end_time)."""
        with self.db.locked():
            return self.conn.execute(
                "SELECT o.id, o.date, s.start_time, s.end_time "
                "FROM occurrences o JOIN series s ON o.series_id = s.id "
                "WHERE o.starts_at_utc IS NULL OR o.ends_at_utc IS NULL"
            ).fetchall()

    def set_occurrence_instants(self, occurrence_id, starts_at_utc,
                                ends_at_utc):
        with self.db.locked():
            self.conn.execute(
                "UPDATE occurrences SET starts_at_utc = ?, ends_at_utc = ? "
                "WHERE id = ?", (starts_at_utc, ends_at_utc, occurrence_id))
            self.db.commit()

    def update_occurrence_status(self, occurrence_id, status, session_id=_KEEP,
                                 ended_at=None):
        """Set an occurrence's status. session_id is untouched unless passed;
        ended_at, when given, takes the occurrence out of the live set."""
        with self.db.locked():
            if session_id is _KEEP:
                self.conn.execute(
                    "UPDATE occurrences SET status = ? WHERE id = ?",
                    (status, occurrence_id)
                )
            else:
                self.conn.execute(
                    "UPDATE occurrences SET status = ?, session_id = ? WHERE id = ?",
                    (status, session_id, occurrence_id)
                )
            if ended_at is not None:
                self.conn.execute(
                    "UPDATE occurrences SET ended_at = ? WHERE id = ?",
                    (ended_at, occurrence_id)
                )
            self.db.commit()

    def extend_occurrence(self, occurrence_id, starts_at_utc, ends_at_utc,
                          extended_by_sec, current_end, now_fn):
        """Move one occurrence's end instant later.

        Writes both instants, since readers fall back to series wall-clock
        times if either is NULL. Refused once ended_at is set or `now_fn()`
        has reached `current_end` (read under the lock the scheduler's
        snapshot takes), so a teardown in progress always wins.
        """
        with self.db.locked():
            if now_fn() >= current_end:
                return False
            cur = self.conn.execute(
                "UPDATE occurrences SET starts_at_utc = ?, ends_at_utc = ?, "
                "extended_by_sec = ? WHERE id = ? AND ended_at IS NULL "
                "AND extended_by_sec < ?",
                (starts_at_utc, ends_at_utc, extended_by_sec, occurrence_id,
                 extended_by_sec)
            )
            self.db.commit()
            return cur.rowcount == 1

    def claim_occurrence(self, occurrence_id, expect="pending", to="starting"):
        """Set status `to` if it currently equals `expect`; True if claimed.
        The idempotency guard before dial side-effects."""
        with self.db.locked():
            cur = self.conn.execute(
                "UPDATE occurrences SET status = ? WHERE id = ? AND status = ?",
                (to, occurrence_id, expect)
            )
            self.db.commit()
            return cur.rowcount == 1

    # -- the web layer's series save and usage counts (#484) -------------

    def save_series(self, series_id, fields, today):
        """Create (`series_id` None) or edit a series from `fields`, the
        columns as the API validated them; returns the id. An edit
        regenerates future unfired occurrences (`update_series`)."""
        columns = (fields["name"], fields["vmr_alias"], fields["start_time"],
                   fields["end_time"], fields["days_of_week"],
                   fields["start_date"], fields["end_date"],
                   json.dumps(fields["participants"]))
        options = {key: fields[key] for key in (
            "auto_reconnect", "host_view", "destination_kind",
            "external_destination_id", "external_mode", "paused")}
        if "outside_participant_expected" in fields:
            options["outside_participant_expected"] = fields["outside_participant_expected"]
        if "external_sites" in fields:
            options["external_sites"] = fields["external_sites"]
        if series_id is None:
            return self.insert_series(*columns, **options)
        self.update_series(series_id, *columns, today=today, **options)
        return series_id

    def series_count_by_alias(self):
        """{VMR alias: active series dialling it}; blank aliases skipped."""
        counts = {}
        for s in self.list_series():
            alias = (s.get("vmr_alias") or "").strip()
            if alias:
                counts[alias] = counts.get(alias, 0) + 1
        return counts

    def series_count_by_external_destination(self):
        """{external destination id: active external series on it}."""
        counts = {}
        for s in self.list_series():
            if (s.get("destination_kind") or "") != KIND_EXTERNAL:
                continue
            dest_id = s.get("external_destination_id")
            if dest_id is not None:
                counts[dest_id] = counts.get(dest_id, 0) + 1
        return counts
