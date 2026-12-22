"""Applying the schedule to a running server over the API (#349).

`tests/test_schedule_apply.py` covers the planner and the writer. What is
new here is the route around them: the stale check and its `force`, the
dry run, the database backup taken from a live connection, Pexip deletes
for retired rooms, and the two id-preserving edits (VMR, external room)
with the MCP tools that reach them.
"""

import tempfile
import unittest
from pathlib import Path

from sentinel import schedule_files as sf
from sentinel.config import DeviceConfig
from sentinel.db import DB
from sentinel.mcp_adapter import MCPServer, TOOL_SPECS
from sentinel.service import SentinelService
from sentinel.web import create_app

from fixtures import make_config
from helpers import FakePexipConfig, authenticated_client

TOKEN = "sekrit"
ZOOM = "12345678901@zoomcrc.com"
ZOOM_MOVED = "10987654321@zoomcrc.com"


class FakeAPI:
    def __init__(self):
        self.calls = []

    def request(self, method, path, body=None, query=None, multipart=None):
        self.calls.append((method, path, body))
        return {}


class ScheduleApplyApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = make_config(devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org"),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org"),
        ])
        self.service = SentinelService(
            config=config, db=DB(Path(self.tmp.name) / "sentinel_history.db"))
        # No scheduler thread in a test, so this would materialize inline
        # and talk to Pexip; the route calling it is all that matters here.
        self.materialized = []
        self.service.trigger_materialize = (
            lambda: self.materialized.append(True))
        self.client = authenticated_client(create_app(self.service), TOKEN)

    def tearDown(self):
        self.service.db.close()
        self.tmp.cleanup()

    def post(self, path, body):
        return self.client.post(path, json=body,
                                headers={"X-CSRF-Token": TOKEN})

    def export(self):
        payload = self.client.get(
            "/api/schedule/export?format=json").get_json()
        files = {name: payload["files"][name] for name in sf.CSV_FILES}
        return files, payload["metadata"]["fingerprint"]

    def add_room(self, alias="60001", name="Spanish 1"):
        response = self.post("/api/vmrs", {"name": name, "alias": alias})
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["id"]

    def test_dry_run_plans_and_writes_nothing(self):
        vmr_id = self.add_room()
        files, fingerprint = self.export()
        files[sf.ROOMS_FILE] = sf.write_csv(sf.COLUMNS[sf.ROOMS_FILE], [])

        response = self.post("/api/schedule/apply", {
            "files": files, "base_fingerprint": fingerprint, "dry_run": True})

        body = response.get_json()
        self.assertEqual(response.status_code, 200, body)
        self.assertFalse(body["applied"])
        self.assertEqual(body["counts"]["rooms"]["retire"], 1)
        self.assertTrue(self.service.db.schedule.get_vmr(vmr_id)["active"])
        self.assertFalse((Path(self.tmp.name) / "backups").exists())

    def test_apply_retires_a_room_backs_up_and_deletes_it_on_pexip(self):
        vmr_id = self.add_room()
        self.service.db.conn.execute(
            "UPDATE vmrs SET pexip_conference_id = 77 WHERE id = ?", (vmr_id,))
        self.service.db.conn.commit()
        self.service.orchestrator.pexip = FakePexipConfig()
        files, fingerprint = self.export()
        files[sf.ROOMS_FILE] = sf.write_csv(sf.COLUMNS[sf.ROOMS_FILE], [])

        response = self.post("/api/schedule/apply", {
            "files": files, "base_fingerprint": fingerprint})

        body = response.get_json()
        self.assertEqual(response.status_code, 200, body)
        self.assertTrue(body["applied"])
        self.assertFalse(self.service.db.schedule.get_vmr(vmr_id)["active"])
        self.assertEqual(self.service.orchestrator.pexip.deleted, ["77"])
        # The "by hand" note belongs to the offline tool; here it happened.
        self.assertEqual(body["notes"], [])
        self.assertTrue((Path(body["backup"]) / "sentinel_history.db").is_file())
        self.assertTrue(self.materialized)
        # The reply is the next export: its fingerprint is already current.
        _files, live_fingerprint = self.export()
        self.assertEqual(body["metadata"]["fingerprint"], live_fingerprint)
        self.assertEqual(body["files"][sf.ROOMS_FILE], files[sf.ROOMS_FILE])

    def test_a_moved_server_is_refused_with_the_diff_unless_forced(self):
        files, fingerprint = self.export()
        self.add_room(alias="60002", name="Added In The Web UI")

        refused = self.post("/api/schedule/apply", {
            "files": files, "base_fingerprint": fingerprint})
        self.assertEqual(refused.status_code, 409)
        self.assertTrue(refused.get_json()["stale"])
        self.assertIn("Added In The Web UI", refused.get_json()["diff"])
        self.assertIsNotNone(self.service.db.schedule.get_vmr_by_alias("60002"))

        forced = self.post("/api/schedule/apply", {
            "files": files, "base_fingerprint": fingerprint, "force": True})
        self.assertEqual(forced.status_code, 200, forced.get_json())
        self.assertFalse(
            self.service.db.schedule.get_vmr_by_alias("60002")["active"])

    def test_no_base_fingerprint_skips_the_stale_check(self):
        files, _fingerprint = self.export()
        self.add_room()
        response = self.post("/api/schedule/apply", {"files": files})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(response.get_json()["applied"])

    def test_plan_errors_are_a_422_and_nothing_is_written(self):
        files, fingerprint = self.export()
        del files[sf.CLASSES_FILE]
        response = self.post("/api/schedule/apply", {
            "files": files, "base_fingerprint": fingerprint})
        self.assertEqual(response.status_code, 422)
        self.assertIn(sf.CLASSES_FILE, response.get_json()["errors"][0])
        # Every error answer carries a description (#484).
        self.assertIn("nothing was written",
                      response.get_json()["description"])

    def test_the_bearer_token_reaches_the_new_routes(self):
        from helpers import TEST_API_TOKEN
        files, _fingerprint = self.export()
        client = create_app(self.service).test_client()
        response = client.post(
            "/api/schedule/apply", json={"files": files, "dry_run": True},
            headers={"Authorization": f"Bearer {TEST_API_TOKEN}"})
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_an_external_room_is_repointed_in_place(self):
        dest_id = self.post("/api/external-destinations", {
            "name": "RIVERVIEW French 2", "destination": ZOOM}).get_json()["id"]
        response = self.client.patch(
            f"/api/external-destinations/{dest_id}",
            json={"destination": ZOOM_MOVED},
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(response.status_code, 200, response.get_json())
        room = self.service.db.schedule.get_external_destination(dest_id)
        self.assertEqual(room["destination"], ZOOM_MOVED)
        self.assertEqual(room["name"], "RIVERVIEW French 2")

        missing = self.client.patch(
            "/api/external-destinations/999",
            json={"destination": ZOOM_MOVED},
            headers={"X-CSRF-Token": TOKEN})
        self.assertEqual(missing.status_code, 404)


class ScheduleApplyMcpTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.server = MCPServer(self.api)

    def test_the_three_tools_dispatch(self):
        self.assertTrue({"apply_schedule", "update_vmr",
                         "update_external_destination"} <= set(TOOL_SPECS))

        args = {"files": {"classes.csv": ""}, "base_fingerprint": "abc",
                "dry_run": True}
        self.server.call_tool("apply_schedule", args)
        self.assertEqual(self.api.calls[-1],
                         ("POST", "/api/schedule/apply", args))

        self.server.call_tool("update_vmr", {"vmr_id": 4, "name": "English"})
        self.assertEqual(self.api.calls[-1],
                         ("POST", "/api/vmrs", {"name": "English", "id": 4}))

        self.server.call_tool("update_external_destination",
                              {"destination_id": 7, "destination": ZOOM})
        self.assertEqual(self.api.calls[-1],
                         ("PATCH", "/api/external-destinations/7",
                          {"destination": ZOOM}))


if __name__ == "__main__":
    unittest.main()
