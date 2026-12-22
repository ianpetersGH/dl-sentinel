"""The database's domain stores: thin classes over the one `DB`.

`DB` owns the connection, the lock, the schema and the migrations; each
store owns the statements for one domain and reaches the connection through
it. Callers write `db.schedule.list_series()`, `db.fleet.record_poll(...)`,
`db.calls.session_legs(...)`, `db.alerts.active_alerts()`.
"""

from datetime import datetime, timedelta


def next_day_str(date_str):
    return (datetime.strptime(date_str, "%Y-%m-%d")
            + timedelta(days=1)).strftime("%Y-%m-%d")


class Store:
    """One domain's statements over the shared `DB`. Every public method
    holds `db.locked()` for its full duration, as the DB's own do."""

    def __init__(self, db):
        self.db = db

    @property
    def conn(self):
        return self.db.conn

    def _dict_cursor(self):
        return self.db.dict_cursor()
