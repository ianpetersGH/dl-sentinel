"""SEC-01: real prepare/apply routes and job storage, with fake codecs only."""

import json
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fixtures import WebTestCase, room
from helpers import FakePexipOps, TEST_API_TOKEN
from sentinel import codec_fixes, codec_settings
from sentinel.codec import CodecClient
from sentinel.jobs import JobManager
from test_agent_operations import (FeedbackCodec, ListenCodec, RebootCodec,
                                   codec_clock, no_open_sip_ports)
from test_codec_settings import CE_XML, ConfigCodec, no_settle

PASSWORD = 'synthetic-codec-secret-"\\-never-serialize'
USERNAME = "synthetic-codec-user-never-serialize"
KINDS = ("listenport", "http-feedback", "reboot", "config")


class CredentialCheckingCodec:
    """Require current configured credentials at every network boundary."""

    def __init__(self, test, delegate):
        self.test = test
        self.delegate = delegate
        self.calls = []

    def _check(self, device):
        self.test.assertEqual(device, self.test.service.config.devices[0])
        self.test.assertEqual(device.password, PASSWORD)
        self.test.assertEqual(device.username, USERNAME)
        self.calls.append(device.name)

    def get(self, device, path):
        self._check(device)
        return self.delegate.get(device, path)

    def fetch_status_xml(self, device):
        self._check(device)
        if hasattr(self.delegate, "fetch_status_xml"):
            return self.delegate.fetch_status_xml(device)
        return b"<Status/>", "https", 1

    def post_command(self, device, xml):
        self._check(device)
        return self.delegate.post_command(device, xml)

    parse_status = staticmethod(CodecClient.parse_status)
    _check_command_response = staticmethod(CodecClient._check_command_response)


class AgentSecretOutputTests(WebTestCase):
    logged_in = False

    def devices(self):
        return [room("Secret Room", username=USERNAME, password=PASSWORD)]

    def setUp(self):
        super().setUp()
        self.headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.backups = Path(temp.name)
        self.threads = []

        def thread_factory(**kwargs):
            thread = threading.Thread(**kwargs)
            self.threads.append(thread)
            return thread

        self.service.agent_jobs = JobManager(thread_factory=thread_factory)
        self.service.orchestrator.pexip = FakePexipOps()
        self.service.orchestrator.pexip.participants = []
        write_backup = codec_fixes.write_backup
        for target in ("sentinel.codec_fixes.write_backup",
                       "sentinel.codec_settings.write_backup"):
            self.enterContext(patch(target, side_effect=lambda plan, _directory: write_backup(
                plan, self.backups)))
        self.enterContext(codec_clock())
        self.enterContext(no_settle())
        self.enterContext(no_open_sip_ports())
        self.enterContext(patch.object(self.service.config, "in_school_hours",
                                       return_value=False))

    def assert_no_credentials(self, value):
        # Decode first so JSON quoting cannot hide a canary from the check.
        if isinstance(value, str):
            for secret in (PASSWORD, USERNAME):
                self.assertNotIn(secret, value)
        elif isinstance(value, dict):
            for key, child in value.items():
                self.assertNotIn(key, ("password", "username"))
                self.assert_no_credentials(child)
        elif isinstance(value, list):
            for child in value:
                self.assert_no_credentials(child)

    def codec_for(self, kind):
        delegates = {
            "listenport": lambda: ListenCodec(self.backups),
            "http-feedback": lambda: FeedbackCodec(self.backups),
            "reboot": lambda: RebootCodec(self.backups),
            "config": lambda: ConfigCodec({"Secret Room": CE_XML}, self.backups),
        }
        self.service.client = CredentialCheckingCodec(self, delegates[kind]())
        return self.service.client

    def job(self, kind, action, body, status="succeeded"):
        response = self.client.post(f"/api/agent/codec/{kind}/{action}",
                                    json=body, headers=self.headers)
        self.assertEqual(response.status_code, 202, response.get_json())
        self.assert_no_credentials(response.get_json())
        self.threads[-1].join(5)
        self.assertFalse(self.threads[-1].is_alive())
        url = "/api/agent/jobs/" + response.get_json()["id"]
        job = self.client.get(url, headers=self.headers).get_json()
        self.assertEqual(job["status"], status, job)
        self.assert_no_credentials(job)
        for suffix in ("", "?summary=1", "?summary=0"):
            listing = self.client.get("/api/agent/jobs" + suffix,
                                      headers=self.headers)
            self.assertEqual(listing.status_code, 200)
            self.assert_no_credentials(listing.get_json())
        self.assert_no_credentials(self.service.agent_jobs.list())
        for path in self.backups.glob("*.json"):
            self.assert_no_credentials(json.loads(path.read_text()))
        return job

    def prepare(self, kind):
        body = {"rooms": ["Secret Room"]}
        if kind == "config":
            body["settings"] = {"HttpFeedback TlsVerify": "Off"}
        return self.job(kind, "prepare", body)["result"]

    def apply(self, kind, plan, status="succeeded"):
        body = {"plan": plan}
        if kind == "listenport":
            body["verify_dial"] = False
        return self.job(kind, "apply", body, status)

    def test_all_prepare_apply_and_backup_surfaces_exclude_credentials(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                codec = self.codec_for(kind)
                plan = self.prepare(kind)
                self.assertEqual(len(plan["rows"]), 1)
                before = len(codec.calls)
                result = self.apply(kind, plan)["result"]
                self.assertGreater(len(codec.calls), before)
                self.assertTrue(codec.delegate.posts)
                self.assertTrue(Path(result["backup"]).is_file())
                self.assertEqual(json.loads(Path(result["backup"]).read_text()),
                                 plan)
                if kind == "config":
                    rollback = self.job(kind, "prepare", result["rollback"])["result"]
                    restored = self.apply(kind, rollback)["result"]
                    self.assertTrue(restored["ok"])
                    self.assertEqual(restored["results"][0]["settings"][0]["after"],
                                     "On")

    def test_changed_credentials_device_or_plan_are_refused_before_writing(self):
        original = self.service.config.devices[0]
        for kind in KINDS:
            for change in ("password", "username", "ip", "removed", "altered", "legacy"):
                with self.subTest(kind=kind, change=change):
                    self.service.config.devices = [original]
                    codec = self.codec_for(kind)
                    plan = self.prepare(kind)
                    if change in ("password", "username", "ip"):
                        self.service.config.devices = [replace(original, **{
                            change: "different-synthetic-value"})]
                    elif change == "removed":
                        self.service.config.devices = []
                    elif change == "altered":
                        plan["rows"][0]["device"]["ip"] = "192.0.2.99"
                    else:
                        # Old plans cannot be replayed or written to a new backup.
                        plan["rows"][0]["device"].pop("fingerprint")
                        plan["rows"][0]["device"]["password"] = PASSWORD
                        plan["rows"][0]["device"]["username"] = USERNAME
                    failed = self.apply(kind, plan, "failed")
                    self.assertEqual(failed["error"]["type"], "StalePlanError")
                    self.assertEqual(codec.delegate.posts, [])
                    self.assertEqual(list(self.backups.glob("*.json")), [])
        self.service.config.devices = [original]

    def test_a_plan_from_an_earlier_process_requires_prepare_again(self):
        self.codec_for("reboot")
        plan = self.prepare("reboot")
        with patch("sentinel.codec_fixes._DEVICE_PLAN_KEY", b"another-process-key"):
            failed = self.apply("reboot", plan, "failed")
        self.assertEqual(failed["error"]["type"], "StalePlanError")
        self.assertIn("prepare again", failed["error"]["message"])

    def test_direct_apply_without_a_live_resolver_is_refused(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                codec = self.codec_for(kind)
                plan = self.prepare(kind)
                module = codec_settings if kind == "config" else codec_fixes
                name = "codec_config" if kind == "config" else kind.replace("-", "_")
                apply = getattr(module, "apply_" + name)
                with self.assertRaisesRegex(codec_fixes.ApplyRefusedError,
                                            "live device_resolver"):
                    apply(plan, codec, backup_dir=self.backups)
                self.assertEqual(codec.delegate.posts, [])
                self.assertEqual(list(self.backups.glob("*.json")), [])
