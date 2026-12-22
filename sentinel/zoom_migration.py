"""Reviewed schedule switches with durable, non-retrying Zoom creation.

A create's result can be lost after Zoom accepted it. The committed `creating`
intent is therefore never retried: reconcile a meeting id, or explicitly attest
that the operator checked the account and no meeting was created. Created
resources stay in the journal, including after rollback or abandonment.
"""

import json
import hashlib
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from .constants import LIVE_OCCURRENCE_STATUSES
from .destinations import DestinationError, destination_keys, parse_zoom_crc
from .schedule_export import fingerprint
from .series import save_series
from .timeutil import local_today
from .zoom_meetings import meeting_request


class MigrationError(ValueError):
    """A reviewed migration cannot safely proceed."""


class MigrationConflict(MigrationError):
    """Refresh/reconcile the plan before doing anything further."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _positive_id(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**63 - 1:
        raise MigrationError(f"{name} must be a positive integer no greater than 9223372036854775807.")
    return value


def _utf8(value, name):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise MigrationError(f"{name} must contain valid UTF-8 text.") from None


def _fields(series):
    fields = dict(series)
    fields["participants"] = json.loads(series["participants"])
    for key in ("outside_participant_expected", "auto_reconnect", "paused"):
        fields[key] = bool(fields[key])
    return fields


class ZoomMigration:
    def __init__(self, db, config, meetings, materialize=None):
        self.db, self.config, self.meetings = db, config, meetings
        self.materialize = materialize
        # Do not hold a SQLite transaction across Zoom I/O. This guard also
        # prevents reconciliation while this process's POST is still in flight.
        self._operation_lock = threading.Lock()

    @contextmanager
    def _exclusive(self):
        if not self._operation_lock.acquire(blocking=False):
            raise MigrationConflict("A migration operation is still running; read its status and wait.")
        try:
            yield
        finally:
            self._operation_lock.release()

    def _read(self, token):
        with self.db.locked():
            row = self.db.conn.execute("SELECT data FROM zoom_migrations WHERE token = ?", (token,)).fetchone()
            if row is None:
                raise MigrationError("Unknown Zoom migration.")
            return json.loads(row[0])

    def _bound_zoom(self):
        # Real ZoomMeetings snapshots config before selecting its client.
        # Injected fake clients have no live configuration or network fallback.
        bound = self.meetings.snapshot() if hasattr(self.meetings, "snapshot") else self.meetings
        zoom = bound.config.zoom if hasattr(bound, "config") else self.config.zoom
        credentials = [zoom.account_id, zoom.client_id, zoom.client_secret]
        context = {"account_id": zoom.account_id,
                   "credential_fingerprint": hashlib.sha256(json.dumps(credentials).encode()).hexdigest()}
        return bound, context

    @staticmethod
    def _same_origin_account(record, context):
        origin = record.get("origin_zoom_context")
        if origin is not None and origin["account_id"] != context["account_id"]:
            raise MigrationConflict("This migration owns a resource on a different Zoom account. "
                                    "Restore the originating account before recovery or refreshing its meeting.")

    def _write(self, record, event):
        record.setdefault("events", []).append({"at": _now(), "event": event})
        self.db.conn.execute(
            "INSERT INTO zoom_migrations (token, series_id, state, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(token) DO UPDATE SET state = excluded.state, data = excluded.data",
            (record["token"], record["series_id"], record["state"], json.dumps(record)))
        self.db.commit()

    def get(self, token):
        record = self._read(token)
        if record["state"] in ("creating", "uncertain"):
            record["recovery"] = ("Do not create another meeting. Check the host's Zoom account, then "
                                  "reconcile the exact meeting id, or confirm no meeting was created.")
        record["resource_policy"] = ("Meetings and destination records are retained after rollback or "
                                     "abandonment. The journal identifies them for operator cleanup.")
        return record

    def journal(self, *, before=None, limit=100):
        """Recover references after a browser loss without loading every plan."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise MigrationError("limit must be an integer from 1 to 200.")
        if before is not None:
            _positive_id(before, "before")
        with self.db.locked():
            rows = self.db.conn.execute(
                "SELECT rowid, data FROM zoom_migrations WHERE (? IS NULL OR rowid < ?) "
                "ORDER BY rowid DESC LIMIT ?", (before, before, limit + 1)).fetchall()
        entries = []
        for _, data in rows[:limit]:
            record = json.loads(data)
            meeting = record.get("meeting")
            entries.append({"token": record["token"], "series_id": record["series_id"],
                            "series_name": record["plan"]["before"]["name"], "state": record["state"],
                            "meeting_id": meeting.get("meeting_id") if isinstance(meeting, dict) else None,
                            "updated_at": record["events"][-1]["at"]})
        return {"migrations": entries, "next_before": rows[limit - 1][0] if len(rows) > limit else None}

    def _series(self, series_id):
        series = self.db.schedule.get_series(series_id)
        if not series or not series["active"]:
            raise MigrationConflict("The series is missing or retired.")
        placeholders = ",".join("?" for _ in LIVE_OCCURRENCE_STATUSES)
        live = self.db.conn.execute(
            f"SELECT id FROM occurrences WHERE series_id = ? AND ended_at IS NULL "
            f"AND status IN ({placeholders}) LIMIT 1", (series_id, *LIVE_OCCURRENCE_STATUSES)).fetchone()
        # Persisted call ownership can outlive the occurrence's status after
        # an interrupted start/end. Refuse that too.
        owned = self.db.conn.execute(
            "SELECT c.id FROM call_sessions c JOIN occurrences o ON o.id = c.occurrence_id "
            "WHERE o.series_id = ? AND c.ended_at IS NULL LIMIT 1", (series_id,)).fetchone()
        if live or owned:
            raise MigrationConflict("This series still owns a live or unfinished call. Finish cleanup first.")
        return series

    def _resources(self, series):
        vmr = self.db.schedule.get_vmr_by_alias(series.get("vmr_alias") or "")
        if vmr:
            vmr = {key: vmr[key] for key in ("id", "alias", "name", "pin", "host_view", "guest_view",
                                            "active", "managed_by_sentinel")}
        return {"vmr": vmr,
                "external": self.db.schedule.get_external_destination(series.get("external_destination_id"))}

    def _target(self, before, outside):
        return {**before, "vmr_alias": "", "destination_kind": "external",
                "external_destination_id": None, "external_mode": "direct",
                "external_sites": None, "outside_participant_expected": int(outside)}

    def _plan(self, record, before):
        after = self._target(before, record["outside_participant_expected"])
        meeting = record.get("meeting")
        destination = None
        if meeting:
            matches = [d for d in self.db.schedule.list_external_destinations().values()
                       if d["destination"] == meeting["crc"]]
            destination = next((d for d in matches if d["id"] == record.get("reuse_destination_id")),
                               matches[0] if matches else None)
        after["external_destination_id"] = destination["id"] if destination else None
        warnings = list((meeting or {}).get("warnings") or [])
        if before.get("external_sites"):
            warnings.append("Pexip will stop dialing the listed outside sites. They must join this Zoom meeting.")
        return {"token": record["token"], "series_id": before["id"], "before": before,
                "after": after, "before_resources": self._resources(before),
                "base_fingerprint": fingerprint(self.db),
                "meeting_request": record.get("create"), "meeting": meeting,
                "destination": destination, "destination_name": record["destination_name"],
                "warnings": warnings, "zoom_context": record["zoom_context"]}

    def _check_plan(self, record, plan, zoom_context=None):
        if not isinstance(plan, dict) or plan != record.get("plan"):
            raise MigrationConflict("The exact current reviewed plan is required; read or refresh it again.")
        if zoom_context is not None and zoom_context != record.get("zoom_context"):
            raise MigrationConflict("The Zoom account or credentials changed since review. Refresh and review the plan again.")
        before = self._series(record["series_id"])
        if before != plan["before"] or fingerprint(self.db) != plan["base_fingerprint"]:
            raise MigrationConflict("The schedule changed since this plan. Refresh and review it again.")

    def prepare(self, body):
        sid = _positive_id(body.get("series_id"), "series_id")
        outside = body.get("outside_participant_expected")
        if not isinstance(outside, bool):
            raise MigrationError("An explicit outside_participant_expected boolean is required.")
        modes = [key for key in ("create", "meeting_id", "reuse_destination_id") if body.get(key) is not None]
        if len(modes) != 1:
            raise MigrationError("Choose exactly one of create, meeting_id, or reuse_destination_id.")
        if modes[0] == "reuse_destination_id":
            _positive_id(body["reuse_destination_id"], "reuse_destination_id")
        with self._exclusive():
            meetings, zoom_context = self._bound_zoom()
            with self.db.transaction():
                before = self._series(sid)
                self._no_open_migration(sid)
                if before.get("external_sites") and body.get("outside_sites_ready") is not True:
                    raise MigrationError("Review the existing outside sites and confirm outside_sites_ready first.")
                name = body.get("destination_name", f"{before['name']} Zoom")
                if not isinstance(name, str) or not name.strip() or len(name) > 120:
                    raise MigrationError("destination_name must be a nonempty string of at most 120 characters.")
                _utf8(name, "destination_name")
                record = {"token": secrets.token_hex(16), "series_id": sid, "state": "planned",
                          "outside_participant_expected": outside, "destination_name": name.strip(),
                          "zoom_context": zoom_context,
                          "create": body.get("create"), "created_meeting": False,
                          "reuse_destination_id": body.get("reuse_destination_id")}
                meeting_id = body.get("meeting_id")
                if modes[0] == "reuse_destination_id":
                    dest = self.db.schedule.get_external_destination(body["reuse_destination_id"])
                    if not dest:
                        raise MigrationError("That external destination does not exist.")
                    meeting_id = parse_zoom_crc(dest["destination"])["meeting_id"]
                if record["create"] is not None:
                    host, payload = meeting_request(record["create"], self.config.timezone, local_today(self.config.timezone))
                    _utf8(host, "host_email")
                    _utf8(payload["topic"], "topic")
                    if record["create"].get("recurring") is not True:
                        raise MigrationError("Migration creates recurring meetings; the series owns the dates and times.")
                    if self.db.schedule.get_external_destination_by_name(record["destination_name"]):
                        raise MigrationError("Choose a destination name that is not already registered.")
            # GET verifies ownership and room settings without creating anything.
            if meeting_id is not None:
                record["meeting"] = self._meeting(meeting_id, meetings)
                record["origin_zoom_context"] = zoom_context
                record["state"] = "meeting_ready"
            with self.db.transaction():
                if self._series(sid) != before or self._bound_zoom()[1] != zoom_context:
                    raise MigrationConflict("The series changed during preparation; prepare again.")
                self._no_open_migration(sid)
                record["plan"] = self._plan(record, before)
                self._write(record, "prepared")
            return self.get(record["token"])

    def _no_open_migration(self, sid):
        existing = self.db.conn.execute(
            "SELECT token FROM zoom_migrations WHERE series_id = ? AND state NOT IN "
            "('rolled_back', 'abandoned', 'no_meeting') LIMIT 1", (sid,)).fetchone()
        if existing:
            raise MigrationConflict(f"This series already has migration {existing[0]}; recover or roll it back first.")

    def _meeting(self, meeting_id, meetings):
        meeting = meetings.get(meeting_id)
        self._validate_meeting(meeting)
        return meeting

    @staticmethod
    def _validate_meeting(meeting):
        if not isinstance(meeting, dict) or not meeting.get("crc") or not meeting.get("meeting_id"):
            raise MigrationError("Zoom did not provide a usable meeting identity and room dial string.")
        parsed = parse_zoom_crc(meeting["crc"])
        if parsed["meeting_id"] != str(meeting["meeting_id"]):
            raise MigrationError("Zoom's meeting identity and room dial string disagree.")
        if not meeting.get("recurring"):
            raise MigrationError("Use a recurring Zoom meeting for this migration.")

    def apply(self, token, plan, acknowledge_warnings=False):
        with self._exclusive():
            meetings, zoom_context = self._bound_zoom()
            with self.db.transaction():
                record = self._read(token)
                if record["state"] == "applied":
                    return self.get(token)
                if record["state"] not in ("planned", "meeting_ready"):
                    raise MigrationConflict("This operation cannot be retried. Read its recovery instructions.")
                self._check_plan(record, plan, zoom_context)
                if plan["warnings"] and acknowledge_warnings is not True:
                    raise MigrationError("Review and acknowledge every returned warning before applying.")
                creating = record["state"] == "planned"
                if creating:
                    record["state"] = "creating"
                    record["origin_zoom_context"] = zoom_context
                    self._write(record, "create intent committed; automatic retry forbidden")
            if creating:
                try:
                    meeting = meetings.create(record["create"])
                except Exception:
                    with self.db.transaction():
                        record["state"] = "uncertain"
                        self._write(record, "Zoom create returned no reliable result; reconcile manually")
                    return self.get(token)
                # Save even a malformed result so the remote resource is not
                # lost. Validation failures become reconciliation work.
                with self.db.transaction():
                    record["meeting"] = meeting
                    record.setdefault("remote_results", []).append(meeting)
                    record["created_meeting"] = True
                    record["state"] = "uncertain"
                    self._write(record, "Zoom create result retained")
                try:
                    self._validate_meeting(meeting)
                except (MigrationError, DestinationError):
                    return self.get(token)
                with self.db.transaction():
                    record["state"] = "meeting_ready"
                    # Preserve the reviewed before/fingerprint. Concurrent
                    # edits require explicit refresh, never implicit adoption.
                    record["plan"] = {**self._plan(record, plan["before"]),
                                      "base_fingerprint": plan["base_fingerprint"],
                                      "before_resources": plan["before_resources"]}
                    self._write(record, "meeting ready; review returned settings before switching")
                return self.get(token)
            current_meeting = self._meeting(record["meeting"]["meeting_id"], meetings)
            if any(current_meeting.get(key) != record["meeting"].get(key)
                   for key in ("crc", "recurring", "host_email", "settings_applied", "warnings")):
                raise MigrationConflict("The Zoom meeting changed since review. Refresh and review the plan again.")
            with self.db.transaction():
                # Zoom calls have no DB lock; revalidate before the switch.
                record = self._read(token)
                self._check_plan(record, plan, zoom_context)
                destination = plan["destination"]
                if destination is None:
                    dest_id = self.db.schedule.create_external_destination(
                        record["destination_name"], record["meeting"]["crc"])
                    destination = self.db.schedule.get_external_destination(dest_id)
                    record["created_destination"] = destination
                target = {**plan["after"], "external_destination_id": destination["id"]}
                save_series(self.db, _fields(target), today=local_today(self.config.timezone),
                            series_id=record["series_id"], existing=plan["before"],
                            destination_keys=destination_keys(target))
                record["state"] = "applied"
                record["applied_series"] = self.db.schedule.get_series(record["series_id"])
                record["rollback_plan"] = self._rollback_plan(record)
                self._write(record, "schedule switched; remote resources retained")
            self._materialize(record)
            return self.get(token)

    def _materialize(self, record):
        if not self.materialize:
            return
        try:
            self.materialize()
        except Exception:
            with self.db.transaction():
                record["followup_warning"] = "Schedule committed, but materialization failed; retry reconciliation."
                self._write(record, "postcommit materialization failed")

    def reconcile(self, token, *, meeting_id=None, no_meeting_created=False):
        if bool(meeting_id) == bool(no_meeting_created):
            raise MigrationError("Supply the recovered meeting_id or explicit no_meeting_created: true.")
        with self._exclusive():
            meetings, zoom_context = self._bound_zoom()
            record = self._read(token)
            if record["state"] not in ("creating", "uncertain"):
                raise MigrationConflict("Only an uncertain create can be reconciled.")
            self._same_origin_account(record, zoom_context)
            meeting = self._meeting(meeting_id, meetings) if meeting_id else None
            with self.db.transaction():
                if meeting:
                    record["zoom_context"] = zoom_context
                    record["meeting"] = meeting
                    record.setdefault("remote_results", []).append(meeting)
                    record["created_meeting"] = True
                    record["state"] = "meeting_ready"
                    old_plan = record["plan"]
                    record["plan"] = {**self._plan(record, old_plan["before"]),
                                      "base_fingerprint": old_plan["base_fingerprint"],
                                      "before_resources": old_plan["before_resources"]}
                    self._write(record, "operator reconciled meeting id; review before switching")
                else:
                    if no_meeting_created is not True:
                        raise MigrationError("no_meeting_created must be true after checking the host's account.")
                    record["state"] = "no_meeting"
                    self._write(record, "operator confirmed account checked and no meeting was created")
            return self.get(token)

    def refresh_plan(self, token):
        with self._exclusive():
            meetings, zoom_context = self._bound_zoom()
            record = self._read(token)
            if record["state"] not in ("planned", "meeting_ready"):
                raise MigrationConflict("Only an unapplied plan with a known meeting result can be refreshed.")
            self._same_origin_account(record, zoom_context)
            if record.get("meeting"):
                record["meeting"] = self._meeting(record["meeting"]["meeting_id"], meetings)
            with self.db.transaction():
                before = self._series(record["series_id"])
                record.setdefault("previous_plans", []).append(record["plan"])
                record["zoom_context"] = zoom_context
                record["plan"] = self._plan(record, before)
                self._write(record, "plan refreshed; exact revised plan requires review")
            return self.get(token)

    def _rollback_plan(self, record):
        current = self._series(record["series_id"])
        if current != record["applied_series"]:
            raise MigrationConflict("This series changed after migration; a rollback would overwrite those edits.")
        before = record["plan"]["before"]
        if self._resources(before) != record["plan"]["before_resources"]:
            raise MigrationConflict("The original destination changed or was removed; restore it before rollback.")
        return {"token": record["token"], "before": current, "after": before,
                "base_fingerprint": fingerprint(self.db), "resources_retained": True}

    def prepare_rollback(self, token):
        with self._exclusive(), self.db.transaction():
            record = self._read(token)
            if record["state"] != "applied":
                raise MigrationConflict("Only an applied migration can prepare rollback.")
            record["rollback_plan"] = self._rollback_plan(record)
            self._write(record, "rollback plan prepared; review before applying")
            return self.get(token)

    def rollback(self, token, plan):
        with self._exclusive():
            with self.db.transaction():
                record = self._read(token)
                if record["state"] == "rolled_back":
                    return self.get(token)
                if record["state"] != "applied" or plan != record.get("rollback_plan"):
                    raise MigrationConflict("The exact reviewed rollback plan is required.")
                if self._rollback_plan(record) != plan:
                    raise MigrationConflict("The schedule changed; prepare and review rollback again.")
                target = plan["after"]
                save_series(self.db, _fields(target), today=local_today(self.config.timezone),
                            series_id=record["series_id"], existing=plan["before"],
                            destination_keys=destination_keys(target))
                record["state"] = "rolled_back"
                self._write(record, "schedule restored; history and Zoom resources retained")
            self._materialize(record)
            return self.get(token)

    def abandon(self, token):
        with self._exclusive(), self.db.transaction():
            record = self._read(token)
            if record["state"] not in ("planned", "meeting_ready", "abandoned"):
                raise MigrationConflict("Reconcile an uncertain create or roll back an applied migration first.")
            record["state"] = "abandoned"
            self._write(record, "operator abandoned migration; known remote resources retained")
            return self.get(token)
