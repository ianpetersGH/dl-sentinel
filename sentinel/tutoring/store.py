"""The tutoring monitor's tables and every query against them.

``tutoring_sessions`` holds the schedule and what the monitor observed;
``tutoring_segments`` holds anonymous join/leave intervals, with no column a
participant's identity could be written to. Neither refers to a DL table.
Every statement takes the shared `DB` lock (`db.locked()`). Instants are aware UTC via
`store_utc`; `date`/`start_time`/`end_time` stay local wall clock.
"""

from datetime import datetime

from ..timeutil import get_zone, parse_local, store_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS tutoring_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_start TEXT NOT NULL,             -- the CSV header's Monday
    date TEXT NOT NULL,                   -- local YYYY-MM-DD
    start_time TEXT NOT NULL,             -- local 24-hour HH:MM
    end_time TEXT NOT NULL,
    starts_at_utc TEXT NOT NULL,          -- the window as aware UTC instants
    ends_at_utc TEXT NOT NULL,
    course TEXT NOT NULL,
    district TEXT NOT NULL DEFAULT '',    -- the student's school district
    tutor_name TEXT NOT NULL DEFAULT '',  -- staff schedule metadata
    tutor_email TEXT NOT NULL DEFAULT '', -- the tutor's Zoom account
    meeting_id TEXT NOT NULL,             -- numeric; never a passcode
    source_row INTEGER,
    imported_at TEXT,
    -- What the monitor has observed. Counts and times only.
    state TEXT NOT NULL DEFAULT 'scheduled',
    state_detail TEXT,
    actual_start_utc TEXT,                -- the overlapping meeting's start
    actual_end_utc TEXT,                  -- ...and end
    start_delay_sec INTEGER,              -- actual - scheduled; negative = early
    participants_now INTEGER,
    peak_participants INTEGER,
    distinct_participants INTEGER,
    together_sec INTEGER,                 -- seconds in the window with 2+ in
    last_polled_at TEXT,
    report_attempted_at TEXT,
    finalized_at TEXT,
    UNIQUE (date, start_time, end_time, course, meeting_id)
);
CREATE INDEX IF NOT EXISTS idx_tutoring_sessions_week
    ON tutoring_sessions(week_start);
CREATE INDEX IF NOT EXISTS idx_tutoring_sessions_date
    ON tutoring_sessions(date);
CREATE TABLE IF NOT EXISTS tutoring_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    joined_at_utc TEXT NOT NULL,
    left_at_utc TEXT                      -- NULL: still in the meeting
);
CREATE INDEX IF NOT EXISTS idx_tutoring_segments_session
    ON tutoring_segments(session_id);
"""

# The only columns the monitor may write.
OBSERVATION_FIELDS = (
    "state", "state_detail", "actual_start_utc", "actual_end_utc",
    "start_delay_sec", "participants_now", "peak_participants",
    "distinct_participants", "together_sec", "last_polled_at",
    "report_attempted_at", "finalized_at",
)
_SCHEDULE_FIELDS = ("district", "tutor_name", "tutor_email", "source_row",
                    "imported_at")

# Columns added after the tables were first created: (table, column, DDL).
_MIGRATIONS = (
    ("tutoring_sessions", "together_sec",
     "ALTER TABLE tutoring_sessions ADD COLUMN together_sec INTEGER"),
    ("tutoring_sessions", "district",
     "ALTER TABLE tutoring_sessions ADD COLUMN district TEXT NOT NULL "
     "DEFAULT ''"),
)


class TutoringStore:
    def __init__(self, db):
        self.db = db
        db.register_schema(SCHEMA, _MIGRATIONS)

    # -- reads ----------------------------------------------------------

    def _rows(self, sql, params=()):
        with self.db.locked():
            cur = self.db.dict_cursor()
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def sessions_between(self, from_date, to_date):
        """Sessions dated from_date..to_date inclusive, in time order."""
        return self._rows(
            "SELECT * FROM tutoring_sessions WHERE date >= ? AND date <= ? "
            "ORDER BY date, start_time, course, id", (from_date, to_date))

    def sessions_for_week(self, week_start):
        return self._rows(
            "SELECT * FROM tutoring_sessions WHERE week_start = ? "
            "ORDER BY date, start_time, course, id", (week_start,))

    def get_session(self, session_id):
        rows = self._rows("SELECT * FROM tutoring_sessions WHERE id = ?",
                          (session_id,))
        return rows[0] if rows else None

    def segments(self, session_id):
        return self._rows(
            "SELECT joined_at_utc, left_at_utc FROM tutoring_segments "
            "WHERE session_id = ? ORDER BY joined_at_utc, id", (session_id,))

    def weeks(self):
        """Every imported week with its session count."""
        return self._rows(
            "SELECT week_start, COUNT(*) AS sessions, MIN(date) AS first_date,"
            " MAX(date) AS last_date, MAX(imported_at) AS imported_at "
            "FROM tutoring_sessions GROUP BY week_start ORDER BY week_start")

    def unfinalized_since(self, from_date):
        """Sessions the monitor still has work for: not finalised, dated
        from_date or later."""
        return self._rows(
            "SELECT * FROM tutoring_sessions WHERE finalized_at IS NULL "
            "AND date >= ? ORDER BY starts_at_utc, id", (from_date,))

    # -- import ---------------------------------------------------------

    def plan_import(self, parsed_sessions, weeks_in_file=()):
        """{week_start: {"added", "kept", "removed"}} for a commit, without
        writing. `weeks_in_file` adds weeks the file covers with no session.
        """
        weeks = {}
        incoming = {week: set() for week in weeks_in_file}
        for s in parsed_sessions:
            incoming.setdefault(s.week_start, set()).add(s.key())
        for week, keys in incoming.items():
            existing = {self._key(r) for r in self.sessions_for_week(week)}
            weeks[week] = {"added": len(keys - existing),
                           "kept": len(keys & existing),
                           "removed": len(existing - keys)}
        return weeks

    @staticmethod
    def _key(row):
        return (row["date"], row["start_time"], row["end_time"],
                row["course"], row["meeting_id"])

    def replace_weeks(self, parsed_sessions, timezone_name, now=None,
                      weeks_in_file=()):
        """Commit, in one transaction: the file's weeks become exactly the
        file's sessions; other weeks are left alone.

        A session matching an existing row on (date, start, end, course,
        meeting id) keeps its row and observations, so a mid-week re-import
        never wipes attendance.
        """
        tz = get_zone(timezone_name)
        stamp = (now or datetime.now()).isoformat()
        by_week = {week: [] for week in weeks_in_file}
        for s in parsed_sessions:
            by_week.setdefault(s.week_start, []).append(s)
        counts = {}
        with self.db.transaction() as conn:
            for week, sessions in sorted(by_week.items()):
                cur = self.db.dict_cursor()
                cur.execute("SELECT id, date, start_time, end_time, course,"
                            " meeting_id FROM tutoring_sessions "
                            "WHERE week_start = ?", (week,))
                existing = {self._key(r): r["id"] for r in cur.fetchall()}
                wanted = {s.key(): s for s in sessions}
                gone = [existing[k] for k in existing if k not in wanted]
                for session_id in gone:
                    conn.execute("DELETE FROM tutoring_segments "
                                 "WHERE session_id = ?", (session_id,))
                    conn.execute("DELETE FROM tutoring_sessions "
                                 "WHERE id = ?", (session_id,))
                added = kept = 0
                for key, s in wanted.items():
                    if key in existing:
                        conn.execute(
                            "UPDATE tutoring_sessions SET district = ?, "
                            "tutor_name = ?, tutor_email = ?, "
                            "source_row = ?, imported_at = ? WHERE id = ?",
                            (s.district, s.tutor_name, s.tutor_email,
                             s.row, stamp, existing[key]))
                        kept += 1
                        continue
                    start, _ = parse_local(s.date, s.start_time, tz)
                    end, _ = parse_local(s.date, s.end_time, tz)
                    conn.execute(
                        "INSERT INTO tutoring_sessions (week_start, date,"
                        " start_time, end_time, starts_at_utc, ends_at_utc,"
                        " course, district, tutor_name, tutor_email,"
                        " meeting_id, source_row, imported_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (s.week_start, s.date, s.start_time, s.end_time,
                         store_utc(start), store_utc(end), s.course,
                         s.district, s.tutor_name, s.tutor_email, s.meeting_id,
                         s.row, stamp))
                    added += 1
                counts[week] = {"added": added, "kept": kept,
                                "removed": len(gone)}
        return counts

    def delete_week(self, week_start):
        """Remove one week's sessions and their segments. Returns how many
        sessions went."""
        with self.db.locked() as conn:
            conn.execute(
                "DELETE FROM tutoring_segments WHERE session_id IN "
                "(SELECT id FROM tutoring_sessions WHERE week_start = ?)",
                (week_start,))
            cur = conn.execute(
                "DELETE FROM tutoring_sessions WHERE week_start = ?",
                (week_start,))
            self.db.commit()
            return cur.rowcount

    # -- observations ---------------------------------------------------

    def update_observation(self, session_id, **fields):
        """Write observation columns only; anything else is a bug."""
        unknown = set(fields) - set(OBSERVATION_FIELDS)
        if unknown:
            raise ValueError(f"not observation fields: {sorted(unknown)}")
        if not fields:
            return
        names = sorted(fields)
        with self.db.locked() as conn:
            conn.execute(
                "UPDATE tutoring_sessions SET "
                + ", ".join(f"{n} = ?" for n in names) + " WHERE id = ?",
                [fields[n] for n in names] + [session_id])
            self.db.commit()

    def replace_segments(self, session_id, segments, from_utc=None):
        """Store a session's (joined_at, left_at) segments. With `from_utc`,
        only segments joined at or after it are replaced."""
        rows = [(session_id, store_utc(joined),
                 store_utc(left) if left is not None else None)
                for joined, left in segments]
        with self.db.locked() as conn:
            if from_utc is None:
                conn.execute("DELETE FROM tutoring_segments "
                             "WHERE session_id = ?", (session_id,))
            else:
                conn.execute("DELETE FROM tutoring_segments WHERE "
                             "session_id = ? AND joined_at_utc >= ?",
                             (session_id, store_utc(from_utc)))
            conn.executemany(
                "INSERT INTO tutoring_segments (session_id, joined_at_utc, "
                "left_at_utc) VALUES (?, ?, ?)", rows)
            self.db.commit()

    def close_open_segments(self, session_id, at):
        """The meeting is no longer live: nobody is still in it."""
        with self.db.locked() as conn:
            conn.execute(
                "UPDATE tutoring_segments SET left_at_utc = ? "
                "WHERE session_id = ? AND left_at_utc IS NULL",
                (store_utc(at), session_id))
            self.db.commit()
