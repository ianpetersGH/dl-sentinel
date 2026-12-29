"""The Configs tab and its API (#537), the nightly read that feeds it, the
agent snapshot recording into it, and the MCP tools over it."""

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from sentinel.codec_config import slug
from sentinel.codec_history.nightly import (JOB_OPERATION, NIGHTLY_SETTING,
                                            NightlyConfigCheck)
from sentinel.jobs import JobBusyError
from sentinel.maintenance import MaintenanceThread
from sentinel.mcp_adapter import MCPServer

from fixtures import (IP_A, IP_B, ROOM_A, ROOM_B, TIMEZONE, WebTestCase,
                      authed_app, make_config, room, switch_device)
from helpers import (TEST_CSRF_TOKEN, TEST_TUTORING_PASSWORD,
                     TEST_TUTORING_USER)
from test_codec_history import FakeCodecReader, baseline_file, config_xml, live

ROOT = Path(__file__).resolve().parent.parent
ZONE = ZoneInfo(TIMEZONE)


def wait_for_job(service, job_id, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = service.agent_jobs.get(job_id)
        if job["status"] != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("job did not finish")


CSRF = {"X-CSRF-Token": TEST_CSRF_TOKEN}


class ConfigsWebCase(WebTestCase):
    def devices(self):
        return [room(ROOM_A, IP_A), room(ROOM_B, IP_B), switch_device()]

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / f"{slug(ROOM_A)}.txt").write_text(baseline_file(ROOM_A, IP_A),
                                                     encoding="utf-8")
        self.history = self.service.codec_history
        self.history.baseline_dir = self.dir
        self.reader = FakeCodecReader({
            ROOM_A: config_xml({"Audio DefaultVolume": "60"})})
        self.history.client_factory = self.reader


class ConfigsPageTest(ConfigsWebCase):
    def test_the_page_renders_with_its_tab_lit(self):
        body = self.client.get("/configs").get_data(as_text=True)
        self.assertIn('data-tab="configs" aria-current="page"', body)
        self.assertIn('import { start } from "/static/js/pages/configs.js";', body)
        self.assertIn("read-only", body)

    def test_the_tutoring_role_cannot_open_it(self):
        tutor = authed_app(self.service, username=TEST_TUTORING_USER,
                           password=TEST_TUTORING_PASSWORD)
        self.assertEqual(tutor.get("/api/codec-configs").status_code, 403)

    def test_the_table_has_one_row_per_codec_room(self):
        self.history.record_reads({ROOM_A: (live(), None)},
                                  at="2026-11-12T18:00:00")
        data = self.client.get("/api/codec-configs").get_json()
        rows = {r["room"]: r for r in data["rooms"]}
        self.assertEqual(set(rows), {ROOM_A, ROOM_B})
        self.assertEqual(rows[ROOM_A]["status"], "matches")
        self.assertEqual(rows[ROOM_B]["status"], "never_read")
        self.assertEqual(data["nightly"]["hour"], 18)
        self.assertIsNone(data["job"])

    def test_room_history_and_unknown_rooms(self):
        data = self.client.get(f"/api/codec-configs/rooms/{ROOM_A}").get_json()
        self.assertEqual(data["room"]["room"], ROOM_A)
        self.assertEqual(len(data["versions"]), 1)
        missing = self.client.get("/api/codec-configs/rooms/Switch")
        self.assertEqual(missing.status_code, 404)

    def test_diff_answers_and_refuses(self):
        self.history.record_reads(
            {ROOM_A: (live({"Audio DefaultVolume": "60"}), None)},
            at="2026-11-12T18:00:00")
        ok = self.client.get("/api/codec-configs/diff", query_string={
            "a": f"baseline:{ROOM_A}", "b": f"latest:{ROOM_A}", "all": "1"})
        self.assertEqual(ok.status_code, 200)
        body = ok.get_json()
        self.assertTrue(body["show_all"])
        self.assertEqual(body["counts"]["changed"], 1)
        self.assertEqual(
            self.client.get("/api/codec-configs/diff?a=1").status_code, 400)
        missing = self.client.get("/api/codec-configs/diff",
                                  query_string={"a": "1", "b": "999"})
        self.assertEqual(missing.status_code, 404)
        self.assertIn("999", missing.get_json()["description"])

    def test_download_is_the_snapshot_file(self):
        self.history.ensure_seeded()
        vid = self.history.room_row(ROOM_A)["baseline_version_id"]
        r = self.client.get(f"/api/codec-configs/versions/{vid}/download")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_data(as_text=True), baseline_file(ROOM_A, IP_A))
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertEqual(self.client.get(
            "/api/codec-configs/versions/999/download").status_code, 404)


class CheckNowTest(ConfigsWebCase):
    def post(self, body=None, **kw):
        return self.client.post("/api/codec-configs/check", json=body,
                                headers=CSRF, **kw)

    def test_check_now_reads_the_named_room_as_a_job(self):
        r = self.post({"rooms": [ROOM_A, ROOM_A]})
        self.assertEqual(r.status_code, 202)
        job = wait_for_job(self.service, r.get_json()["id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["operation"], JOB_OPERATION)
        self.assertEqual(job["result"]["drifted"], [ROOM_A])
        listed = self.client.get("/api/codec-configs").get_json()
        self.assertEqual(listed["job"]["id"], job["id"])
        self.assertTrue(all(p.startswith("/getxml?") for p in self.reader.paths))

    def test_check_all_reads_every_codec_room(self):
        r = self.post()
        job = wait_for_job(self.service, r.get_json()["id"])
        self.assertEqual(set(job["result"]["unread"]), {ROOM_B})

    def test_check_all_skips_a_paused_room_but_reads_it_when_named(self):
        next(d for d in self.service.config.devices
             if d.name == ROOM_B).monitor = False
        job = wait_for_job(self.service, self.post().get_json()["id"])
        self.assertEqual((job["result"]["read"], job["result"]["unread"]),
                         (1, {}))
        job = wait_for_job(self.service,
                           self.post({"rooms": [ROOM_B]}).get_json()["id"])
        self.assertEqual(set(job["result"]["unread"]), {ROOM_B})

    def test_bad_requests(self):
        for body, words in (([1], "JSON object"), ({"rooms": []}, "non-empty"),
                            ({"rooms": "A"}, "non-empty"),
                            ({"rooms": ["Nowhere"]}, "Nowhere"),
                            ({"rooms": ["Switch"]}, "Switch")):
            with self.subTest(body=body):
                r = self.post(body)
                self.assertEqual(r.status_code, 400)
                self.assertIn(words, r.get_json()["description"])

    def test_a_busy_runner_is_a_409(self):
        with mock.patch.object(self.service.agent_jobs, "start",
                               side_effect=JobBusyError("job x is running")):
            r = self.post()
        self.assertEqual(r.status_code, 409)

    def test_no_codec_rooms_is_a_400(self):
        self.service.config.devices[:] = [switch_device()]
        self.assertEqual(self.post().status_code, 400)


class AgentSnapshotRecordsTest(ConfigsWebCase):
    def test_the_snapshot_job_records_into_the_history(self):
        r = self.client.post("/api/agent/codec/config-snapshot",
                             json={"rooms": [ROOM_A]}, headers=CSRF)
        job = wait_for_job(self.service, r.get_json()["id"])
        self.assertEqual(job["status"], "succeeded", job["error"])
        self.assertEqual(job["result"]["devices"][0]["name"], ROOM_A)
        self.assertEqual(job["result"]["history"]["drifted"], [ROOM_A])
        self.assertEqual(self.history.room_row(ROOM_A)["status"], "drifted")


class RoomPageTest(ConfigsWebCase):
    def test_the_room_page_has_the_codec_config_block(self):
        body = self.client.get(f"/room/{ROOM_A}").get_data(as_text=True)
        self.assertIn('id="codec-config"', body)
        js = (ROOT / "sentinel/static/js/pages/room.js").read_text(encoding="utf-8")
        self.assertIn('getElementById("codec-config")', js)
        self.assertIn("/configs#room=", js)


class NightlyTest(unittest.TestCase):
    def setUp(self):
        from sentinel.db import DB
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.config = make_config(timezone=TIMEZONE)
        self.history = mock.Mock(config=self.config)
        self.history.codec_devices.return_value = list(self.config.devices)
        self.history.monitored_devices.return_value = list(self.config.devices)
        self.history.unread_rooms.return_value = [self.config.devices[1]]
        self.started = []
        self.busy = False
        self.logs = []
        self.nightly = NightlyConfigCheck(self.history, self.start, self.db,
                                          self.logs.append)

    def start(self, operation, fn):
        if self.busy:
            raise JobBusyError("busy")
        self.started.append((operation, fn))
        return {"id": str(len(self.started))}

    def at(self, hhmm, day=12):
        h, m = map(int, hhmm.split(":"))
        return datetime(2026, 11, day, h, m, tzinfo=ZONE)

    def test_nothing_before_the_hour_or_in_school_hours(self):
        self.assertIsNone(self.nightly.tick(self.at("17:59")))
        self.nightly.hour = 8
        self.assertIsNone(self.nightly.tick(self.at("09:00")))
        self.assertEqual(self.started, [])

    def test_one_pass_then_two_retries_an_hour_apart_for_unread_rooms(self):
        self.assertIsNotNone(self.nightly.tick(self.at("18:00")))
        operation, fn = self.started[0]
        self.assertEqual(operation, JOB_OPERATION)
        fn()
        self.history.check.assert_called_with(list(self.config.devices),
                                              how="nightly")
        self.assertIsNone(self.nightly.tick(self.at("18:30")))
        self.assertIsNotNone(self.nightly.tick(self.at("19:00")))
        self.started[1][1]()
        self.history.check.assert_called_with([self.config.devices[1]],
                                              how="nightly retry 1")
        self.assertIsNotNone(self.nightly.tick(self.at("20:05")))
        self.assertIsNone(self.nightly.tick(self.at("22:00")))
        self.assertEqual(len(self.started), 3)
        self.assertEqual(self.nightly.state()["passes"], 3)
        # A new evening starts over.
        self.assertIsNotNone(self.nightly.tick(self.at("18:00", day=13)))

    def test_no_unread_rooms_ends_the_evening(self):
        self.history.unread_rooms.return_value = []
        self.nightly.tick(self.at("18:00"))
        self.assertIsNone(self.nightly.tick(self.at("19:00")))
        self.assertIsNone(self.nightly.tick(self.at("20:00")))
        self.assertEqual(len(self.started), 1)

    def test_a_busy_runner_tries_again_next_tick(self):
        self.busy = True
        self.assertIsNone(self.nightly.tick(self.at("18:00")))
        self.assertEqual(self.nightly.state()["passes"], 0)
        self.busy = False
        self.assertIsNotNone(self.nightly.tick(self.at("18:05")))

    def test_a_corrupt_marker_starts_the_evening_over(self):
        for value in ("not json", "[1]"):
            with self.subTest(value=value):
                self.db.set_setting(NIGHTLY_SETTING, value)
                self.assertEqual(self.nightly.state()["passes"], 0)
                self.assertIsNotNone(self.nightly.tick(self.at("18:00")))

    def test_the_maintenance_thread_calls_it_and_survives_a_failure(self):
        calls = []
        thread = MaintenanceThread(self.db, self.logs.append, hour=99,
                                   config_check_fn=calls.append)
        thread.tick()
        self.assertEqual(len(calls), 1)
        thread.config_check_fn = mock.Mock(side_effect=RuntimeError("boom"))
        thread.tick()
        self.assertIn("nightly codec config check failed (boom)", self.logs[-1])

    def test_the_service_wires_it_into_maintenance(self):
        from fixtures import make_service
        service = make_service()
        self.addCleanup(service.db.close)
        self.assertEqual(service.maintenance_thread.config_check_fn,
                         service.codec_config_nightly.tick)


class McpToolsTest(unittest.TestCase):
    def setUp(self):
        self.calls = []

        class API:
            def request(api, method, path, body=None, query=None, **kw):
                self.calls.append((method, path, body, query))
                return {}
        self.server = MCPServer(API())

    def test_the_tools_call_the_config_endpoints(self):
        names = {t["name"] for t in self.server.tools()}
        self.assertTrue({"list_codec_configs", "get_codec_config_history",
                         "diff_codec_config", "start_codec_config_check"} <= names)
        self.server.call_tool("list_codec_configs", {})
        self.server.call_tool("get_codec_config_history", {"room": "A/B"})
        self.server.call_tool("diff_codec_config",
                              {"a": "baseline:A", "b": 7, "show_all": True})
        self.server.call_tool("start_codec_config_check", {"rooms": ["A"]})
        self.assertEqual(self.calls, [
            ("GET", "/api/codec-configs", None, None),
            ("GET", "/api/codec-configs/rooms/A%2FB", None, None),
            ("GET", "/api/codec-configs/diff", None,
             {"a": "baseline:A", "b": "7", "all": "1"}),
            ("POST", "/api/codec-configs/check", {"rooms": ["A"]}, None),
        ])


class SandboxDemoTest(unittest.TestCase):
    def test_the_demo_shows_every_status_and_reads_nothing(self):
        sys.path.insert(0, str(ROOT / "tools"))
        self.addCleanup(sys.path.remove, str(ROOT / "tools"))
        import sandbox_server
        import sandbox_showcase
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = sandbox_server.build_service(tmp.name,
                                               devices=sandbox_showcase.devices())
        self.addCleanup(service.db.close)
        sandbox_server.seed_config_demo(service, tmp.name,
                                        now=datetime(2026, 11, 12, 20, 0))
        statuses = {r["room"]: r["status"] for r in service.codec_history.rows()}
        self.assertEqual(sorted(set(statuses.values())),
                         ["different_codec", "drifted", "matches", "never_read",
                          "paused", "unread"])
        self.assertEqual({room: status for room, status in statuses.items()
                          if status != "matches"}, sandbox_server.CONFIG_DEMO_ROOMS)
        for device in service.config.devices:
            self.assertTrue(device.ip.startswith("192.0.2."))
        summary = service.codec_history.check(service.codec_history.codec_devices())
        self.assertEqual(summary["read"], 0)
        self.assertIn("sandbox", next(iter(summary["unread"].values())))


@unittest.skipUnless(shutil.which("node"), "node not available")
class ConfigsJsTest(unittest.TestCase):
    def run_js(self, script):
        runner = ('import * as c from "./sentinel/static/js/configs.js";\n'
                  + script)
        out = subprocess.run([shutil.which("node"), "--input-type=module",
                              "-e", runner], cwd=ROOT, capture_output=True,
                             text=True, encoding="utf-8", check=True)
        return json.loads(out.stdout)

    def test_filters_order_and_labels(self):
        res = self.run_js("""
        const now = new Date("2026-11-12T12:00:00");
        const rows = [
          {room: "B", status: "matches", last_confirmed_unchanged: "2026-11-11T18:00:00"},
          {room: "A", status: "drifted", last_confirmed_unchanged: "2026-08-10T15:46:34"},
          {room: "C", status: "never_read", last_confirmed_unchanged: null},
          {room: "D", status: "unread", last_confirmed_unchanged: "2026-11-01T18:00:00"},
          {room: "E", status: "different_codec", last_confirmed_unchanged: null},
          {room: "F", status: "paused", last_confirmed_unchanged: null},
        ];
        const names = rs => rs.map(r => r.room);
        console.log(JSON.stringify({
          sorted: names(c.sortRows(rows)),
          attention: names(c.filterRows(rows, "attention", 30, now)),
          drifted: names(c.filterRows(rows, "drifted", 30, now)),
          swapped: names(c.filterRows(rows, "different_codec", 30, now)),
          unread: names(c.filterRows(rows, "unread", 30, now)),
          stale: names(c.filterRows(rows, "stale", 30, now)),
          all: names(c.filterRows(rows, "all", 30, now)),
          counts: c.statusCounts(rows),
          when: [c.fmtWhen("2026-08-10T15:46:34"), c.fmtWhen(null)],
          ages: [c.ageText("2026-11-12T08:00:00", now),
                 c.ageText("2026-11-11T08:00:00", now),
                 c.ageText("2026-11-01T08:00:00", now), c.ageText(null, now),
                 c.daysSince("junk", now)],
        }));
        """)
        self.assertEqual(res["sorted"], ["C", "E", "F", "A", "D", "B"])
        self.assertEqual(res["attention"], ["A", "C", "D", "E"])
        self.assertEqual(res["drifted"], ["A"])
        self.assertEqual(res["swapped"], ["E"])
        self.assertEqual(res["unread"], ["C", "D"])
        self.assertEqual(res["stale"], ["A", "C", "E"])
        self.assertEqual(len(res["all"]), 6)
        self.assertEqual(res["counts"], "1 match the baseline, 1 drifted, "
                         "1 on a different codec, 1 unread, 1 never read, "
                         "1 paused")
        self.assertEqual(res["when"], ["2026-08-10 15:46", "—"])
        self.assertEqual(res["ages"], ["today", "yesterday", "11 days ago", "",
                                       None])

    def test_detail_baseline_and_version_text(self):
        res = self.run_js("""
        console.log(JSON.stringify({
          unread: c.statusDetail({status: "unread", last_error: "timed out",
                                  last_good_status: "drifted"}),
          never: c.statusDetail({status: "never_read", last_error: null}),
          swapped: c.statusDetail({status: "different_codec",
                                   device_change: "serial X -> Y"}),
          fw: c.statusDetail({status: "drifted", firmware_change: "a -> b"}),
          plain: c.statusDetail({status: "matches"}),
          base: c.baselineText({baseline_version_id: 1,
                                baseline_set_at: "2026-08-10T15:46:34",
                                baseline_source: "codec_configs/a.txt"}),
          none: c.baselineText({baseline_version_id: null}),
          label: c.versionLabel({id: 4, captured_at: "2026-11-12T18:00:00",
                                 source: "read", version: "ce9",
                                 is_baseline: false, is_latest: true}),
          label2: c.versionLabel({id: 1, captured_at: "2026-08-10T15:46:34",
                                  source: "baseline", version: null,
                                  is_baseline: true, is_latest: false}),
          changes: [c.changesText(null),
                    c.changesText({changed: 2, added: 1, removed: 3}),
                    c.changesText({changed: 0, added: 0, removed: 0})],
        }));
        """)
        self.assertEqual(res["unread"], "timed out; last good read had drifted")
        self.assertEqual(res["never"], "")
        self.assertEqual(res["swapped"], "serial X -> Y")
        self.assertEqual(res["fw"], "firmware a -> b")
        self.assertEqual(res["plain"], "")
        self.assertEqual(res["base"], "2026-08-10 (codec_configs/a.txt)")
        self.assertEqual(res["none"], "none on file")
        self.assertEqual(res["label"], "#4 2026-11-12 18:00 read, ce9 [latest]")
        self.assertEqual(res["label2"],
                         "#1 2026-08-10 15:46 baseline file [baseline]")
        self.assertEqual(res["changes"], [
            "first on file", "2 changed, 1 added, 3 removed",
            "only settings that move by themselves"])


if __name__ == "__main__":
    unittest.main()
