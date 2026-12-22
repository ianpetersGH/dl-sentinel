"""The call log: one `call_sessions` row per call, one `call_legs` row per
room in it, and the report reads over them."""

from datetime import date

from ..timeutil import get_zone, observation_date
from ..constants import (DEFAULT_DIAL_DIRECTION, NOTE_DROPPED,
                         SESSION_DISCONNECT_FAILED)
from ..destinations import describe
from . import Store
from .schedule import OCC_SELECT


def recorded_drop_count(count, note=None):
    """The saved count, or the lower bound a legacy note still proves.

    A recovered note can also describe a never-joined leg's first join,
    so it does not prove a drop. Redial attempts are not drop episodes.
    """
    if count is not None:
        return count
    return int(NOTE_DROPPED in (note or "")
               or note in ("left early (auto-reconnect off)",
                           "left near end of class"))


class CallStore(Store):
    """`call_sessions` and `call_legs`."""

    # Session states that mean the call may still be up, so a restarting
    # service must take responsibility for them again.
    OPEN_SESSION_STATES = ("connecting", "active", "partial", "failed",
                           SESSION_DISCONNECT_FAILED)

    # -- call log (sessions + legs) ---------------------------------------

    def record_session(self, destination, created_at, state,
                       occurrence_id=None, destination_kind=None,
                       auto_reconnect=True, dial_direction=None, transport="normal",
                       origin_runtime=None):
        """Write a new call_sessions row and return its id. Ids are never
        reused, even after the newest rows are deleted."""
        with self.db.locked():
            cur = self.conn.execute(
                "INSERT INTO call_sessions (destination, created_at, state, "
                "occurrence_id, destination_kind, auto_reconnect, dial_direction, transport, origin_runtime) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (destination, created_at, state, occurrence_id,
                 destination_kind, 1 if auto_reconnect else 0,
                 dial_direction or DEFAULT_DIAL_DIRECTION, transport, origin_runtime)
            )
            self.db.commit()
            return cur.lastrowid

    def update_session_state(self, session_id, state, ended_at=None):
        with self.db.locked():
            self.conn.execute(
                "UPDATE call_sessions SET state = ?, "
                "ended_at = COALESCE(?, ended_at) WHERE id = ?",
                (state, ended_at, session_id)
            )
            self.db.commit()

    def record_owned_session(self, destination, created_at, legs, **fields):
        """Publish a complete call and its occurrence link in one transaction."""
        occurrence_id = fields.get("occurrence_id")
        with self.db.transaction():
            if occurrence_id is not None:
                row = self.conn.execute(
                    "SELECT session_id, ended_at FROM occurrences WHERE id = ?",
                    (occurrence_id,)).fetchone()
                if row and row[1]:
                    raise ValueError("that occurrence already ended")
                if row and row[0] is not None:
                    previous = self.session_detail(row[0])
                    if previous and not previous["ended_at"]:
                        raise ValueError("that occurrence still owns an unfinished call")
            session_id = self.record_session(destination, created_at, "connecting", **fields)
            for leg in legs:
                self.record_leg(session_id, **leg)
            if occurrence_id is not None:
                self.conn.execute(
                    "UPDATE occurrences SET session_id = ?, status = 'starting' WHERE id = ?",
                    (session_id, occurrence_id))
            return session_id

    def retain_cleanup_leg(self, session_id, device_name, **fields):
        """Atomically retain a late call and reopen only its cleanup owner.

        End may have finished before the dial returned an identity. The
        leg and cleanup state must survive together, including on rollback.
        The occurrence's ended_at is deliberately untouched.
        """
        with self.db.transaction():
            self.update_leg(session_id, device_name, **fields)
            self.conn.execute(
                "UPDATE call_sessions SET state = ?, ended_at = NULL WHERE id = ?",
                (SESSION_DISCONNECT_FAILED, session_id))
            self.db.commit()

    def record_leg(self, session_id, device_name, state, school=None,
                   external_destination=None, dial_direction=None,
                   peer_destination=None, peer_role=None):
        """Insert a leg. `school` is frozen at dial time so reports keep their
        history when rooms move. A plain INSERT: a collision must raise."""
        with self.db.locked():
            self.conn.execute(
                "INSERT INTO call_legs "
                "(session_id, device_name, state, school, external_destination, dial_direction, "
                "peer_destination, peer_role, drop_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (session_id, device_name, state, school, external_destination, dial_direction,
                 peer_destination, peer_role)
            )
            self.db.commit()

    _LEG_FIELDS = ("state", "attempts", "codec_call_id", "pexip_participant_id",
                   "pexip_verified", "connected_at", "disconnected_at",
                   "last_error", "note", "max_packet_loss_pct", "quality_flag",
                   "redials", "recovery_exhausted", "external_destination",
                   "dial_direction", "dropped_by_operator", "drop_count",
                   "peer_destination", "peer_role")

    _LEG_BOOL_FIELDS = ("pexip_verified", "recovery_exhausted",
                        "dropped_by_operator")

    def update_leg(self, session_id, device_name, **fields):
        """Write through whichever leg columns were given. Called on every
        leg state change, so it stays a single short statement."""
        columns = [k for k in fields if k in self._LEG_FIELDS]
        if not columns:
            return
        values = []
        for k in columns:
            v = fields[k]
            values.append(int(v) if k in self._LEG_BOOL_FIELDS else v)
        assignments = ", ".join(f"{k} = ?" for k in columns)
        with self.db.locked():
            self.conn.execute(
                f"UPDATE call_legs SET {assignments} "
                "WHERE session_id = ? AND device_name = ?",
                (*values, session_id, device_name)
            )
            self.db.commit()

    def load_open_sessions(self):
        """Sessions that were still running when the process stopped, with
        their legs — what a restarting service has to take back ownership of."""
        with self.db.locked():
            cur = self._dict_cursor()
            placeholders = ", ".join("?" for _ in self.OPEN_SESSION_STATES)
            cur.execute(
                f"SELECT * FROM call_sessions WHERE ended_at IS NULL AND state IN ({placeholders}) "
                "ORDER BY id", self.OPEN_SESSION_STATES)
            sessions = [dict(r) for r in cur.fetchall()]
        for session in sessions:
            session["legs"] = self.session_legs(session["id"])
        return sessions

    def session_detail(self, session_id):
        """One persisted session, including its owned leg identities."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute("SELECT * FROM call_sessions WHERE id = ?", (session_id,))
            row = cur.fetchone()
            if row is None:
                return None
            result = dict(row)
            result["legs"] = self.session_legs(session_id)
            return result

    def newer_codec_owners(self, session_id):
        """Later unfinished claims, including pending or failed sessions after restart."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute(
                "SELECT cs.id, cs.origin_runtime, l.device_name, l.codec_call_id FROM call_sessions cs "
                "JOIN call_legs l ON l.session_id = cs.id "
                "WHERE cs.id > ? AND cs.ended_at IS NULL AND cs.state != 'disconnected' "
                "AND l.state != 'disconnected' "
                "AND l.external_destination IS NULL ORDER BY cs.id",
                (session_id,))
            return [dict(row) for row in cur.fetchall()]

    def room_owners(self, names):
        """Every durable unfinished claim, including an interrupted start."""
        if not names:
            return []
        with self.db.locked():
            cur = self._dict_cursor()
            marks = ",".join("?" for _ in names)
            cur.execute(
                "SELECT cs.id, l.device_name FROM call_sessions cs "
                "JOIN call_legs l ON l.session_id = cs.id "
                "WHERE cs.ended_at IS NULL AND cs.state != 'disconnected' "
                f"AND l.device_name IN ({marks}) AND l.state != 'disconnected' "
                "AND l.external_destination IS NULL", tuple(names))
            return [dict(row) for row in cur.fetchall()]

    def session_legs(self, session_id):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute(
                "SELECT * FROM call_legs WHERE session_id = ? ORDER BY id",
                (session_id,))
            return [dict(r) for r in cur.fetchall()]

    def session_for_occurrence(self, occurrence_id):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute(
                "SELECT * FROM call_sessions WHERE occurrence_id = ? "
                "ORDER BY id DESC LIMIT 1", (occurrence_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def occurrence_detail(self, occurrence_id):
        """One occurrence with the session and per-room legs that ran it."""
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute(OCC_SELECT + "WHERE o.id = ?", (occurrence_id,))
            row = cur.fetchone()
            if row is None:
                return None
            occurrence = dict(row)
        session = self.session_for_occurrence(occurrence_id)
        if session is None and occurrence.get("session_id") is not None:
            with self.db.locked():
                cur = self._dict_cursor()
                cur.execute("SELECT * FROM call_sessions WHERE id = ?",
                            (occurrence["session_id"],))
                found = cur.fetchone()
                session = dict(found) if found else None
        if session:
            label = describe(session.get("destination") or "",
                             session.get("destination_kind"))
            session["destination_label"] = label
        occurrence["session"] = session
        occurrence["legs"] = (self.session_legs(session["id"])
                              if session else [])
        return occurrence

    def leg_failure_counts(self, from_date, to_date):
        """Failed legs by room over a date range, via their occurrence."""
        with self.db.locked():
            cur = self.conn.execute(
                "SELECT l.device_name, COUNT(*) FROM call_legs l "
                "JOIN call_sessions cs ON l.session_id = cs.id "
                "JOIN occurrences o ON cs.occurrence_id = o.id "
                "WHERE o.date >= ? AND o.date <= ? AND l.state = 'failed' "
                "AND l.external_destination IS NULL "
                "GROUP BY l.device_name ORDER BY COUNT(*) DESC",
                (from_date, to_date)
            )
            return cur.fetchall()

    def legs_in_range(self, from_date, to_date, tz=None):
        """Every leg placed in [from_date, to_date] by session created_at,
        ad-hoc calls included, with any occurrence/series context.
        Aware timestamps use tz; legacy naive values keep their recorded date.
        The SQL envelope includes two adjacent dates for opposite offset/day boundaries."""
        tz = tz or get_zone()
        lower = date.fromordinal(max(date.min.toordinal(), date.fromisoformat(from_date).toordinal() - 2))
        upper = date.fromordinal(min(date.max.toordinal(), date.fromisoformat(to_date).toordinal() + 2))
        # '~' sorts after every ISO date/time separator, including the final
        # supported day, without calculating an out-of-range next day.
        rows = self._report_legs("cs.created_at >= ? AND cs.created_at < ?",
                                 (lower.isoformat(), upper.isoformat() + "~"))
        selected = []
        for row in rows:
            day, basis = observation_date(row["session_created_at"], tz)
            if day is not None and from_date <= day <= to_date:
                row.update(session_date=day, session_time_basis=basis)
                selected.append(row)
        return selected

    def legs_for_occurrences(self, occurrence_ids):
        """Room legs for these scheduled classes, regardless of dial date.

        A session may be created before midnight for a class starting after it.
        Chunk IDs below the conservative SQLite parameter limit.
        """
        ids = list(dict.fromkeys(occurrence_ids))
        rows = []
        for start in range(0, len(ids), 900):
            batch = ids[start:start + 900]
            placeholders = ",".join("?" for _ in batch)
            rows.extend(self._report_legs(f"cs.occurrence_id IN ({placeholders})", batch))
        return rows

    def _report_legs(self, predicate, params):
        with self.db.locked():
            cur = self._dict_cursor()
            cur.execute(
                "SELECT l.*, cs.occurrence_id, cs.destination, "
                "cs.destination_kind, cs.created_at as session_created_at, "
                "cs.ended_at as session_ended_at, cs.state as session_state, "
                "o.date as occurrence_date, "
                "o.series_id, o.starts_at_utc, o.ends_at_utc, "
                "s.name as series_name, s.end_time as series_end_time "
                "FROM call_legs l "
                "JOIN call_sessions cs ON l.session_id = cs.id "
                "LEFT JOIN occurrences o ON cs.occurrence_id = o.id "
                "LEFT JOIN series s ON o.series_id = s.id "
                f"WHERE {predicate} "
                # External participants are not our rooms; keep them out of
                # room, usage and quality reports.
                "AND l.external_destination IS NULL "
                "ORDER BY cs.created_at, l.id",
                params,
            )
            return [dict(r) for r in cur.fetchall()]
