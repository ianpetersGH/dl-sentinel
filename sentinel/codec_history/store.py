"""The codec config history tables (#537): one row per distinct config a
room has had, and one row of check dates per room.

A version is written only when a room's content changes, so a routine
nightly read that finds the same config writes no copy. The text is the
flattened `xConfiguration` lines under the `# product`/`# version`/
`# serial` header, zlib-compressed.
"""

import zlib

SCHEMA = """
CREATE TABLE IF NOT EXISTS codec_config_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room TEXT NOT NULL,
    -- 'baseline' (a shipped codec_configs/ file) or 'read' (a live read).
    source TEXT NOT NULL,
    -- When this content was first seen, and when a read last found it.
    captured_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    -- sha256 over the identity and the non-volatile settings.
    content_hash TEXT NOT NULL,
    product TEXT,
    version TEXT,
    serial TEXT,
    setting_count INTEGER NOT NULL,
    body BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_codec_config_versions_room
    ON codec_config_versions(room, id);

-- Per-room check state. New observations are UTC; naive legacy times remain.
CREATE TABLE IF NOT EXISTS codec_config_rooms (
    room TEXT PRIMARY KEY,
    baseline_version_id INTEGER,
    -- When the baseline content was captured, and the file it came from.
    baseline_set_at TEXT,
    baseline_source TEXT,
    -- The version the last successful read found.
    latest_version_id INTEGER,
    last_attempt TEXT,
    -- The last successful read ("backed up").
    last_read_ok TEXT,
    -- The last successful read that matched the baseline.
    last_confirmed_unchanged TEXT,
    -- When a read last found content different from the version before.
    last_changed TEXT,
    -- Why the last attempt failed; NULL after a successful read.
    last_error TEXT
);
"""

ROOM_FIELDS = (
    "baseline_version_id", "baseline_set_at", "baseline_source",
    "latest_version_id", "last_attempt", "last_read_ok",
    "last_confirmed_unchanged", "last_changed", "last_error",
)

VERSION_COLUMNS = ("id", "room", "source", "captured_at", "last_seen_at",
                   "content_hash", "product", "version", "serial",
                   "setting_count")


def pack(text):
    return zlib.compress(text.encode("utf-8"), 6)


def unpack(blob):
    return zlib.decompress(blob).decode("utf-8")


class CodecConfigStore:
    """Statements over the two tables; every method holds the DB lock."""

    def __init__(self, db):
        self.db = db
        db.register_schema(SCHEMA)

    def _rows(self, sql, params=()):
        with self.db.locked():
            cur = self.db.dict_cursor()
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    # -- rooms ----------------------------------------------------------

    def rooms(self):
        """{room: state dict} for every room with a row."""
        return {row["room"]: row
                for row in self._rows("SELECT * FROM codec_config_rooms")}

    def room(self, name):
        rows = self._rows("SELECT * FROM codec_config_rooms WHERE room = ?",
                          (name,))
        return rows[0] if rows else None

    def update_room(self, name, **fields):
        """Upsert `fields` (a subset of ROOM_FIELDS) onto the room's row."""
        unknown = set(fields) - set(ROOM_FIELDS)
        if unknown:
            raise ValueError(f"unknown room field(s): {sorted(unknown)}")
        with self.db.locked() as conn:
            conn.execute("INSERT OR IGNORE INTO codec_config_rooms (room) "
                         "VALUES (?)", (name,))
            if fields:
                columns = ", ".join(f"{key} = ?" for key in fields)
                conn.execute(
                    f"UPDATE codec_config_rooms SET {columns} WHERE room = ?",
                    (*fields.values(), name))
            self.db.commit()

    # -- versions -------------------------------------------------------

    def add_version(self, room, source, at, content_hash, product, version,
                    serial, setting_count, text):
        with self.db.locked() as conn:
            cur = conn.execute(
                "INSERT INTO codec_config_versions (room, source, captured_at, "
                "last_seen_at, content_hash, product, version, serial, "
                "setting_count, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (room, source, at, at, content_hash, product, version, serial,
                 setting_count, pack(text)))
            self.db.commit()
            return cur.lastrowid

    def touch_version(self, version_id, at):
        with self.db.locked() as conn:
            conn.execute("UPDATE codec_config_versions SET last_seen_at = ? "
                         "WHERE id = ?", (at, version_id))
            self.db.commit()

    def version(self, version_id, with_text=True):
        """One version as a dict (with its `text` unless told not to)."""
        columns = ", ".join(VERSION_COLUMNS + (("body",) if with_text else ()))
        rows = self._rows(
            f"SELECT {columns} FROM codec_config_versions WHERE id = ?",
            (version_id,))
        if not rows:
            return None
        row = rows[0]
        if with_text:
            row["text"] = unpack(row.pop("body"))
        return row

    def versions(self, room, with_text=False):
        """A room's versions, oldest first."""
        columns = ", ".join(VERSION_COLUMNS + (("body",) if with_text else ()))
        rows = self._rows(
            f"SELECT {columns} FROM codec_config_versions WHERE room = ? "
            "ORDER BY id", (room,))
        if with_text:
            for row in rows:
                row["text"] = unpack(row.pop("body"))
        return rows
