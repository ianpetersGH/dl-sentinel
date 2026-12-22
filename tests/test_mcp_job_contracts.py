"""Real MCP dispatch, HTTP serialization, Flask auth and completed fake-codec jobs."""

import threading
from io import BytesIO
from pathlib import Path
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from unittest.mock import patch

from fixtures import WebTestCase, room
from helpers import TEST_API_TOKEN
from sentinel import codec_settings
from sentinel.codec_fixes import write_backup
from sentinel.jobs import JobManager
from sentinel.mcp_adapter import APIError, MCPServer, SentinelAPI
from test_codec_settings import CE_XML, ConfigCodec, no_settle


class MCPJobContractTests(WebTestCase):
    logged_in = False

    def devices(self):
        return [room("Room A"), room("Room B", "10.0.0.2")]

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backup_dir = Path(self.temp.name)
        self.codec = ConfigCodec({"Room A": CE_XML, "Room B": CE_XML})
        self.service.client = self.codec
        self.threads = []

        def thread_factory(**kwargs):
            worker = threading.Thread(**kwargs)
            self.threads.append(worker)
            return worker

        self.service.agent_jobs = JobManager(thread_factory=thread_factory)
        self.server = MCPServer(SentinelAPI("http://synthetic.invalid", TEST_API_TOKEN,
                                             transport=self.transport))
        self.addCleanup(self.join_workers)
        for guard in (no_settle(), patch.object(
                codec_settings, "write_backup",
                side_effect=lambda plan, _dir: write_backup(plan, self.backup_dir))):
            guard.start()
            self.addCleanup(guard.stop)

    def transport(self, method, url, *, headers=None, data=None, **_kwargs):
        parts = urlsplit(url)
        path = parts.path + ("?" + parts.query if parts.query else "")
        response = self.client.open(path, method=method, headers=headers, data=data)
        payload = response.get_data()
        if response.status_code >= 400:
            raise HTTPError(url, response.status_code, "", response.headers, BytesIO(payload))
        return response.status_code, dict(response.headers), payload

    def join_workers(self):
        for worker in self.threads:
            worker.join(5)
            self.assertFalse(worker.is_alive(), "fake-codec job did not finish")

    def completed(self, tool, args):
        accepted = self.server.call_tool(tool, args)
        self.join_workers()
        return self.server.call_tool("get_job", {"job_id": accepted["id"]})

    def prepare(self):
        job = self.completed("prepare_codec_config", {
            "rooms": ["Room A", "Room B"],
            "settings": {"HttpFeedback TlsVerify": "Off"}})
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(self.codec.posts, [])
        return job["result"]

    def test_completed_prepare_stale_apply_and_partial_failure_remain_distinct(self):
        plan = self.prepare()
        self.codec.trees["Room A"].find("HttpFeedback/TlsVerify").text = "Off"
        stale = self.completed("apply_codec_config", {"plan": plan})
        self.assertEqual(stale["status"], "failed")
        self.assertEqual(stale["error"]["type"], "StalePlanError")
        self.assertEqual(self.codec.posts, [])
        self.assertEqual(list(self.backup_dir.iterdir()), [])

        self.codec.trees["Room A"].find("HttpFeedback/TlsVerify").text = "On"
        reviewed = self.prepare()
        self.codec.reject.add("Room B")
        applied = self.completed("apply_codec_config", {"plan": reviewed})
        self.assertEqual(applied["status"], "succeeded")
        result = applied["result"]
        self.assertFalse(result["ok"])
        rows = {row["device_name"]: row for row in result["results"]}
        self.assertEqual(rows["Room B"]["status"], "failed")
        self.assertEqual(self.codec.value("Room A", "HttpFeedback", "TlsVerify"), "Off")
        self.assertTrue(Path(result["backup"]).is_file())
        summary = self.server.call_tool("get_job", {"job_id": applied["id"], "summary": True})
        self.assertNotIn("result", summary)
        self.assertFalse(summary["result_ok"])
        with self.assertRaises(APIError):
            self.server.call_tool("apply_codec_config", {"plan": summary})

    def test_mcp_bearer_cannot_invoke_session_only_end_or_signed_deploy(self):
        for path in ("/api/board/occurrences/1/end", "/api/admin/upgrade/apply"):
            with self.subTest(path=path), patch.object(self.service.agent_jobs, "start") as job:
                with self.assertRaises(APIError):
                    self.server.api.request("POST", path, body={})
                job.assert_not_called()
