"""Read-only, bounded capture of Pexip live state and subsequent history."""

import time
from datetime import datetime


PARTICIPANTS_PATH = "/api/admin/status/v1/participant/"


def _now():
    return datetime.now().isoformat()


def poll_window(seconds, interval, sample_fn, monotonic_fn=time.monotonic,
                sleep_fn=time.sleep):
    """sample_fn(), then sleep `interval`, until `seconds` have passed."""
    deadline = monotonic_fn() + seconds
    while monotonic_fn() < deadline:
        sample_fn()
        sleep_fn(interval)


def track_participants(client, seen, now=None, on_first=None, on_error=None):
    """One read of the node's live participants into `seen` (id ->
    {"first_seen", "samples"}): a sample is kept when a participant changes,
    and on_first(participant) runs for each id not seen before. A failed
    read goes to on_error and leaves `seen` as it was."""
    try:
        live = client._objects(client._request(
            "GET", PARTICIPANTS_PATH, params={"limit": 500}))
    except Exception as exc:
        if on_error:
            on_error(exc)
        return
    for participant in live:
        slot = seen.setdefault(str(participant.get("id")),
                               {"first_seen": now, "samples": []})
        first = not slot["samples"]
        if first or slot["samples"][-1]["data"] != participant:
            slot["samples"].append({"at": now, "data": participant})
        if first and on_first:
            on_first(participant)


class Capture:
    def __init__(self, client, address, log_fn=None, now_fn=_now,
                 monotonic_fn=time.monotonic, sleep_fn=time.sleep):
        self.client = client
        self.address = address
        self.log = log_fn or (lambda _message: None)
        self.now = now_fn
        self.monotonic = monotonic_fn
        self.sleep = sleep_fn

    def _get(self, path, **params):
        try:
            return self.client._objects(
                self.client._request("GET", path, params=params or None))
        except Exception as exc:
            self.log(f"  ! {path} failed: {exc}")
            return []

    def conferences(self):
        return self._get("/api/admin/configuration/v1/conference/", limit=500)

    def run(self, duration_sec, interval_sec, settle_sec=45):
        record = {"captured_from": self.address, "started_at": self.now(),
                  "duration_sec": duration_sec,
                  "poll_interval_sec": interval_sec,
                  "conferences_before": self.conferences(),
                  "participants_seen": {}, "live_conferences_seen": {}}
        self.log(f"before: {len(record['conferences_before'])} configured VMRs")
        poll_window(duration_sec, interval_sec, lambda: self._sample(record),
                    self.monotonic, self.sleep)
        self.log(f"watch window closed; settling {settle_sec}s for history")
        self.sleep(settle_sec)
        self._collect_history(record)
        self._diff_conferences(record)
        return record

    def _sample(self, record):
        now = self.now()
        for conference in self._get(
                "/api/admin/status/v1/conference/", limit=200):
            slot = record["live_conferences_seen"].setdefault(
                str(conference.get("id")), {"first_seen": now, "samples": []})
            if not slot["samples"] or slot["samples"][-1]["data"] != conference:
                slot["samples"].append({"at": now, "data": conference})
                self.log(f"  CONFERENCE {conference.get('name')!r} "
                         f"service_type={conference.get('service_type')} "
                         f"tag={conference.get('tag')!r}")
        track_participants(
            self.client, record["participants_seen"], now,
            on_first=self._log_participant,
            on_error=lambda exc: self.log(
                f"  ! {PARTICIPANTS_PATH} failed: {exc}"))

    def _log_participant(self, participant):
        self.log(f"  PARTICIPANT {participant.get('display_name')!r}")
        for field in ("conference", "call_direction", "destination_alias",
                      "source_alias", "remote_alias", "remote_address",
                      "protocol", "system_location", "signalling_node",
                      "proxy_node", "service_type", "role", "vendor",
                      "call_tag", "service_tag", "call_uuid"):
            if field in participant:
                self.log(f"      {field:18s} {participant[field]}")

    def _collect_history(self, record):
        today = record["started_at"][:10]
        try:
            history = self.client.participant_history(limit=200)
        except Exception as exc:
            self.log(f"  ! participant history failed: {exc}")
            history = []
        record["history_participants"] = [
            row for row in history
            if str(row.get("start_time") or "").startswith(today)]
        self.log(f"history: {len(record['history_participants'])} participant record(s) today")
        for row in record["history_participants"]:
            self.log(f"  {str(row.get('start_time'))[:19]} "
                     f"dir={row.get('call_direction')} "
                     f"conf={row.get('conference_name')!r} "
                     f"remote_alias={row.get('remote_alias')!r} "
                     f"local_alias={row.get('local_alias')!r} "
                     f"loc={row.get('system_location')} "
                     f"addr={row.get('remote_address')} "
                     f"dur={row.get('duration')}s "
                     f"reason={row.get('disconnect_reason')!r}")
        try:
            history_conferences = self.client._objects(self.client._request(
                "GET", "/api/admin/history/v1/conference/",
                params={"limit": 50, "order_by": "-start_time"}))
            record["history_conferences"] = [
                row for row in history_conferences
                if str(row.get("start_time") or "").startswith(today)]
        except Exception as exc:
            self.log(f"  ! conference history failed: {exc}")
            record["history_conferences"] = []

    def _diff_conferences(self, record):
        record["conferences_after"] = self.conferences()
        before = {row.get("name") for row in record["conferences_before"]}
        after = {row.get("name") for row in record["conferences_after"]}
        record["vmrs_created"] = sorted(after - before)
        record["vmrs_removed"] = sorted(before - after)
        self.log(f"VMRs created during window: {record['vmrs_created'] or '(none)'}")
        self.log(f"VMRs removed during window: {record['vmrs_removed'] or '(none)'}")
        created = set(record["vmrs_created"])
        for conference in record["conferences_after"]:
            if conference.get("name") in created:
                aliases = [row.get("alias")
                           for row in (conference.get("aliases") or [])]
                self.log(f"  NEW VMR {conference.get('name')!r} "
                         f"tag={conference.get('tag')!r} "
                         f"pin={conference.get('pin')!r} aliases={aliases}")
