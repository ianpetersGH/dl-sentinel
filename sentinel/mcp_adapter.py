"""Stdio MCP adapter for DL Sentinel's typed HTTP API; runs on an operator
laptop, not on the Sentinel host.
"""

import json
import os
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode

# Imported from the one definition; constants.py, http.py and
# tutoring/states.py are stdlib-only, so the laptop adapter needs none of
# the service's dependencies.
from . import http
from .constants import (STATUS_DOWN, STATUS_IN_CALL, STATUS_OK, STATUS_PAUSED,
                        STATUS_WARN)
# jobs.py is stdlib-only too; the listing trim is shared with the server.
from .jobs import (COMPLETED_STATUSES, DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT,
                   narrow_job, summary_listing)
from .tutoring.states import STATES as TUTORING_STATES
from .tutoring.states import VARIANCE_ANY as TUTORING_VARIANCE_ANY
from .tutoring.states import VARIANCES as TUTORING_VARIANCES

MCP_PROTOCOL_VERSION = "2024-11-05"

# The built-in fallback: a service on this machine. The operator node
# arrives through the repository's .mcp.json (--default-base-url) or
# $DL_SENTINEL_BASE_URL, never from code (#473).
DEFAULT_BASE_URL = "http://127.0.0.1:8090"
BASE_URL_ENV = "DL_SENTINEL_BASE_URL"
TOKEN_ENV = "DL_SENTINEL_TOKEN"


def resolve_base_url(explicit=None, env=None, fallback=None):
    """Pick the base URL: --base-url, then $DL_SENTINEL_BASE_URL, then the
    launch config's --default-base-url (`fallback`), then DEFAULT_BASE_URL.

    Read here rather than via `${VAR}` expansion in `.mcp.json`, so it works
    the same under any client.
    """
    env = os.environ if env is None else env
    for candidate in (explicit, env.get(BASE_URL_ENV), fallback):
        if candidate and candidate.strip():
            return candidate.strip()
    return DEFAULT_BASE_URL


REPO_CONFIG = Path(__file__).resolve().parent.parent / "sentinel_config.json"
MISSING_TOKEN = (f"Missing API token: pass --token, set {TOKEN_ENV}, or put "
                 f"web.api_token in {REPO_CONFIG}.")


def resolve_token(explicit=None, env=None, config_path=None):
    """Pick the API token: --token, then $DL_SENTINEL_TOKEN, then, only when
    `config_path` is given, web.api_token in that sentinel_config.json.

    The MCP adapter passes REPO_CONFIG: a desktop MCP client spawns it
    without a login shell, so nothing exported in ~/.zshenv reaches it, and
    the config also follows a key rotation with no re-export. The fallback is
    opt-in because a caller that takes any --url (tools/schedule_sync.py)
    must not send the fleet's key to a host it was never meant for.
    """
    env = os.environ if env is None else env
    for candidate in (explicit, env.get(TOKEN_ENV)):
        if candidate and candidate.strip():
            return candidate.strip()
    if config_path is None:
        raise ValueError(f"Missing API token: pass --token or set {TOKEN_ENV}.")
    try:
        web = json.loads(Path(config_path).read_text("utf-8")).get("web") or {}
        token = (web.get("api_token") or "").strip()
    except (OSError, ValueError, AttributeError):
        token = ""
    if token:
        return token
    raise ValueError(MISSING_TOKEN)


FLEET_STATUSES = (STATUS_OK, STATUS_IN_CALL, STATUS_WARN, STATUS_DOWN,
                  STATUS_PAUSED)


class APIError(RuntimeError):
    pass


class SentinelAPI:
    def __init__(self, base_url, token, transport=http.call, timeout=60):
        # `transport` has http.call's signature; tests pass a fake.
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport
        self.timeout = timeout

    def request(self, method, path, body=None, query=None, multipart=None,
                timeout=None):
        if not self.token:
            # The adapter starts without a token so the client connects and
            # this reason reaches the agent, instead of a bare
            # "connection closed".
            raise APIError(MISSING_TOKEN)
        url = self.base_url + path
        if query:
            # doseq: a list value is a repeated parameter (room=A&room=B).
            url += "?" + urlencode({k: v for k, v in query.items()
                                     if v is not None}, doseq=True)
        data = None
        headers = {"Authorization": f"Bearer {self.token}",
                   "Accept": "application/json"}
        if multipart is not None:
            boundary = "sentinel-" + uuid.uuid4().hex
            chunks = []
            for name, value in multipart.items():
                if isinstance(value, tuple):
                    filename, content = value
                    chunks.extend([
                        f"--{boundary}\r\n".encode(),
                        (f'Content-Disposition: form-data; name="{name}"; '
                         f'filename="{filename}"\r\n').encode(),
                        b"Content-Type: text/csv\r\n\r\n",
                        content.encode("utf-8"), b"\r\n"])
                else:
                    chunks.extend([
                        f"--{boundary}\r\n".encode(),
                        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                        str(value).encode("utf-8"), b"\r\n"])
            chunks.append(f"--{boundary}--\r\n".encode())
            data = b"".join(chunks)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            _status, _headers, raw = self.transport(
                method, url, headers=headers, data=data,
                timeout=timeout or self.timeout)
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise APIError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
        except (URLError, OSError) as exc:
            raise APIError(
                f"{method} {path} -> {exc}. DL Sentinel was not reachable at "
                f"{self.base_url}. If that is the wrong host, set "
                f"{BASE_URL_ENV} (or pass --base-url) and restart the MCP "
                f"client; with neither, the launch config's --default-base-url "
                f"or the built-in {DEFAULT_BASE_URL} is used. If it "
                f"is the right host, check that the service is running and "
                f"that this machine is on its network."
            ) from exc
        if not raw:
            return {}
        return json.loads(raw)


def _path_segment(value):
    """Percent-escape a name for one URL path segment (`safe=""`, so a slash
    cannot invent a segment)."""
    return quote(str(value), safe="")


def _schema(properties=None, required=None):
    return {"type": "object", "properties": properties or {},
            **({"required": required} if required else {}),
            "additionalProperties": True}


STR = {"type": "string"}
INT = {"type": "integer"}
OBJ = {"type": "object"}
ROOMS = {"type": "array", "items": STR}
SERIES_PROPERTIES = {
    "name": STR, "vmr_alias": STR, "start_time": STR, "end_time": STR,
    "date": STR, "start_date": STR, "end_date": STR,
    "days_of_week": {"oneOf": [STR, {"type": "array", "items": INT}]},
    "participants": ROOMS, "auto_reconnect": {"type": "boolean"},
    "outside_participant_expected": {"type": "boolean"},
    "paused": {"type": "boolean"},
    "host_view": {"type": ["string", "null"]},
    # A class on a registered external room instead of one of our VMRs;
    # mode 'direct' (default) or 'bridged' (our VMR, Pexip dials out).
    "external_destination_id": INT, "external_mode": STR,
}
# vmr_alias is not required because an external class has none; call_tool
# checks the exactly-one-destination rule.
SERIES_REQUIRED = ["name", "start_time", "end_time", "participants"]
VMR_PROPERTIES = {"name": STR, "alias": STR,
                  "pin": {"type": ["string", "null"]},
                  "host_view": {"type": ["string", "null"]},
                  "guest_view": {"type": ["string", "null"]}}
# The finished dial string; the server canonicalizes it.
EXTERNAL_DESTINATION_PROPERTIES = {"name": STR, "destination": STR}
# One status or several (e.g. WARN and DOWN).
STATUS_ENUM = {"type": "string", "enum": list(FLEET_STATUSES)}
FLEET_STATUS_FILTER = {"oneOf": [STATUS_ENUM,
                                 {"type": "array", "items": STATUS_ENUM}]}
TUTORING_STATE_ENUM = {"type": "string", "enum": list(TUTORING_STATES)}
TUTORING_STATUS_FILTER = {"oneOf": [TUTORING_STATE_ENUM,
                                    {"type": "array",
                                     "items": TUTORING_STATE_ENUM}]}
# One variance code, a list of them, or "any" (at least one flag).
TUTORING_VARIANCE_ENUM = {"type": "string",
                          "enum": list(TUTORING_VARIANCES)
                          + [TUTORING_VARIANCE_ANY]}
TUTORING_VARIANCE_FILTER = {"oneOf": [TUTORING_VARIANCE_ENUM,
                                      {"type": "array",
                                       "items": TUTORING_VARIANCE_ENUM}]}


# The answers record_closing_truth takes (closings/store.py TRUTH_DECISIONS;
# repeated here so the laptop adapter imports nothing of the service).
CLOSING_TRUTH_DECISIONS = ("open", "closed", "delayed", "early_dismissal",
                           "remote")
# A fetch-now pass waits on about 20 public websites.
CLOSINGS_FETCH_TIMEOUT = 240


TOOL_SPECS = {
    # Fleet reads: thin pass-throughs over the dashboard's endpoints.
    "get_fleet_status": _schema({"status": FLEET_STATUS_FILTER}),
    "get_device": _schema({"name": STR}, ["name"]),
    "get_room": _schema({"name": STR}, ["name"]),
    "list_alerts": _schema(),
    "get_sweep": _schema(),
    "get_log": _schema(),
    "get_db_stats": _schema(),
    "list_series": _schema(),
    "get_series": _schema({"series_id": INT}, ["series_id"]),
    "create_series": _schema(SERIES_PROPERTIES, SERIES_REQUIRED),
    "update_series": _schema({"series_id": INT, **SERIES_PROPERTIES},
                             ["series_id", *SERIES_REQUIRED]),
    "copy_series": _schema({"series_id": INT}, ["series_id"]),
    "retire_series": _schema({"series_id": INT}, ["series_id"]),
    "pause_series": _schema({"series_id": INT}, ["series_id"]),
    "resume_series": _schema({"series_id": INT}, ["series_id"]),
    "unpause_series": _schema({"series_id": INT}, ["series_id"]),
    "list_occurrences": _schema({"from": STR, "to": STR}, ["from", "to"]),
    "get_occurrence": _schema({"occurrence_id": INT}, ["occurrence_id"]),
    # One class on one date (add_exception_day is every class on a date).
    "cancel_occurrence": _schema({"occurrence_id": INT, "reason": STR},
                                 ["occurrence_id"]),
    "uncancel_occurrence": _schema({"occurrence_id": INT}, ["occurrence_id"]),
    # No-school days. No `district` (or "All") closes every district; a
    # district closes only its rooms, and a class left with fewer than two
    # sites is cancelled. `until` ("HH:MM", district only) is a delayed
    # opening: only classes starting before it lose the district's rooms.
    # preview_exception_day writes nothing.
    "list_exceptions": _schema(),
    "preview_exception_day": _schema(
        {"date": STR, "district": STR, "reason": STR, "until": STR}, ["date"]),
    "add_exception_day": _schema(
        {"date": STR, "district": STR, "reason": STR, "until": STR}, ["date"]),
    "remove_exception_day": _schema({"date": STR, "district": STR}, ["date"]),
    "list_vmrs": _schema(),
    "create_vmr": _schema(VMR_PROPERTIES, ["name", "alias"]),
    # Omitted pin or view is left alone; an explicit null clears it.
    "update_vmr": _schema(
        {"vmr_id": INT,
         **{k: v for k, v in VMR_PROPERTIES.items() if k != "alias"}},
        ["vmr_id", "name"]),
    "delete_vmr": _schema({"vmr_id": INT}, ["vmr_id"]),
    # Ordinary scheduling writes, not fleet jobs: no prepare/apply pair.
    "list_external_destinations": _schema(),
    "create_external_destination": _schema(EXTERNAL_DESTINATION_PROPERTIES,
                                           ["name", "destination"]),
    # Repoint a registered room, keeping its id.
    "update_external_destination": _schema(
        {"destination_id": INT, "destination": STR},
        ["destination_id", "destination"]),
    "delete_external_destination": _schema({"destination_id": INT},
                                           ["destination_id"]),
    # Zoom meetings (#372): the first two steps of "set up a Zoom for
    # someone and connect a room". The create forces the room-safe settings
    # and returns the CRC string for create_external_destination, the join
    # link for the requester, and a warning for any setting an account lock
    # overrode. A one-off is date + start_time + end_time; recurring: true
    # is a term-long meeting with no fixed time, its schedule left to the
    # Sentinel series. zoom_get_meeting reads any meeting on our account
    # back in the same shape.
    "zoom_create_meeting": _schema(
        {"host_email": STR, "topic": STR, "date": STR, "start_time": STR,
         "end_time": STR, "recurring": {"type": "boolean"}},
        ["host_email", "topic"]),
    "zoom_get_meeting": _schema({"meeting_id": STR}, ["meeting_id"]),
    "zoom_migration_prepare": _schema(
        {"series_id": INT, "outside_participant_expected": {"type": "boolean"},
         "reuse_destination_id": INT, "meeting_id": STR,
         "destination_name": STR, "outside_sites_ready": {"type": "boolean"},
         "create": {"type": "object", "properties": {"host_email": STR, "topic": STR,
                    "recurring": {"type": "boolean"}},
                    "required": ["host_email", "topic", "recurring"], "additionalProperties": False}},
        ["series_id", "outside_participant_expected"]),
    "zoom_migration_list": _schema({"before": {"type": "integer", "minimum": 1},
                                     "limit": {"type": "integer", "minimum": 1, "maximum": 200}}),
    "zoom_migration_status": _schema({"token": STR}, ["token"]),
    "zoom_migration_apply": _schema(
        {"token": STR, "plan": {"type": "object"}, "acknowledge_warnings": {"type": "boolean"}},
        ["token", "plan"]),
    "zoom_migration_reconcile": _schema(
        {"token": STR, "meeting_id": STR, "no_meeting_created": {"type": "boolean"}}, ["token"]),
    "zoom_migration_refresh_plan": _schema({"token": STR}, ["token"]),
    "zoom_migration_prepare_rollback": _schema({"token": STR}, ["token"]),
    "zoom_migration_rollback": _schema(
        {"token": STR, "plan": {"type": "object"}}, ["token", "plan"]),
    "zoom_migration_abandon": _schema({"token": STR}, ["token"]),
    "import_schedule_dry_run": _schema({"csv_text": STR}, ["csv_text"]),
    "import_schedule_commit": _schema({"csv_text": STR, "confirm_token": STR},
                                       ["csv_text", "confirm_token"]),
    # Tutoring sessions: a separate Zoom schedule, unrelated to DL classes.
    # The import pair works like the schedule import's (dry run, then commit
    # with the same csv_text and its confirm_token).
    "list_tutoring_sessions": _schema(
        {"date": STR, "week": STR, "status": TUTORING_STATUS_FILTER,
         "variance": TUTORING_VARIANCE_FILTER}),
    "get_tutoring_session": _schema({"session_id": INT}, ["session_id"]),
    # summary replaces the per-session list with each course's `pattern`.
    "import_tutoring_schedule_dry_run": _schema(
        {"csv_text": STR, "summary": {"type": "boolean"}}, ["csv_text"]),
    "import_tutoring_schedule_commit": _schema(
        {"csv_text": STR, "confirm_token": STR},
        ["csv_text", "confirm_token"]),
    # The school-closings watcher (#535), shadow only: it never changes the
    # schedule. fetch_now runs one pass and returns the health snapshot (the
    # post-deploy proof the server reaches the sources); the timeline is the
    # replay report for one school date. record_closing_truth writes one
    # row of what a district actually decided, and nothing else.
    "get_closings_health": _schema(),
    "closings_fetch_now": _schema(),
    "list_closing_sightings": _schema(
        {"date": STR, "district": STR, "source": STR,
         "include_unmatched": {"type": "boolean"}, "limit": INT}),
    "list_closing_decisions": _schema({"from": STR}),
    "get_closings_timeline": _schema({"date": STR}),
    "get_closings_fetch": _schema({"fetch_id": INT}, ["fetch_id"]),
    "record_closing_truth": _schema(
        {"date": STR, "district": STR,
         "decision": {"type": "string", "enum": list(CLOSING_TRUTH_DECISIONS)},
         "detail": STR, "heard_at": STR, "heard_from": STR},
        ["date", "district", "decision"]),
    # The whole schedule as the repo's files; no subset, so it always diffs.
    "export_schedule": _schema(),
    # Apply edited export CSVs. A stale base_fingerprint is refused with a
    # diff unless force; dry_run writes nothing.
    "apply_schedule": _schema(
        {"files": {"type": "object", "additionalProperties": STR},
         "base_fingerprint": STR, "force": {"type": "boolean"},
         "dry_run": {"type": "boolean"}},
        ["files"]),
    # "config" clears the runtime override.
    "get_dial_direction": _schema(),
    "set_dial_direction": _schema(
        {"direction": {"type": "string", "enum": ["pexip", "codec", "config"]}},
        ["direction"]),
    "start_codec_config_snapshot": _schema({"rooms": ROOMS, "workers": INT}),
    # Codec config history (#537), read-only towards codecs. A config ref is
    # a version id, "baseline:<room>" or "latest:<room>".
    "list_codec_configs": _schema(),
    "get_codec_config_history": _schema({"room": STR}, ["room"]),
    "diff_codec_config": _schema({"a": STR, "b": STR,
                                  "show_all": {"type": "boolean"}},
                                 ["a", "b"]),
    # A read-only pass as a job; omit rooms for every codec room.
    "start_codec_config_check": _schema({"rooms": ROOMS}),
    "start_auto_answer_survey": _schema({"rooms": ROOMS}),
    "start_pexip_routing_report": _schema({"history_limit": INT}),
    "start_pexip_capture": _schema({"duration_sec": INT, "interval_sec": {"type": "number"}, "settle_sec": INT}),
    # Around a Pexip upgrade (2.17.0). Read-only unless `write`; a
    # `dial_destination` (needs write) rings that endpoint.
    "start_pexip_smoke_check": _schema({
        "write": {"type": "boolean",
                  "description": "Add the temporary-VMR write test "
                                 "(create, PIN set/clear, delete). Default "
                                 "false: nothing is written."},
        "dial_destination": {
            "type": "string",
            "description": "With write: dial this alias into the temporary "
                           "VMR and hang up. It rings a real endpoint; use "
                           "only one the operator named."}}),
    "start_crestron_probe": _schema({"controllers": {"type": "array", "items": OBJ}}, ["controllers"]),
    # Summaries by default (no result bodies; get_job has those), newest
    # first, at most `limit` (default 20).
    "list_jobs": _schema(
        {"limit": {"type": "integer", "minimum": 1,
                   "maximum": MAX_LIST_LIMIT},
         "operation": {"type": "string",
                       "description": "Only jobs of this operation, e.g. "
                                      "codec_config_snapshot."},
         "status": {"type": "string", "enum": list(COMPLETED_STATUSES)},
         "full": {"type": "boolean",
                  "description": "Include every listed job's full result. "
                                 "Large; prefer get_job for one job."}}),
    # The whole job by default: an apply tool is given exactly that.
    "get_job": _schema(
        {"job_id": STR,
         "summary": {"type": "boolean",
                     "description": "No result body: status, times, the "
                                    "result's size and its counts."},
         "rooms": {"type": "array", "items": STR,
                   "description": "Only these rooms' rows in the result's "
                                  "lists (a fleet snapshot is megabytes). "
                                  "For reading: do not pass a filtered "
                                  "plan to an apply tool."}},
        ["job_id"]),
    "prepare_listenport": _schema({"rooms": ROOMS}),
    "apply_listenport": _schema({"plan": OBJ, "conference": {
        "type": "string", "description": "Explicit nonblank verify alias; required when verify_dial is true (the default)."},
                                  "verify_dial": {"type": "boolean"}}, ["plan"]),
    "prepare_http_feedback": _schema({"rooms": ROOMS}),
    "apply_http_feedback": _schema({"plan": OBJ}, ["plan"]),
    "prepare_participant_hangup": _schema({"participant_id": STR}, ["participant_id"]),
    "apply_participant_hangup": _schema({"plan": OBJ}, ["plan"]),
    # Reboots need explicitly named rooms; there is no whole-fleet default.
    "prepare_reboot": _schema({"rooms": ROOMS}, ["rooms"]),
    # Any xConfiguration setting on explicitly named rooms. A path is the
    # codec_configs/ baseline form ("HttpFeedback TlsVerify"); settings is
    # for every room, room_settings per room (an apply's `rollback` is
    # exactly these arguments). Paths that can cut Sentinel off, or that a
    # named tool owns, need allow_risky at prepare and again at apply.
    "prepare_codec_config": _schema(
        {"rooms": ROOMS,
         "settings": {"type": "object", "additionalProperties": STR},
         "room_settings": {"type": "object", "additionalProperties": {
             "type": "object", "additionalProperties": STR}},
         "allow_risky": {"type": "boolean"}},
        ["rooms"]),
    "apply_codec_config": _schema(
        {"plan": OBJ, "allow_risky": {"type": "boolean"},
         "skip_in_call": {"type": "boolean"}},
        ["plan"]),
    # One getxml read of one room through the node: /Status... or
    # /Configuration... only. Answers inline, not as a job.
    "read_codec": _schema({"room": STR, "location": STR,
                           "raw": {"type": "boolean"}},
                          ["room", "location"]),
    # Agent-driven upgrades (#551): signed with the deploy token, not the
    # API token. Prepare stages and dry-runs; apply is the go-ahead.
    # With a version and no package_path, prepare takes GitHub's release
    # first and falls back to the laptop's dist/ (#583 B1).
    "upgrade_prepare": _schema({"version": STR, "package_path": STR,
                                "allow_downgrade": {"type": "boolean"}}),
    "upgrade_apply": _schema({"token": STR,
                              "allow_outside_window": {"type": "boolean"},
                              "simulate_health_failure": {"type": "boolean"},
                              "allow_test_failure": {"type": "boolean"}},
                             ["token"]),
    "get_upgrade_status": _schema(),
    "upgrade_clear_journal": _schema({"upgrade_id": STR, "reason": STR},
                                     ["upgrade_id", "reason"]),
    "list_upgrade_backups": _schema(),
    "upgrade_rollback": _schema({"backup_id": STR,
                                 "allow_outside_window": {"type": "boolean"}},
                                ["backup_id"]),
    # Config-only changes (#583 C2), signed with the deploy token: prepare
    # dry-runs config_patches/-style ops on a copy of the live config;
    # apply writes, checks and reloads it with no restart.
    "prepare_config_change": _schema(
        {"operations": {"type": "array", "items": OBJ},
         "description": STR},
        ["operations"]),
    "apply_config_change": _schema({"token": STR}, ["token"]),
    "apply_reboot": _schema({"plan": OBJ,
                             "override_school_hours": {"type": "boolean"}},
                            ["plan"]),
}


UPGRADE_TOOLS = ("upgrade_prepare", "upgrade_apply", "get_upgrade_status",
                 "list_upgrade_backups", "upgrade_rollback", "upgrade_clear_journal",
                 "prepare_config_change", "apply_config_change")


class MCPServer:
    def __init__(self, api, deploy=None):
        self.api = api
        # sentinel.upgrade.client.DeployClient; None leaves the upgrade
        # tools listed but refusing, naming what is missing.
        self.deploy = deploy

    def tools(self):
        return [{"name": name,
                 "description": name.replace("_", " ").capitalize(),
                 "inputSchema": schema}
                for name, schema in TOOL_SPECS.items()]

    def call_tool(self, name, args):
        # Check the tool's declared `required` list before dispatch, so a
        # missing key reads as a client mistake.
        missing = [key for key in TOOL_SPECS.get(name, {}).get("required", [])
                   if key not in args]
        if missing:
            raise APIError(f"{name}: missing required argument(s): "
                           f"{', '.join(missing)}")
        if name in UPGRADE_TOOLS:
            return self._upgrade_tool(name, args)
        # Exactly one of vmr_alias / external_destination_id is the
        # server's rule (web/fields.py); its 400 names both fields.
        api = self.api
        if name == "get_fleet_status":
            return self._fleet_status(args.get("status"))
        if name == "get_device":
            return api.request("GET",
                               f"/api/device/{_path_segment(args['name'])}")
        if name == "get_room":
            return api.request("GET",
                               f"/api/room/{_path_segment(args['name'])}")
        if name == "list_alerts":
            return api.request("GET", "/api/alerts")
        if name == "list_codec_configs":
            return api.request("GET", "/api/codec-configs")
        if name == "get_codec_config_history":
            return api.request(
                "GET", f"/api/codec-configs/rooms/{_path_segment(args['room'])}")
        if name == "diff_codec_config":
            return api.request("GET", "/api/codec-configs/diff", query={
                "a": str(args["a"]), "b": str(args["b"]),
                "all": "1" if args.get("show_all") else None})
        if name == "read_codec":
            return api.request("GET", "/api/agent/codec/read", query={
                "room": str(args["room"]), "location": str(args["location"]),
                "raw": "1" if args.get("raw") else None})
        if name == "get_sweep":
            return api.request("GET", "/api/sweep")
        if name == "get_log":
            return api.request("GET", "/api/log")
        if name == "get_db_stats":
            return api.request("GET", "/api/db-stats")
        if name == "list_series":
            return api.request("GET", "/api/schedule/series")
        if name == "get_series":
            rows = api.request("GET", "/api/schedule/series").get("series", [])
            match = next((row for row in rows if row.get("id") == args["series_id"]), None)
            if match is None:
                raise APIError(f"series {args['series_id']} not found")
            return match
        if name == "create_series":
            return api.request("POST", "/api/schedule/series", args)
        if name == "update_series":
            body = {key: value for key, value in args.items()
                    if key != "series_id"}
            return api.request("POST", "/api/schedule/series",
                               {**body, "id": args["series_id"]})
        if name == "copy_series":
            return api.request("POST", f"/api/schedule/series/{args['series_id']}/copy", {})
        if name == "retire_series":
            return api.request("DELETE", f"/api/schedule/series/{args['series_id']}")
        if name == "pause_series":
            return api.request("POST", f"/api/schedule/series/{args['series_id']}/pause", {"paused": True})
        if name in ("resume_series", "unpause_series"):
            return api.request("POST", f"/api/schedule/series/{args['series_id']}/pause", {"paused": False})
        if name == "list_occurrences":
            return api.request("GET", "/api/schedule/occurrences",
                               query={"from": args["from"], "to": args["to"]})
        if name == "get_occurrence":
            return api.request("GET", f"/api/schedule/occurrences/{args['occurrence_id']}")
        if name == "cancel_occurrence":
            return api.request(
                "POST",
                f"/api/schedule/occurrences/{args['occurrence_id']}/cancel",
                {"reason": args.get("reason", "")})
        if name == "uncancel_occurrence":
            return api.request(
                "DELETE",
                f"/api/schedule/occurrences/{args['occurrence_id']}/cancel")
        if name == "list_exceptions":
            return api.request("GET", "/api/schedule/exceptions")
        if name == "preview_exception_day":
            return api.request("POST", "/api/schedule/exceptions/preview", args)
        if name == "add_exception_day":
            return api.request("POST", "/api/schedule/exceptions", args)
        if name == "remove_exception_day":
            district = args.get("district")
            return api.request(
                "DELETE", f"/api/schedule/exceptions/{args['date']}",
                query={"district": district} if district else None)
        if name == "list_vmrs":
            return api.request("GET", "/api/vmrs")
        if name == "create_vmr":
            return api.request("POST", "/api/vmrs", args)
        if name == "update_vmr":
            body = {key: value for key, value in args.items()
                    if key != "vmr_id"}
            return api.request("POST", "/api/vmrs",
                               {**body, "id": args["vmr_id"]})
        if name == "delete_vmr":
            return api.request("DELETE", f"/api/vmrs/{args['vmr_id']}")
        if name == "list_external_destinations":
            return api.request("GET", "/api/external-destinations")
        if name == "create_external_destination":
            return api.request("POST", "/api/external-destinations", args)
        if name == "update_external_destination":
            return api.request(
                "PATCH",
                f"/api/external-destinations/{args['destination_id']}",
                {"destination": args["destination"]})
        if name == "delete_external_destination":
            return api.request(
                "DELETE",
                f"/api/external-destinations/{args['destination_id']}")
        if name == "zoom_create_meeting":
            return api.request("POST", "/api/zoom/meetings", args)
        if name == "zoom_get_meeting":
            return api.request(
                "GET", f"/api/zoom/meetings/{_path_segment(args['meeting_id'])}")
        if name == "zoom_migration_prepare":
            return api.request("POST", "/api/schedule/zoom-migrations/prepare", args)
        if name == "zoom_migration_list":
            return api.request("GET", "/api/schedule/zoom-migrations", query=args)
        if name.startswith("zoom_migration_"):
            actions = {"status": ("GET", ""), "apply": ("POST", "/apply"),
                       "reconcile": ("POST", "/reconcile"), "refresh_plan": ("POST", "/refresh-plan"),
                       "prepare_rollback": ("POST", "/rollback-plan"), "rollback": ("POST", "/rollback"),
                       "abandon": ("POST", "/abandon")}
            method, action = actions[name.removeprefix("zoom_migration_")]
            return api.request(method, f"/api/schedule/zoom-migrations/{_path_segment(args['token'])}{action}",
                               {key: value for key, value in args.items() if key != "token"} if method == "POST" else None)
        if name == "export_schedule":
            # JSON form: an agent cannot read a zip.
            return api.request("GET", "/api/schedule/export",
                               query={"format": "json"})
        if name == "apply_schedule":
            return api.request("POST", "/api/schedule/apply", args)
        if name in ("import_schedule_dry_run", "import_schedule_commit"):
            path = "/api/schedule/import/" + ("dry-run" if name.endswith("dry_run") else "commit")
            fields = {"file": ("schedule.csv", args["csv_text"])}
            if "confirm_token" in args:
                fields["confirm_token"] = args["confirm_token"]
            if args.get("summary"):
                fields["summary"] = "1"
            return api.request("POST", path, multipart=fields)

        if name == "list_tutoring_sessions":
            return api.request("GET", "/api/tutoring/sessions",
                               query=self._tutoring_query(args))
        if name == "get_tutoring_session":
            return api.request(
                "GET", f"/api/tutoring/sessions/{int(args['session_id'])}")
        if name in ("import_tutoring_schedule_dry_run",
                    "import_tutoring_schedule_commit"):
            path = "/api/tutoring/import/" + (
                "dry-run" if name.endswith("dry_run") else "commit")
            fields = {"file": ("tutoring.csv", args["csv_text"])}
            if "confirm_token" in args:
                fields["confirm_token"] = args["confirm_token"]
            if args.get("summary"):
                fields["summary"] = "1"
            return api.request("POST", path, multipart=fields)

        if name == "get_closings_health":
            return api.request("GET", "/api/closings/health")
        if name == "closings_fetch_now":
            return api.request("POST", "/api/closings/fetch-now", {},
                               timeout=CLOSINGS_FETCH_TIMEOUT)
        if name == "list_closing_sightings":
            query = {k: args.get(k) for k in ("date", "district", "source",
                                               "limit")}
            if args.get("include_unmatched"):
                query["include_unmatched"] = "1"
            return api.request("GET", "/api/closings/sightings", query=query)
        if name == "list_closing_decisions":
            return api.request("GET", "/api/closings/decisions",
                               query={"from": args.get("from")})
        if name == "get_closings_timeline":
            return api.request("GET", "/api/closings/timeline",
                               query={"date": args.get("date")})
        if name == "get_closings_fetch":
            return api.request(
                "GET", f"/api/closings/fetches/{int(args['fetch_id'])}")
        if name == "record_closing_truth":
            return api.request("POST", "/api/closings/truth", args)

        if name == "get_dial_direction":
            return api.request("GET", "/api/settings/dial-direction")
        if name == "set_dial_direction":
            # Checked here: "config" is an adapter word the endpoint lacks.
            direction = args["direction"]
            if direction not in ("pexip", "codec", "config"):
                raise APIError(
                    "set_dial_direction: direction must be pexip, codec, or "
                    f"config (clear the override), got {direction!r}")
            return api.request(
                "POST", "/api/settings/dial-direction",
                {"direction": None if direction == "config" else direction})

        if name == "start_pexip_smoke_check":
            write = args.get("write", False)
            if not isinstance(write, bool):
                raise APIError("start_pexip_smoke_check: write must be true "
                               "or false.")
            destination = args.get("dial_destination")
            if destination is not None and not write:
                raise APIError("start_pexip_smoke_check: dial_destination "
                               "needs write: true (the dial goes into the "
                               "temporary VMR).")
            if not write:
                return api.request("POST", "/api/agent/pexip/smoke-check", {})
            body = {} if destination is None else {
                "dial_destination": destination}
            return api.request("POST", "/api/agent/pexip/smoke-check/write",
                               body)

        direct = {
            "start_codec_config_snapshot": "/api/agent/codec/config-snapshot",
            "start_codec_config_check": "/api/codec-configs/check",
            "start_auto_answer_survey": "/api/agent/codec/auto-answer-survey",
            "start_pexip_routing_report": "/api/agent/pexip/routing-report",
            "start_pexip_capture": "/api/agent/pexip/capture",
            "start_crestron_probe": "/api/agent/crestron/probe",
            "prepare_listenport": "/api/agent/codec/listenport/prepare",
            "apply_listenport": "/api/agent/codec/listenport/apply",
            "prepare_http_feedback": "/api/agent/codec/http-feedback/prepare",
            "apply_http_feedback": "/api/agent/codec/http-feedback/apply",
            "prepare_participant_hangup": "/api/agent/pexip/participant-hangup/prepare",
            "apply_participant_hangup": "/api/agent/pexip/participant-hangup/apply",
            "prepare_reboot": "/api/agent/codec/reboot/prepare",
            "apply_reboot": "/api/agent/codec/reboot/apply",
            "prepare_codec_config": "/api/agent/codec/config/prepare",
            "apply_codec_config": "/api/agent/codec/config/apply",
        }
        if name in direct:
            return api.request("POST", direct[name], args)
        if name == "list_jobs":
            return self._list_jobs(args)
        if name == "get_job":
            return self._get_job(args)
        raise APIError(f"unknown tool: {name}")

    def _get_job(self, args):
        """One job, whole unless `summary` or `rooms` narrows it. Narrowed
        here as well as asked for: a server older than those parameters
        ignores them and sends the whole result."""
        summary = args.get("summary", False)
        if not isinstance(summary, bool):
            raise APIError("get_job: summary must be true or false.")
        rooms = args.get("rooms")
        if rooms is not None and (
                not isinstance(rooms, list) or not rooms
                or not all(isinstance(name, str) and name.strip()
                           for name in rooms)):
            raise APIError("get_job: rooms must be a list of room names.")
        rooms = [name.strip() for name in rooms] if rooms else None
        job = self.api.request(
            "GET", f"/api/agent/jobs/{args['job_id']}",
            query={"summary": "1" if summary else None, "room": rooms})
        return narrow_job(job, summary=summary, rooms=rooms)

    def _list_jobs(self, args):
        """Ask for the summary listing, then trim here as well: a server
        older than the summary parameters ignores them and sends every
        job's full result (one listing was 1.2 million characters)."""
        limit = args.get("limit", DEFAULT_LIST_LIMIT)
        if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
            raise APIError(f"list_jobs: limit must be an integer from 1 to "
                           f"{MAX_LIST_LIMIT}.")
        status = args.get("status") or None
        if status is not None and status not in COMPLETED_STATUSES:
            raise APIError(f"list_jobs: status must be one of "
                           f"{', '.join(COMPLETED_STATUSES)}.")
        operation = args.get("operation") or None
        if operation is not None and not isinstance(operation, str):
            raise APIError("list_jobs: operation must be a string.")
        full = args.get("full", False)
        if not isinstance(full, bool):
            raise APIError("list_jobs: full must be true or false.")
        listing = self.api.request("GET", "/api/agent/jobs", query={
            "summary": "0" if full else "1", "limit": limit,
            "operation": operation, "status": status})
        return summary_listing(listing, full=full, limit=limit,
                               operation=operation, status=status)

    @classmethod
    def _tutoring_query(cls, args):
        """list_tutoring_sessions' arguments as the endpoint's query; bad
        filter values raise here (the server checks again)."""
        query = {"date": args.get("date") or None,
                 "week": args.get("week") or None}
        for key, valid in (
                ("status", TUTORING_STATES),
                ("variance", TUTORING_VARIANCES + (TUTORING_VARIANCE_ANY,))):
            wanted = cls._tutoring_filter(args.get(key), key, valid)
            if wanted:
                query[key] = ",".join(wanted)
        return query

    @staticmethod
    def _tutoring_filter(wanted, key, valid):
        """One value or a list of them -> the lower-cased list; None when
        the filter was not given."""
        if wanted is None or wanted == "" or wanted == []:
            return None
        if isinstance(wanted, str):
            wanted = [wanted]
        if not isinstance(wanted, list) or not all(
                isinstance(value, str) for value in wanted):
            raise APIError(
                f"list_tutoring_sessions: {key} must be one of "
                f"{', '.join(valid)}, or a list of them.")
        wanted = [value.strip().lower() for value in wanted]
        unknown = [value for value in wanted if value not in valid]
        if unknown:
            raise APIError(
                f"list_tutoring_sessions: unknown {key}: "
                f"{', '.join(unknown)}. Valid values are "
                f"{', '.join(valid)}.")
        return wanted

    def _upgrade_tool(self, name, args):
        from .upgrade.client import DeployError
        if self.deploy is None:
            raise APIError(f"{name}: upgrades are not set up in this adapter.")
        try:
            if name == "upgrade_prepare":
                return self.deploy.prepare(
                    version=args.get("version"),
                    package_path=args.get("package_path"),
                    allow_downgrade=bool(args.get("allow_downgrade")))
            if name == "upgrade_apply":
                return self.deploy.apply(
                    args["token"],
                    allow_outside_window=bool(args.get("allow_outside_window")),
                    simulate_health_failure=bool(
                        args.get("simulate_health_failure")),
                    allow_test_failure=bool(args.get("allow_test_failure")))
            if name == "get_upgrade_status":
                return self.deploy.status()
            if name == "upgrade_clear_journal":
                return self.deploy.clear(args["upgrade_id"], args["reason"])
            if name == "list_upgrade_backups":
                return self.deploy.backups()
            if name == "prepare_config_change":
                return self.deploy.prepare_config_change(
                    args["operations"], args.get("description"))
            if name == "apply_config_change":
                return self.deploy.apply_config_change(args["token"])
            return self.deploy.rollback(
                args["backup_id"],
                allow_outside_window=bool(args.get("allow_outside_window")))
        except (DeployError, ConnectionError) as e:
            raise APIError(f"{name}: {e}") from e

    def _fleet_status(self, wanted):
        """GET /api/status, optionally narrowed to the named statuses.

        Filtered here to save the agent's context; `summary` stays the whole
        fleet's. An unknown status raises rather than returning an empty
        list that would read as "no rooms are down".
        """
        snapshot = self.api.request("GET", "/api/status")
        if wanted is None or wanted == "" or wanted == []:
            return snapshot
        if isinstance(wanted, str):
            wanted = [wanted]
        # A non-string, non-list status must raise, not iterate.
        if not isinstance(wanted, list) or not all(
                isinstance(value, str) for value in wanted):
            raise APIError(
                "get_fleet_status: status must be one of "
                f"{', '.join(FLEET_STATUSES)}, or a list of them.")
        wanted = [value.strip().upper() for value in wanted]
        unknown = [value for value in wanted if value not in FLEET_STATUSES]
        if unknown:
            raise APIError(
                f"get_fleet_status: unknown status: {', '.join(unknown)}. "
                f"Valid values are {', '.join(FLEET_STATUSES)}.")
        devices = [device for device in snapshot.get("devices", [])
                   if str(device.get("status", "")).upper() in wanted]
        return {**snapshot, "devices": devices, "status_filter": wanted}

    def handle(self, message):
        request_id = message.get("id")
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": MCP_PROTOCOL_VERSION,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "dl-sentinel", "version": "1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                value = self.call_tool(params.get("name"),
                                       params.get("arguments") or {})
            except Exception as exc:
                result = {"content": [{"type": "text", "text": str(exc)}],
                          "isError": True}
            else:
                result = {"content": [{"type": "text",
                                       "text": json.dumps(value, default=str)}],
                          "structuredContent": value}
        elif method and method.startswith("notifications/"):
            return None
        else:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def run(self, input_stream, output_stream):
        for line in input_stream:
            try:
                message = json.loads(line)
                response = self.handle(message)
            except Exception as exc:
                response = {"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32700, "message": str(exc)}}
            if response is not None:
                output_stream.write(json.dumps(response) + "\n")
                output_stream.flush()
