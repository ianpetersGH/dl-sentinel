import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError

from sentinel.mcp_adapter import (APIError, BASE_URL_ENV, DEFAULT_BASE_URL,
                                  MCPServer, MISSING_TOKEN, SentinelAPI,
                                  TOKEN_ENV,
                                  TOOL_SPECS, resolve_base_url, resolve_token)

ROOT = Path(__file__).resolve().parent.parent


class FakeTransport:
    """Stands in for sentinel.http.call: records each request as
    {method, url, headers, data, timeout} and answers `body`, or raises
    `error`."""

    def __init__(self, body=b"", error=None):
        self.body = body
        self.error = error
        self.calls = []

    def __call__(self, method, url, *, headers=None, data=None, timeout,
                 verify=True):
        self.calls.append({"method": method, "url": url,
                           "headers": headers or {}, "data": data,
                           "timeout": timeout})
        if self.error is not None:
            raise self.error
        return 200, {}, self.body


# A fleet small enough to assert on, with the one room name that broke the
# unescaped path (#284).
FLEET_DEVICES = [
    {"name": "Brookside DL Room", "school": "Brookside", "status": "OK"},
    {"name": "Forestview DL", "school": "Forestview", "status": "WARN"},
    {"name": "South Oakcrest DL Room 1", "school": "South Oakcrest",
     "status": "DOWN"},
]


class FakeAPI:
    def __init__(self):
        self.calls = []

    def request(self, method, path, body=None, query=None, multipart=None):
        self.calls.append((method, path, body, query, multipart))
        if path == "/api/schedule/series" and method == "GET":
            return {"series": [{"id": 7, "name": "Class"}]}
        if path == "/api/status" and method == "GET":
            return {"generated_at": "2026-09-01T08:00:00",
                    "devices": [dict(row) for row in FLEET_DEVICES],
                    "summary": {"total": 3, "up": 1, "warn": 1, "down": 1},
                    "school_hours": "07:30-15:30"}
        return {"ok": True, "path": path}


class SentinelAPITests(unittest.TestCase):
    def test_get_request_with_query_and_auth_headers(self):
        transport = FakeTransport(b'{"result": "ok"}')
        api = SentinelAPI("http://127.0.0.1:8080/", "test-token",
                          transport=transport, timeout=15)
        res = api.request("GET", "/api/schedule/occurrences", query={"from": "2026-01-01", "to": "2026-01-02", "empty": None})
        self.assertEqual(res, {"result": "ok"})
        self.assertEqual(len(transport.calls), 1)
        req = transport.calls[0]
        self.assertEqual(req["method"], "GET")
        self.assertTrue(req["url"].startswith("http://127.0.0.1:8080/api/schedule/occurrences?"))
        self.assertIn("from=2026-01-01", req["url"])
        self.assertIn("to=2026-01-02", req["url"])
        self.assertNotIn("empty=", req["url"])
        self.assertEqual(req["headers"].get("Authorization"), "Bearer test-token")
        self.assertEqual(req["headers"].get("Accept"), "application/json")
        self.assertEqual(req["timeout"], 15)

    def test_the_default_transport_is_the_shared_http_call(self):
        from sentinel import http
        self.assertIs(SentinelAPI("http://h", "t").transport, http.call)
        self.assertEqual(SentinelAPI("http://h", "t").timeout, 60)

    def test_post_json_body(self):
        transport = FakeTransport(b'{"created": true}')
        api = SentinelAPI("http://127.0.0.1:8080", "test-token", transport=transport)
        res = api.request("POST", "/api/schedule/series", body={"name": "Science"})
        self.assertEqual(res, {"created": True})
        req = transport.calls[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["headers"].get("Content-Type"), "application/json")
        self.assertEqual(json.loads(req["data"].decode("utf-8")), {"name": "Science"})
        self.assertEqual(req["timeout"], 60)

    def test_post_multipart_data(self):
        transport = FakeTransport(b'{"imported": 5}')
        api = SentinelAPI("http://127.0.0.1:8080", "test-token", transport=transport)
        fields = {
            "file": ("schedule.csv", "name,alias\nMath,60001\n"),
            "confirm_token": "sha256token123",
        }
        res = api.request("POST", "/api/schedule/import/commit", multipart=fields)
        self.assertEqual(res, {"imported": 5})
        req = transport.calls[0]
        self.assertIn("multipart/form-data; boundary=sentinel-", req["headers"].get("Content-Type"))
        body_text = req["data"].decode("utf-8")
        self.assertIn('Content-Disposition: form-data; name="file"; filename="schedule.csv"', body_text)
        self.assertIn("Math,60001", body_text)
        self.assertIn('Content-Disposition: form-data; name="confirm_token"', body_text)
        self.assertIn("sha256token123", body_text)

    def test_empty_response_returns_empty_dict(self):
        api = SentinelAPI("http://127.0.0.1:8080", "test-token",
                          transport=FakeTransport(b""))
        res = api.request("DELETE", "/api/schedule/series/42")
        self.assertEqual(res, {})

    def test_http_error_translation_to_api_error(self):
        error = HTTPError("http://127.0.0.1:8080/api/missing", 404, "Not Found",
                          {}, io.BytesIO(b'{"error": "missing"}'))
        api = SentinelAPI("http://127.0.0.1:8080", "test-token",
                          transport=FakeTransport(error=error))
        with self.assertRaises(APIError) as ctx:
            api.request("GET", "/api/missing")
        self.assertIn("HTTP 404", str(ctx.exception))
        self.assertIn("missing", str(ctx.exception))

    def test_url_error_translation_to_api_error(self):
        api = SentinelAPI("http://127.0.0.1:8080", "test-token",
                          transport=FakeTransport(error=URLError("Connection refused")))
        with self.assertRaises(APIError) as ctx:
            api.request("GET", "/api/unreachable")
        self.assertIn("Connection refused", str(ctx.exception))

    def test_unreachable_names_the_url_it_tried_and_how_to_change_it(self):
        """An unreachable host must be actionable in one error.

        The bare urlopen error named neither the host the adapter chose nor
        the variable that changes it, so the whole typed surface failed
        identically whether the service was down or the base URL was wrong.
        """
        api = SentinelAPI("http://198.51.100.117:8090", "test-token",
                          transport=FakeTransport(
                              error=URLError("[Errno 61] Connection refused")))
        with self.assertRaises(APIError) as ctx:
            api.request("GET", "/api/status")
        message = str(ctx.exception)
        self.assertIn("Connection refused", message)
        self.assertIn("http://198.51.100.117:8090", message)
        self.assertIn(BASE_URL_ENV, message)
        self.assertIn("--base-url", message)

    def test_a_socket_timeout_reads_as_unreachable_too(self):
        api = SentinelAPI("http://198.51.100.117:8090", "test-token",
                          transport=FakeTransport(error=TimeoutError("timed out")))
        with self.assertRaises(APIError) as ctx:
            api.request("GET", "/api/status")
        self.assertIn("was not reachable at http://198.51.100.117:8090",
                      str(ctx.exception))

    def test_through_the_real_http_call(self):
        """End to end through sentinel.http.call, with urlopen faked at the
        one place it is called."""
        from unittest import mock
        from sentinel import http
        seen = []

        def urlopen(request, data=None, timeout=None, context=None):
            seen.append((request.get_method(), request.full_url,
                         request.headers.get("Authorization"), data, timeout))
            return FakeHTTPResponse(b'{"ok": true}')

        with mock.patch.object(http, "urlopen", urlopen):
            res = SentinelAPI("http://h:8090", "tok", timeout=7).request(
                "POST", "/api/x", body={"a": 1})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(seen, [("POST", "http://h:8090/api/x", "Bearer tok",
                                 b'{"a": 1}', 7)])


class FakeHTTPResponse(io.BytesIO):
    status = 200
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class BaseURLResolutionTests(unittest.TestCase):
    """The base URL comes from the adapter, not from `.mcp.example.json`."""

    def test_built_in_default_is_this_machine(self):
        self.assertEqual(DEFAULT_BASE_URL, "http://127.0.0.1:8090")
        self.assertEqual(resolve_base_url(None, {}), DEFAULT_BASE_URL)

    def test_launch_config_fallback_sits_below_argument_and_environment(self):
        fallback = "http://node.example:8090"
        self.assertEqual(resolve_base_url(None, {}, fallback), fallback)
        self.assertEqual(resolve_base_url(None, {BASE_URL_ENV: "http://env:8090"}, fallback),
                         "http://env:8090")
        self.assertEqual(resolve_base_url("http://arg:8090", {}, fallback),
                         "http://arg:8090")
        self.assertEqual(resolve_base_url(None, {}, "  "), DEFAULT_BASE_URL)

    def test_environment_overrides_the_default(self):
        env = {BASE_URL_ENV: "http://sentinel-host:8090"}
        self.assertEqual(resolve_base_url(None, env),
                         "http://sentinel-host:8090")

    def test_explicit_argument_wins_over_the_environment(self):
        env = {BASE_URL_ENV: "http://sentinel-host:8090"}
        self.assertEqual(resolve_base_url("http://127.0.0.1:8090", env),
                         "http://127.0.0.1:8090")

    def test_an_empty_or_blank_setting_falls_through_to_the_default(self):
        for value in ("", "   "):
            self.assertEqual(resolve_base_url(value, {BASE_URL_ENV: value}),
                             DEFAULT_BASE_URL)

    def test_surrounding_whitespace_is_stripped(self):
        env = {BASE_URL_ENV: "  http://sentinel-host:8090\n"}
        self.assertEqual(resolve_base_url(None, env),
                         "http://sentinel-host:8090")

    def test_checked_in_mcp_json_does_not_depend_on_shell_expansion(self):
        """`.mcp.example.json` must launch the adapter with no `${VAR:-default}`.

        A client that passes such a string through literally hands the
        adapter a base URL that is not a URL at all, and the failure then
        looks nothing like the connection error it would otherwise be. Now
        that the adapter reads $DL_SENTINEL_BASE_URL itself, the launch
        config needs no expansion and cannot depend on a client doing it.
        """
        config = json.loads((ROOT / ".mcp.example.json").read_text())
        args = config["mcpServers"]["dl_sentinel"]["args"]
        # The operator node rides in --default-base-url, below the
        # environment, so an exported DL_SENTINEL_BASE_URL still wins.
        self.assertEqual(args[0], "tools/sentinel_mcp.py")
        self.assertEqual(args[1], "--default-base-url")
        self.assertRegex(args[2], r"^http://[\w.-]+:\d+$")
        self.assertEqual(len(args), 3)
        self.assertNotIn("${", json.dumps(config))


class MCPAdapterTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.server = MCPServer(self.api)

    def test_complete_typed_surface_and_schedule_dispatch(self):
        required = {
            "list_series", "get_series", "create_series", "update_series",
            "copy_series", "retire_series", "list_occurrences",
            "get_occurrence", "cancel_occurrence", "uncancel_occurrence",
            "list_exceptions", "add_exception_day",
            "remove_exception_day", "list_vmrs", "create_vmr", "delete_vmr",
            "import_schedule_dry_run", "import_schedule_commit",
            "export_schedule",
            "start_codec_config_snapshot", "start_auto_answer_survey",
            "start_pexip_routing_report", "start_pexip_capture",
            "start_pexip_smoke_check",
            "start_crestron_probe",
            "prepare_listenport", "apply_listenport",
            "prepare_http_feedback", "apply_http_feedback",
            "prepare_reboot", "apply_reboot",
            "prepare_participant_hangup", "apply_participant_hangup",
            "list_jobs", "get_job",
            "get_fleet_status", "get_device", "get_room", "list_alerts",
            "get_sweep", "get_log", "get_dial_direction", "set_dial_direction"}
        self.assertTrue(required <= set(TOOL_SPECS))

        # Dial direction (#338): "config" clears the override.
        self.server.call_tool("get_dial_direction", {})
        self.assertEqual(self.api.calls[-1][:2],
                         ("GET", "/api/settings/dial-direction"))
        self.server.call_tool("set_dial_direction", {"direction": "codec"})
        self.assertEqual(self.api.calls[-1][:3],
                         ("POST", "/api/settings/dial-direction",
                          {"direction": "codec"}))
        self.server.call_tool("set_dial_direction", {"direction": "config"})
        self.assertEqual(self.api.calls[-1][2], {"direction": None})
        with self.assertRaises(APIError):
            self.server.call_tool("set_dial_direction", {"direction": "sideways"})

        # Schedule dispatch
        self.assertEqual(self.server.call_tool("list_series", {})["series"][0]["name"], "Class")
        self.assertEqual(self.server.call_tool("get_series", {"series_id": 7})["name"], "Class")
        with self.assertRaises(APIError):
            self.server.call_tool("get_series", {"series_id": 999})
        self.server.call_tool("create_series", {"name": "Math", "vmr_alias": "60001",
                                                "start_time": "09:00", "end_time": "10:00",
                                                "participants": ["Room1"]})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/series")
        # The server requires the complete field set on update (web.py
        # validates every one), so the tool's declared schema does too.
        self.server.call_tool("update_series", {
            "series_id": 7, "name": "New", "vmr_alias": "60001",
            "start_time": "09:00", "end_time": "10:00",
            "participants": ["Room1"]})
        self.assertEqual(self.api.calls[-1][2]["id"], 7)
        self.server.call_tool("copy_series", {"series_id": 7})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/series/7/copy")
        self.server.call_tool("retire_series", {"series_id": 7})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/series/7")
        self.server.call_tool("list_occurrences", {"from": "2026-01-01", "to": "2026-01-02"})
        self.assertEqual(self.api.calls[-1][3]["from"], "2026-01-01")
        self.server.call_tool("get_occurrence", {"occurrence_id": 12})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/occurrences/12")
        # One class on one date (#312), as opposed to the exception day
        # below, which calls off every class on that date.
        self.server.call_tool("cancel_occurrence",
                              {"occurrence_id": 12, "reason": "field trip"})
        self.assertEqual(self.api.calls[-1][0], "POST")
        self.assertEqual(self.api.calls[-1][1],
                         "/api/schedule/occurrences/12/cancel")
        self.assertEqual(self.api.calls[-1][2]["reason"], "field trip")
        self.server.call_tool("cancel_occurrence", {"occurrence_id": 12})
        self.assertEqual(self.api.calls[-1][2]["reason"], "")
        self.server.call_tool("uncancel_occurrence", {"occurrence_id": 12})
        self.assertEqual(self.api.calls[-1][0], "DELETE")
        self.assertEqual(self.api.calls[-1][1],
                         "/api/schedule/occurrences/12/cancel")
        self.server.call_tool("list_exceptions", {})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/exceptions")
        self.server.call_tool("add_exception_day", {"date": "2026-11-25", "reason": "Break"})
        self.assertEqual(self.api.calls[-1][2]["reason"], "Break")
        self.server.call_tool("remove_exception_day", {"date": "2026-11-25"})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/exceptions/2026-11-25")

        # VMRs
        self.server.call_tool("list_vmrs", {})
        self.assertEqual(self.api.calls[-1][1], "/api/vmrs")
        self.server.call_tool("create_vmr", {"name": "Conf", "alias": "60002"})
        self.assertEqual(self.api.calls[-1][1], "/api/vmrs")
        self.server.call_tool("delete_vmr", {"vmr_id": 3})
        self.assertEqual(self.api.calls[-1][1], "/api/vmrs/3")

        # Imports
        self.server.call_tool("import_schedule_dry_run", {"csv_text": "a,b\n"})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/import/dry-run")
        self.server.call_tool("import_schedule_commit", {"csv_text": "a,b\n", "confirm_token": "sha"})
        self.assertEqual(self.api.calls[-1][4]["confirm_token"], "sha")

        # The export (#312). No arguments, and the JSON form rather than
        # the zip -- an agent can read a CSV body and cannot read an
        # archive.
        self.assertEqual(TOOL_SPECS["export_schedule"]["properties"], {})
        self.server.call_tool("export_schedule", {})
        self.assertEqual(self.api.calls[-1][0], "GET")
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/export")
        self.assertEqual(self.api.calls[-1][3], {"format": "json"})

        # Operations & Jobs
        self.server.call_tool("start_codec_config_snapshot", {"rooms": ["R1"]})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/codec/config-snapshot")
        self.server.call_tool("prepare_listenport", {"rooms": ["Room"]})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/codec/listenport/prepare")
        self.server.call_tool("prepare_reboot", {"rooms": ["Room"]})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/codec/reboot/prepare")
        self.server.call_tool("apply_reboot", {"plan": {"kind": "reboot"}})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/codec/reboot/apply")
        self.server.call_tool("list_jobs", {})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/jobs")
        self.server.call_tool("get_job", {"job_id": "job-123"})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/jobs/job-123")

        with self.assertRaises(APIError):
            self.server.call_tool("unknown_tool", {})

    def test_fleet_reads_dispatch_to_their_endpoints(self):
        """#284: the read side has to be reachable through the adapter, or
        'read current state before making a mutation' is unfollowable."""
        status = self.server.call_tool("get_fleet_status", {})
        self.assertEqual(self.api.calls[-1][:2], ("GET", "/api/status"))
        self.assertEqual(len(status["devices"]), 3)
        # An unfiltered read is the endpoint's payload, unannotated.
        self.assertNotIn("status_filter", status)

        self.server.call_tool("list_alerts", {})
        self.assertEqual(self.api.calls[-1][:2], ("GET", "/api/alerts"))
        self.server.call_tool("get_sweep", {})
        self.assertEqual(self.api.calls[-1][:2], ("GET", "/api/sweep"))
        self.server.call_tool("get_log", {})
        self.assertEqual(self.api.calls[-1][:2], ("GET", "/api/log"))
        self.server.call_tool("get_db_stats", {})
        self.assertEqual(self.api.calls[-1][:2], ("GET", "/api/db-stats"))

    def test_device_and_room_names_are_escaped_into_the_path(self):
        """Room names are display strings with spaces in them (#284)."""
        self.server.call_tool("get_device",
                              {"name": "South Oakcrest DL Room 1"})
        self.assertEqual(self.api.calls[-1][1],
                         "/api/device/South%20Oakcrest%20DL%20Room%201")
        self.server.call_tool("get_room", {"name": "Forestview DL"})
        self.assertEqual(self.api.calls[-1][1], "/api/room/Forestview%20DL")
        # A slash in a name must not invent a path segment.
        self.server.call_tool("get_device", {"name": "Cart 2/A?x=1"})
        self.assertEqual(self.api.calls[-1][1],
                         "/api/device/Cart%202%2FA%3Fx%3D1")

    def test_fleet_status_filter_narrows_devices_but_not_the_summary(self):
        down = self.server.call_tool("get_fleet_status", {"status": "DOWN"})
        self.assertEqual([d["name"] for d in down["devices"]],
                         ["South Oakcrest DL Room 1"])
        self.assertEqual(down["status_filter"], ["DOWN"])
        # The summary describes the fleet, not the filtered slice — a
        # narrowed read that also said "total: 1" would be a lie.
        self.assertEqual(down["summary"]["total"], 3)
        self.assertEqual(down["school_hours"], "07:30-15:30")

        failing = self.server.call_tool("get_fleet_status",
                                        {"status": ["DOWN", "WARN"]})
        self.assertEqual(sorted(d["name"] for d in failing["devices"]),
                         ["Forestview DL", "South Oakcrest DL Room 1"])
        # Case is not the caller's problem.
        self.assertEqual(
            len(self.server.call_tool("get_fleet_status",
                                      {"status": " down "})["devices"]), 1)

    def test_an_unknown_status_filter_is_an_error_not_an_empty_fleet(self):
        with self.assertRaises(APIError) as ctx:
            self.server.call_tool("get_fleet_status", {"status": "BROKEN"})
        message = str(ctx.exception)
        self.assertIn("get_fleet_status: unknown status: BROKEN", message)
        self.assertIn("DOWN", message)

    def test_a_status_filter_of_the_wrong_type_names_the_argument(self):
        """#272 again: the failure has to read as the client mistake it is,
        not as the repr of whatever Python raised first."""
        for bad in (3, 0, True, {"DOWN": True}, ["DOWN", 7]):
            with self.assertRaises(APIError) as ctx:
                self.server.call_tool("get_fleet_status", {"status": bad})
            self.assertIn("get_fleet_status: status must be one of",
                          str(ctx.exception))

    def test_every_required_list_is_enforced_before_dispatch(self):
        """#272: a missing required argument must name the tool and every
        missing key, not surface as the bare repr of a KeyError."""
        for name, schema in TOOL_SPECS.items():
            required = schema.get("required")
            if not required:
                continue
            calls_before = len(self.api.calls)
            response = self.server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": {}}})
            self.assertTrue(response["result"]["isError"], name)
            message = response["result"]["content"][0]["text"]
            self.assertIn(name, message)
            self.assertIn("missing required argument", message)
            for key in required:
                self.assertIn(key, message,
                              f"{name} must report every missing key")
            self.assertEqual(len(self.api.calls), calls_before,
                             f"{name} must not dispatch with missing arguments")

    def test_all_missing_keys_are_reported_not_just_the_first(self):
        with self.assertRaises(APIError) as ctx:
            self.server.call_tool("list_occurrences", {})
        self.assertIn("list_occurrences: missing required argument(s): "
                      "from, to", str(ctx.exception))

    def test_a_complete_call_still_dispatches(self):
        self.server.call_tool("get_job", {"job_id": "job-9"})
        self.assertEqual(self.api.calls[-1][1], "/api/agent/jobs/job-9")

    def test_pause_and_resume_series_dispatch(self):
        self.server.call_tool("pause_series", {"series_id": 42})
        method, path, body, query, multipart = self.api.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/api/schedule/series/42/pause")
        self.assertEqual(body, {"paused": True})

        self.server.call_tool("resume_series", {"series_id": 42})
        method, path, body, query, multipart = self.api.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/api/schedule/series/42/pause")
        self.assertEqual(body, {"paused": False})

        self.server.call_tool("unpause_series", {"series_id": 42})
        method, path, body, query, multipart = self.api.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/api/schedule/series/42/pause")
        self.assertEqual(body, {"paused": False})

    def test_zoom_meeting_tools_dispatch_to_their_endpoints(self):
        """#372: create and read back, with the host and topic required."""
        self.assertEqual(TOOL_SPECS["zoom_create_meeting"]["required"],
                         ["host_email", "topic"])
        args = {"host_email": "teacher@example.org", "topic": "ETC Zoom",
                "date": "2026-11-05", "start_time": "08:30",
                "end_time": "10:00"}
        self.server.call_tool("zoom_create_meeting", args)
        self.assertEqual(self.api.calls[-1][:3],
                         ("POST", "/api/zoom/meetings", args))
        self.server.call_tool("zoom_get_meeting",
                              {"meeting_id": "81234567890"})
        self.assertEqual(self.api.calls[-1][:2],
                         ("GET", "/api/zoom/meetings/81234567890"))
        with self.assertRaises(APIError):
            self.server.call_tool("zoom_create_meeting",
                                  {"host_email": "teacher@example.org"})

    def test_tutoring_tools_dispatch_to_their_endpoints(self):
        """#375: reads plus an import pair shaped like the schedule's."""
        self.assertTrue({"list_tutoring_sessions", "get_tutoring_session",
                         "import_tutoring_schedule_dry_run",
                         "import_tutoring_schedule_commit"} <= set(TOOL_SPECS))
        self.assertEqual(TOOL_SPECS["get_tutoring_session"]["required"],
                         ["session_id"])
        self.assertEqual(TOOL_SPECS["import_tutoring_schedule_commit"]
                         ["required"], ["csv_text", "confirm_token"])

        self.server.call_tool("list_tutoring_sessions", {})
        method, path, _body, query, _mp = self.api.calls[-1]
        self.assertEqual((method, path), ("GET", "/api/tutoring/sessions"))
        self.assertEqual(query, {"date": None, "week": None})
        self.server.call_tool("list_tutoring_sessions",
                              {"week": "2026-10-05",
                               "status": ["late_start", "NOT_STARTED"]})
        self.assertEqual(self.api.calls[-1][3],
                         {"date": None, "week": "2026-10-05",
                          "status": "late_start,not_started"})
        self.server.call_tool("list_tutoring_sessions",
                              {"date": "2026-10-06", "status": "live"})
        self.assertEqual(self.api.calls[-1][3]["status"], "live")

        self.server.call_tool("get_tutoring_session", {"session_id": 12})
        self.assertEqual(self.api.calls[-1][:2],
                         ("GET", "/api/tutoring/sessions/12"))

        self.server.call_tool("import_tutoring_schedule_dry_run",
                              {"csv_text": "10/5/2026,TO\n"})
        method, path, _body, _query, multipart = self.api.calls[-1]
        self.assertEqual((method, path),
                         ("POST", "/api/tutoring/import/dry-run"))
        self.assertEqual(multipart, {"file": ("tutoring.csv",
                                              "10/5/2026,TO\n")})
        self.server.call_tool("import_tutoring_schedule_dry_run",
                              {"csv_text": "x", "summary": True})
        self.assertEqual(self.api.calls[-1][4],
                         {"file": ("tutoring.csv", "x"), "summary": "1"})
        self.server.call_tool("import_tutoring_schedule_commit",
                              {"csv_text": "x", "confirm_token": "sha"})
        self.assertEqual(self.api.calls[-1][1], "/api/tutoring/import/commit")
        self.assertEqual(self.api.calls[-1][4]["confirm_token"], "sha")

    def test_a_tutoring_status_typo_is_an_error_not_an_empty_list(self):
        for status in ("lost", ["live", "gone"], 7, {"live": 1}):
            with self.subTest(status=status), self.assertRaises(APIError) as ctx:
                self.server.call_tool("list_tutoring_sessions",
                                      {"status": status})
            self.assertIn("list_tutoring_sessions", str(ctx.exception))
        self.assertFalse(any(c[1] == "/api/tutoring/sessions"
                             for c in self.api.calls))

    def test_the_tutoring_state_enum_is_the_monitors(self):
        from sentinel.tutoring.states import STATES
        enum = TOOL_SPECS["list_tutoring_sessions"]["properties"]["status"][
            "oneOf"][0]["enum"]
        self.assertEqual(enum, list(STATES))

    def test_tutoring_variance_filter_dispatches(self):
        """#454: one code, a list, or "any", as the endpoint's variance=."""
        self.server.call_tool("list_tutoring_sessions", {"variance": "any"})
        self.assertEqual(self.api.calls[-1][3],
                         {"date": None, "week": None, "variance": "any"})
        self.server.call_tool("list_tutoring_sessions",
                              {"week": "2026-10-05", "status": "completed",
                               "variance": ["late_start", " EARLY_END "]})
        self.assertEqual(self.api.calls[-1][3],
                         {"date": None, "week": "2026-10-05",
                          "status": "completed",
                          "variance": "late_start,early_end"})
        self.server.call_tool("list_tutoring_sessions",
                              {"variance": "short_together"})
        self.assertEqual(self.api.calls[-1][3]["variance"], "short_together")
        # Absent, empty and an empty list are no filter.
        for empty in ("", []):
            self.server.call_tool("list_tutoring_sessions",
                                  {"variance": empty})
            self.assertNotIn("variance", self.api.calls[-1][3])

    def test_a_tutoring_variance_typo_is_an_error_not_an_empty_list(self):
        for variance in ("late", ["any", "early"], 7, {"any": 1},
                         "not_started"):
            with self.subTest(variance=variance), \
                    self.assertRaises(APIError) as ctx:
                self.server.call_tool("list_tutoring_sessions",
                                      {"variance": variance})
            self.assertIn("list_tutoring_sessions", str(ctx.exception))
            self.assertIn("variance", str(ctx.exception))
        self.assertFalse(any(c[1] == "/api/tutoring/sessions"
                             for c in self.api.calls))

    def test_the_tutoring_variance_enum_is_the_evaluators(self):
        from sentinel.tutoring.states import VARIANCES
        spec = TOOL_SPECS["list_tutoring_sessions"]["properties"]["variance"]
        self.assertEqual(spec["oneOf"][0]["enum"], list(VARIANCES) + ["any"])
        self.assertEqual(spec["oneOf"][1]["items"]["enum"],
                         list(VARIANCES) + ["any"])

    def test_an_unknown_tool_error_is_unchanged(self):
        with self.assertRaises(APIError) as ctx:
            self.server.call_tool("nope", {})
        self.assertEqual(str(ctx.exception), "unknown tool: nope")

    def test_protocol_initialize_list_call_error_and_stdio(self):
        initialized = self.server.handle({"jsonrpc": "2.0", "id": 1,
                                          "method": "initialize"})
        self.assertIn("tools", initialized["result"]["capabilities"])
        listed = self.server.handle({"jsonrpc": "2.0", "id": 2,
                                      "method": "tools/list"})
        self.assertGreater(len(listed["result"]["tools"]), 20)
        called = self.server.handle({"jsonrpc": "2.0", "id": 3,
                                     "method": "tools/call",
                                     "params": {"name": "list_vmrs"}})
        self.assertFalse(called["result"].get("isError", False))
        failed = self.server.handle({"jsonrpc": "2.0", "id": 4,
                                     "method": "tools/call",
                                     "params": {"name": "nope"}})
        self.assertTrue(failed["result"]["isError"])
        self.assertIsNone(self.server.handle(
            {"method": "notifications/initialized"}))
        unknown = self.server.handle({"jsonrpc": "2.0", "id": 99, "method": "foo/bar"})
        self.assertEqual(unknown["error"]["code"], -32601)

        source = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 5,
                                         "method": "ping"}) + "\n" +
                             "bad-json\n")
        output = io.StringIO()
        self.server.run(source, output)
        lines = output.getvalue().strip().split("\n")
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["id"], 5)
        self.assertEqual(json.loads(lines[1])["error"]["code"], -32700)


class TokenResolutionTests(unittest.TestCase):
    def test_resolve_token_precedence_and_missing_error(self):
        self.assertEqual(
            resolve_token("  flag-tok  ", {TOKEN_ENV: "env-tok"}),
            "flag-tok",
        )
        self.assertEqual(
            resolve_token(None, {TOKEN_ENV: "  env-tok  "}),
            "env-tok",
        )
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.json"
            with self.assertRaises(ValueError) as ctx:
                resolve_token(None, {}, config_path=missing)
            self.assertIn("--token", str(ctx.exception))
            self.assertIn(TOKEN_ENV, str(ctx.exception))

    def test_config_fallback_is_opt_in(self):
        # schedule_sync takes any --url: with no token it must fail, not send
        # the checkout's fleet key there.
        with self.assertRaises(ValueError) as ctx:
            resolve_token(None, {})
        self.assertNotIn("sentinel_config.json", str(ctx.exception))

    def test_resolve_token_falls_back_to_repo_config(self):
        # A desktop MCP client spawns the adapter without the login shell's
        # exports; the checkout's config still supplies the key.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "sentinel_config.json"
            cfg.write_text(json.dumps({"web": {"api_token": " cfg-tok "}}))
            self.assertEqual(resolve_token(None, {}, config_path=cfg),
                             "cfg-tok")
            self.assertEqual(
                resolve_token(None, {TOKEN_ENV: "env-tok"}, config_path=cfg),
                "env-tok")
            cfg.write_text("{not json")
            with self.assertRaises(ValueError):
                resolve_token(None, {}, config_path=cfg)

    def test_sentinel_mcp_cli_starts_without_token_and_uses_env(self):
        import sys
        from unittest.mock import patch
        sys.path.insert(0, str(ROOT / "tools"))
        import sentinel_mcp

        seen = {}

        class FakeServer:
            def __init__(self, api, deploy=None):
                seen["api"] = api
                seen["deploy"] = deploy

            def run(self, _stdin, _stdout):
                seen["ran"] = True

        # No token anywhere: it still starts (so the client connects) and
        # every API call names where a token can come from.
        stderr = io.StringIO()
        with patch.dict("os.environ", {TOKEN_ENV: ""}, clear=False), \
             patch.object(sentinel_mcp, "resolve_token",
                          side_effect=ValueError(MISSING_TOKEN)), \
             patch.object(sentinel_mcp, "MCPServer", FakeServer), \
             patch.object(sys, "stderr", stderr):
            rc = sentinel_mcp.main([])
        self.assertEqual(rc, 0)
        self.assertTrue(seen["ran"])
        self.assertIn(TOKEN_ENV, stderr.getvalue())
        with self.assertRaises(APIError) as ctx:
            seen["api"].request("GET", "/api/status")
        self.assertIn("--token", str(ctx.exception))
        self.assertIn("sentinel_config.json", str(ctx.exception))

        with patch.dict("os.environ", {TOKEN_ENV: "env-secret"}), \
             patch.object(sentinel_mcp, "MCPServer", FakeServer):
            rc = sentinel_mcp.main(["--base-url", "http://host:8090"])
        self.assertEqual(rc, 0)
        self.assertTrue(seen["ran"])
        self.assertEqual(seen["api"].token, "env-secret")
        self.assertEqual(seen["api"].base_url, "http://host:8090")
        # The upgrade tools sign for the same host (#551).
        self.assertEqual(seen["deploy"].base_url, "http://host:8090")


class UpgradeToolTests(unittest.TestCase):
    """The five upgrade tools (#551) go to the deploy client, not the API."""

    class FakeDeploy:
        def __init__(self):
            self.calls = []

        def prepare(self, **kw):
            self.calls.append(("prepare", kw))
            return {"token": "t"}

        def apply(self, token, **kw):
            self.calls.append(("apply", token, kw))
            return {"accepted": True}

        def status(self):
            return {"reachable": True}

        def backups(self):
            return {"backups": []}

        def clear(self, upgrade_id, reason):
            self.calls.append(("clear", upgrade_id, reason))
            return {"journal": {"state": "cleared"}}

        def rollback(self, backup_id, **kw):
            self.calls.append(("rollback", backup_id, kw))
            return {"accepted": True}

    def test_dispatch_and_listing(self):
        deploy = self.FakeDeploy()
        server = MCPServer(api=None, deploy=deploy)
        names = {t["name"] for t in server.tools()}
        for name in ("upgrade_prepare", "upgrade_apply", "get_upgrade_status",
                     "list_upgrade_backups", "upgrade_rollback", "upgrade_clear_journal"):
            self.assertIn(name, names)
        server.call_tool("upgrade_prepare", {"version": "2.13.0"})
        server.call_tool("upgrade_apply", {"token": "t"})
        server.call_tool("upgrade_rollback", {"backup_id": "upgrade_x"})
        self.assertEqual(deploy.calls[0][1]["version"], "2.13.0")
        self.assertEqual(deploy.calls[1][:2], ("apply", "t"))
        self.assertFalse(deploy.calls[1][2]["allow_outside_window"])
        self.assertEqual(deploy.calls[2][:2], ("rollback", "upgrade_x"))
        result = server.call_tool("upgrade_clear_journal", {
            "upgrade_id": "u1", "reason": "operator inspected"})
        self.assertEqual(result["journal"]["state"], "cleared")
        self.assertEqual(deploy.calls[3], ("clear", "u1", "operator inspected"))
        with self.assertRaises(APIError):
            server.call_tool("upgrade_clear_journal", {"upgrade_id": "u1"})
        with self.assertRaises(APIError):
            server.call_tool("upgrade_apply", {})

    def test_without_a_deploy_client_the_tools_say_so(self):
        with self.assertRaises(APIError) as caught:
            MCPServer(api=None).call_tool("get_upgrade_status", {})
        self.assertIn("not set up", str(caught.exception))


class ListJobsToolTests(unittest.TestCase):
    """list_jobs is small by default whatever the server's version: a
    server without the summary parameters ignores them and sends every
    job's full result, so the adapter trims as well."""

    class ServerAPI:
        def __init__(self, listing):
            self.listing = listing
            self.calls = []

        def request(self, method, path, body=None, query=None,
                    multipart=None):
            self.calls.append((method, path, query))
            return json.loads(json.dumps(self.listing))

    def setUp(self):
        from fixtures import finished_jobs
        manager = finished_jobs(
            *[("codec_config_snapshot",
               {"devices": [{"raw": "x" * 20000}] * 10})] * 3,
            ("listenport_apply", RuntimeError("codec refused")),
            ("codec_config_apply", {"ok": False, "counts": {"failed": 1}}))
        # What a server from before the parameters sends for any query.
        self.old_server = manager.list()

    def call(self, listing, args=None):
        api = self.ServerAPI(listing)
        result = MCPServer(api).call_tool("list_jobs", args or {})
        return api.calls[-1], result

    # -- get_job ------------------------------------------------------

    PLAN = {"id": "j1", "operation": "codec_config_prepare",
            "status": "succeeded", "submitted_at": "t0", "started_at": "t0",
            "finished_at": "t1", "error": None,
            "result": {"kind": "codec_config", "allow_risky": False,
                       "summary": {"rooms_to_write": 2},
                       "room_settings": {"A": {}, "B": {}},
                       "rows": [{"device_name": "A", "settings": ["x" * 5000]},
                                {"device_name": "B", "settings": []}],
                       "errors": []}}

    def get_job(self, args, served=None):
        api = self.ServerAPI(served or self.PLAN)
        result = MCPServer(api).call_tool("get_job", {"job_id": "j1", **args})
        return api.calls[-1], result

    def test_get_job_is_the_whole_job_by_default(self):
        # prepare -> apply hands the plan back exactly as it came.
        (method, path, query), result = self.get_job({})
        self.assertEqual((method, path), ("GET", "/api/agent/jobs/j1"))
        self.assertEqual(query, {"summary": None, "room": None})
        self.assertEqual(result, self.PLAN)

    def test_get_job_narrows_an_old_servers_whole_answer(self):
        (_, _, query), result = self.get_job({"summary": True})
        self.assertEqual(query, {"summary": "1", "room": None})
        self.assertNotIn("result", result)
        self.assertEqual(result["result_summary"], {"rooms_to_write": 2})
        self.assertEqual(result["result_lengths"]["rows"], 2)

        (_, _, query), result = self.get_job({"rooms": [" b ", "Z"]})
        self.assertEqual(query, {"summary": None, "room": ["b", "Z"]})
        self.assertEqual([row["device_name"]
                          for row in result["result"]["rows"]], ["B"])
        self.assertEqual(result["result"]["room_settings"], {"A": {}, "B": {}})
        self.assertEqual(result["result_filter"]["dropped"], {"rows": 1})
        self.assertEqual(result["result_filter"]["not_found"], ["Z"])
        self.assertLess(len(json.dumps(result)), 1500)

    def test_get_job_passes_a_new_servers_narrowed_answer_through(self):
        from sentinel.jobs import narrow_job
        served = narrow_job(self.PLAN, rooms=["B", "Z"])
        _, result = self.get_job({"rooms": ["B", "Z"]}, served=served)
        self.assertEqual(result, json.loads(json.dumps(served)))
        self.assertEqual(result["result_filter"]["dropped"], {"rows": 1})
        served = narrow_job(self.PLAN, summary=True, rooms=["B"])
        _, result = self.get_job({"summary": True, "rooms": ["B"]},
                                 served=served)
        self.assertEqual(result, json.loads(json.dumps(served)))

    def test_get_job_refuses_bad_arguments_before_asking(self):
        for args in ({"summary": "yes"}, {"rooms": "A"}, {"rooms": []},
                     {"rooms": ["A", ""]}, {"rooms": [1]}):
            with self.subTest(args=args):
                api = self.ServerAPI(self.PLAN)
                with self.assertRaises(APIError):
                    MCPServer(api).call_tool("get_job",
                                             {"job_id": "j1", **args})
                self.assertEqual(api.calls, [])

    def test_a_running_job_and_a_list_of_names_are_left_alone(self):
        from sentinel.jobs import narrow_job
        running = dict(self.PLAN, status="running", result=None)
        out = narrow_job(running, rooms=["A"])
        self.assertIsNone(out["result"])
        self.assertEqual(out["result_filter"]["kept"], {})
        # A list of bare room names is not a list of room rows.
        check = dict(self.PLAN, result={"drifted": ["A", "B"], "read": 2})
        self.assertEqual(narrow_job(check, rooms=["A"])["result"],
                         {"drifted": ["A", "B"], "read": 2})

    def test_get_job_schema_names_the_options(self):
        schema = TOOL_SPECS["get_job"]
        self.assertEqual(schema["required"], ["job_id"])
        self.assertEqual(set(schema["properties"]),
                         {"job_id", "summary", "rooms"})

    def test_asks_for_the_summary_form(self):
        (method, path, query), _ = self.call(self.old_server)
        self.assertEqual((method, path), ("GET", "/api/agent/jobs"))
        self.assertEqual(query, {"summary": "1", "limit": 20,
                                 "operation": None, "status": None})
        (_, _, query), _ = self.call(self.old_server, {
            "limit": 2, "operation": "codec_config_snapshot",
            "status": "succeeded"})
        self.assertEqual(query, {"summary": "1", "limit": 2,
                                 "operation": "codec_config_snapshot",
                                 "status": "succeeded"})

    def test_a_full_response_from_an_old_server_is_trimmed_here(self):
        self.assertGreater(len(json.dumps(self.old_server)), 600000)
        _, result = self.call(self.old_server)
        self.assertLess(len(json.dumps(result)), 3000)
        self.assertEqual([job["operation"] for job in result["completed"]],
                         ["codec_config_apply", "listenport_apply"]
                         + ["codec_config_snapshot"] * 3)
        for job in result["completed"]:
            self.assertNotIn("result", job)
        self.assertEqual(result["completed"][0]["result_counts"],
                         {"failed": 1})
        self.assertEqual(result["completed"][1]["error"]["message"],
                         "codec refused")
        self.assertEqual(result["total_completed"], 5)
        self.assertIn("get_job", result["note"])

        _, result = self.call(self.old_server, {"limit": 1,
                                                "status": "failed"})
        self.assertEqual([job["operation"] for job in result["completed"]],
                         ["listenport_apply"])
        _, result = self.call(self.old_server, {
            "operation": "codec_config_snapshot", "limit": 2})
        self.assertEqual(len(result["completed"]), 2)
        self.assertEqual(result["matched"], 3)

    def test_a_new_servers_summary_passes_through(self):
        from sentinel.jobs import summary_listing
        served = summary_listing(self.old_server, limit=2)
        _, result = self.call(served, {"limit": 2})
        self.assertEqual(result, json.loads(json.dumps(served)))
        self.assertEqual(result["matched"], 5)

    def test_full_is_opt_in(self):
        (_, _, query), result = self.call(self.old_server, {
            "full": True, "limit": 1, "operation": "codec_config_snapshot"})
        self.assertEqual(query["summary"], "0")
        self.assertEqual(len(result["completed"]), 1)
        self.assertEqual(len(result["completed"][0]["result"]["devices"]),
                         10)
        self.assertNotIn("note", result)

    def test_bad_arguments_never_reach_the_server(self):
        for args in ({"limit": 0}, {"limit": "5"}, {"limit": True},
                     {"limit": 1001}, {"status": "running"},
                     {"operation": 7}, {"full": "yes"}):
            with self.subTest(args=args):
                api = self.ServerAPI(self.old_server)
                with self.assertRaises(APIError) as ctx:
                    MCPServer(api).call_tool("list_jobs", args)
                self.assertIn("list_jobs:", str(ctx.exception))
                self.assertEqual(api.calls, [])

    def test_schema(self):
        schema = TOOL_SPECS["list_jobs"]
        self.assertEqual(set(schema["properties"]),
                         {"limit", "operation", "status", "full"})
        self.assertNotIn("required", schema)
        self.assertEqual(schema["properties"]["status"]["enum"],
                         ["succeeded", "failed"])
        self.assertEqual(schema["properties"]["full"]["type"], "boolean")


if __name__ == "__main__":
    unittest.main()
