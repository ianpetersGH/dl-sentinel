import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sentinel.codec_fixes import (REBOOT_COMMAND, ApplyRefusedError,
                                  StalePlanError, apply_http_feedback,
                                  apply_listenport, apply_reboot,
                                  prepare_http_feedback, prepare_listenport,
                                  prepare_reboot)
from sentinel.config import DeviceConfig
from sentinel.pexip_actions import (apply_participant_hangup,
                                    prepare_participant_hangup)

from helpers import FakePexipOps

# A made-up retired feedback server, as config.http_feedback names one (#473).
TMS_IP = "192.0.2.228"
RETIRED = {TMS_IP: "points at Cisco TMS, retired 2026-12-03"}


def codec_clock(sleep=lambda _s: None, monotonic=time.monotonic):
    """Stand in for codec_fixes' settle and reboot-poll waits."""
    return patch("sentinel.codec_fixes.time",
                 SimpleNamespace(sleep=sleep, monotonic=monotonic))


def no_open_sip_ports():
    return patch("sentinel.codec_fixes.sip_port_open", return_value=False)


class ListenCodec:
    def __init__(self, backup_dir):
        self.value = "On"
        self.backup_dir = backup_dir
        self.posts = []

    def get(self, device, path):
        return f"<SIP><ListenPort>{self.value}</ListenPort></SIP>".encode(), "https", 1

    def post_command(self, device, xml):
        self.assert_backup_exists = any(Path(self.backup_dir).glob("listenport_*.json"))
        self.posts.append(xml)
        self.value = "Off"
        return b"<Command><OK/></Command>"

    def _check_command_response(self, response, action):
        return None


LIVE_FEEDBACK = "https://monitor.example.org/feedback"


class FeedbackCodec:
    """One feedback slot that honours Deregister and Register commands."""

    def __init__(self, backup_dir, url=None):
        self.backup_dir = backup_dir
        self.url = url or f"https://{TMS_IP}/tms/public/feedback/code.aspx"
        self.status = "Failed"
        self.posts = []

    def get(self, device, path):
        if self.url is None:
            return b"<Status/>", "https", 1
        xml = (f'<Status><HttpFeedback item="1"><URL>{self.url}</URL>'
               f'<Status>{self.status}</Status><Expression>/Event</Expression>'
               f'</HttpFeedback></Status>')
        return xml.encode(), "https", 1

    def post_command(self, device, xml):
        self.backup_existed_at_write = any(
            Path(self.backup_dir).glob("http_feedback_*.json"))
        self.posts.append(xml)
        if "<Deregister" in xml:
            self.url = None
        if "<Register" in xml:
            self.url = re.search(r"<ServerUrl>(.*?)</ServerUrl>", xml).group(1)
            self.status = "Active"
        return b"<Command/>"


class RebootCodec:
    """A /Status-answering codec whose uptime resets after a Boot command,
    with a short unreachable window in between — the shape of a real
    reboot as apply_reboot's poll loop sees it."""

    def __init__(self, backup_dir, uptime=86400):
        self.backup_dir = backup_dir
        self.uptime = uptime
        self.in_call = False
        self.model = "Cisco Webex Codec Plus"
        self.version = "ce9.15.3.22"
        self.posts = []
        self.outage_reads = 0
        self.comes_back = True

    def fetch_status_xml(self, device):
        if self.outage_reads > 0:
            self.outage_reads -= 1
            if self.outage_reads == 0:
                self.uptime = 30
            raise OSError("connection refused")
        call = ("<Call item=\"1\"><RemoteNumber>60001@x</RemoteNumber>"
                "<Status>Connected</Status></Call>" if self.in_call else "")
        uptime = (f"<Uptime>{self.uptime}</Uptime>"
                  if self.uptime is not None else "")
        xml = (f"<Status><SystemUnit><ProductId>{self.model}</ProductId>"
               f"<Software><Version>{self.version}</Version></Software>"
               f"{uptime}</SystemUnit>{call}</Status>")
        return xml.encode(), "https", 1

    def post_command(self, device, xml):
        self.backup_existed_at_write = any(
            Path(self.backup_dir).glob("reboot_*.json"))
        self.posts.append(xml)
        if self.comes_back:
            self.outage_reads = 2
        else:
            self.outage_reads = 10 ** 9
        return b"<Command><BootResult status=\"OK\"/></Command>"


class SchoolHoursConfig:
    school_hours = "07:30-15:30"

    def in_school_hours(self):
        return True


class FleetCodec:
    """Several rooms behind one client, each with its own call state,
    uptime and ListenPort — what a multi-room job walks through."""

    def __init__(self):
        self.in_call = set()
        self.version = {}
        self.uptime = {}
        self.listen = {}
        self.outage_reads = {}
        self.posts = []

    def fetch_status_xml(self, device):
        name = device.name
        if self.outage_reads.get(name):
            self.outage_reads[name] -= 1
            if not self.outage_reads[name]:
                self.uptime[name] = 30
            raise OSError("connection refused")
        call = ("<Call item=\"1\"><RemoteNumber>60009@x</RemoteNumber>"
                "<Status>Connected</Status></Call>"
                if name in self.in_call else "")
        xml = (f"<Status><SystemUnit><ProductId>Cisco Webex Codec Plus"
               f"</ProductId><Software><Version>"
               f"{self.version.get(name, 'ce9.15.3.22')}</Version></Software>"
               f"<Uptime>{self.uptime.get(name, 86400)}</Uptime></SystemUnit>"
               f"{call}</Status>")
        return xml.encode(), "https", 1

    def get(self, device, path):
        value = self.listen.get(device.name, "On")
        return f"<SIP><ListenPort>{value}</ListenPort></SIP>".encode(), "https", 1

    def post_command(self, device, xml):
        self.posts.append((device.name, xml))
        if xml == REBOOT_COMMAND:
            self.outage_reads[device.name] = 1
        else:
            self.listen[device.name] = "Off"
        return b"<Command><OK/></Command>"

    def _check_command_response(self, response, action):
        return None

    def written(self):
        return [name for name, _xml in self.posts]


class FlippingSchoolHoursConfig(SchoolHoursConfig):
    def __init__(self):
        self.now_in_hours = False

    def in_school_hours(self):
        return self.now_in_hours


class FleetJobVersusBellTests(unittest.TestCase):
    """#395/#396: a fleet job gated every room once, up front, then spent
    minutes on the rooms one at a time. A bell in between dialled a later
    room into its class, and the job rebooted or probe-dialled it anyway.

    The job runs on its own thread, as JobManager runs it. It parks on an
    Event inside its work on RoomA while this thread plays the scheduler
    tick at the bell, then lets it carry on to RoomB."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backups = Path(self.temp.name)
        self.devices = [DeviceConfig(name=name, school="School", ip=ip,
                                     sip_uri=f"{alias}@example.org")
                        for name, ip, alias in (("RoomA", "10.0.0.1", "101"),
                                                ("RoomB", "10.0.0.2", "102"))]
        self.codec = FleetCodec()
        self.parked = threading.Event()
        self.bell = threading.Event()

    def resolve_device(self, name):
        return next((d for d in self.devices if d.name == name), None)

    def tearDown(self):
        self.bell.set()
        self.temp.cleanup()

    def park_once(self):
        # The first call parks the job until the bell has rung.
        if not self.parked.is_set():
            self.parked.set()
            self.assertTrue(self.bell.wait(5))

    def run_across_bell(self, job, at_bell):
        outcome = {}

        def worker():
            try:
                outcome["result"] = job()
            except Exception as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=worker, name="sentinel-agent-test")
        thread.start()
        self.assertTrue(self.parked.wait(5))
        at_bell()
        self.bell.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        return outcome

    def reboot_across_bell(self, at_bell, **kwargs):
        plan = prepare_reboot(self.codec, self.devices)

        def job():
            with codec_clock(sleep=lambda _s: self.park_once()):
                return apply_reboot(plan, self.codec, backup_dir=self.backups,
                                    device_resolver=self.resolve_device,
                                    **kwargs)
        return self.run_across_bell(job, at_bell)

    def test_reboot_does_not_boot_a_room_that_joined_a_class_mid_job(self):
        outcome = self.reboot_across_bell(
            lambda: self.codec.in_call.add("RoomB"),
            config=SchoolHoursConfig(), allow_school_hours=True)
        self.assertEqual(self.codec.written(), ["RoomA"])
        error = outcome.get("error")
        self.assertIsInstance(error, ApplyRefusedError)
        self.assertIn("RoomB: codec is in a call", str(error))
        self.assertIn("rooms already rebooted: RoomA", str(error))

    def test_reboot_stops_when_school_hours_begin_mid_job(self):
        config = FlippingSchoolHoursConfig()

        def first_bell():
            config.now_in_hours = True
            self.codec.in_call.add("RoomB")

        outcome = self.reboot_across_bell(first_bell, config=config)
        self.assertEqual(self.codec.written(), ["RoomA"])
        error = outcome.get("error")
        self.assertIsInstance(error, ApplyRefusedError)
        self.assertIn("school hours", str(error))
        self.assertIn("rooms already rebooted: RoomA", str(error))

    def test_reboot_stops_at_a_room_that_is_no_longer_the_planned_codec(self):
        outcome = self.reboot_across_bell(
            lambda: self.codec.version.__setitem__("RoomB", "ce11.0.0.1"))
        self.assertEqual(self.codec.written(), ["RoomA"])
        self.assertIsInstance(outcome.get("error"), StalePlanError)

    def test_reboot_of_rooms_that_stay_idle_boots_every_room(self):
        outcome = self.reboot_across_bell(lambda: None)
        self.assertEqual(self.codec.written(), ["RoomA", "RoomB"])
        self.assertEqual([row["uptime_after"]
                          for row in outcome["result"]["results"]], [30, 30])

    def listenport_across_bell(self, park_in, at_bell):
        pexip = FakePexipOps()
        plan = prepare_listenport(self.codec, pexip, self.devices)
        dials = []

        def idle_fn(device):
            busy = device.name in self.codec.in_call
            return not busy, "in a call" if busy else "idle"

        def verify_fn(device):
            dials.append(device.name)
            if park_in == "dial":
                self.park_once()
            return {"outcome": "connected"}

        def sleep_fn(_seconds):
            if park_in == "settle":
                self.park_once()

        def job():
            with codec_clock(sleep=sleep_fn), no_open_sip_ports():
                return apply_listenport(
                    plan, self.codec, pexip, backup_dir=self.backups,
                    device_resolver=self.resolve_device,
                    idle_fn=idle_fn, verify_fn=verify_fn)

        outcome = self.run_across_bell(job, at_bell)
        return outcome, dials

    def test_listenport_does_not_probe_dial_a_room_that_joined_a_class(self):
        # Both rooms already read Off, so nothing is written: the job only
        # probe-dials each room, which is the common case.
        self.codec.listen.update(RoomA="Off", RoomB="Off")
        outcome, dials = self.listenport_across_bell(
            "dial", lambda: self.codec.in_call.add("RoomB"))
        self.assertEqual(dials, ["RoomA"])
        error = outcome.get("error")
        self.assertIsInstance(error, ApplyRefusedError)
        self.assertIn("RoomB: room became busy", str(error))
        self.assertIn("not verified", str(error))
        self.assertIn("rooms already done: RoomA", str(error))

    def test_listenport_does_not_write_a_room_that_joined_a_class(self):
        outcome, dials = self.listenport_across_bell(
            "settle", lambda: self.codec.in_call.add("RoomB"))
        self.assertEqual(self.codec.written(), ["RoomA"])
        self.assertEqual(dials, ["RoomA"])
        error = outcome.get("error")
        self.assertIsInstance(error, ApplyRefusedError)
        self.assertIn("not written", str(error))

    def test_listenport_stops_before_the_dial_when_a_room_goes_busy(self):
        # RoomA's class starts during its own settle, after the write.
        outcome, dials = self.listenport_across_bell(
            "settle", lambda: self.codec.in_call.add("RoomA"))
        self.assertEqual(self.codec.written(), ["RoomA"])
        self.assertEqual(dials, [])
        error = outcome.get("error")
        self.assertIsInstance(error, ApplyRefusedError)
        self.assertIn("RoomA: room became busy", str(error))
        self.assertIn("rooms already done: none", str(error))


class AgentOperationTests(unittest.TestCase):
    def setUp(self):
        clock = codec_clock()
        clock.start()
        self.addCleanup(clock.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.backups = Path(self.temp.name)
        self.device = DeviceConfig(name="Room", school="School",
                                   ip="10.0.0.1",
                                   sip_uri="100@example.org")

    def resolve_device(self, name):
        return self.device if self.device.name == name else None

    def tearDown(self):
        self.temp.cleanup()

    def test_listenport_backup_write_verify_and_stale_refusal(self):
        pexip = FakePexipOps()
        codec = ListenCodec(self.backups)
        plan = prepare_listenport(codec, pexip, [self.device])
        with no_open_sip_ports():
            result = apply_listenport(
                plan, codec, pexip, backup_dir=self.backups,
                device_resolver=self.resolve_device,
                idle_fn=lambda _device: (True, "idle"))
        self.assertTrue(codec.assert_backup_exists)
        self.assertEqual(result["results"][0]["after"], "Off")
        self.assertTrue(Path(result["backup"]).exists())

        codec.value = "On"
        stale = prepare_listenport(codec, pexip, [self.device])
        codec.value = "Off"
        with self.assertRaises(StalePlanError):
            apply_listenport(stale, codec, pexip, backup_dir=self.backups,
                             device_resolver=self.resolve_device)

    def test_http_feedback_backup_apply_verify_and_stale_refusal(self):
        # A TMS slot: TMS is retired, so the plan removes it.
        codec = FeedbackCodec(self.backups)
        plan = prepare_http_feedback(codec, [self.device], retired=RETIRED)
        self.assertEqual(len(plan["rows"][0]["removals"]), 1)
        with patch("sentinel.codec_fixes.in_a_call", return_value=False):
            result = apply_http_feedback(plan, codec, backup_dir=self.backups,
                                         device_resolver=self.resolve_device,
                                         retired=RETIRED)
        self.assertTrue(codec.backup_existed_at_write)
        self.assertEqual(result["results"][0]["after"], [])

        # A stuck live route: re-registered against the same URL.
        codec = FeedbackCodec(self.backups, url=LIVE_FEEDBACK)
        plan = prepare_http_feedback(codec, [self.device], retired=RETIRED)
        with patch("sentinel.codec_fixes.in_a_call", return_value=False):
            result = apply_http_feedback(plan, codec, backup_dir=self.backups,
                                         device_resolver=self.resolve_device,
                                         retired=RETIRED)
        self.assertEqual(result["results"][0]["after"][0]["status"], "Active")
        self.assertEqual(result["results"][0]["after"][0]["url"], LIVE_FEEDBACK)

        codec = FeedbackCodec(self.backups, url=LIVE_FEEDBACK)
        plan = prepare_http_feedback(codec, [self.device], retired=RETIRED)
        codec.status = "Active"
        with patch("sentinel.codec_fixes.in_a_call", return_value=False):
            with self.assertRaises(StalePlanError):
                apply_http_feedback(plan, codec, backup_dir=self.backups,
                                    device_resolver=self.resolve_device,
                                         retired=RETIRED)

        codec = FeedbackCodec(self.backups)
        plan = prepare_http_feedback(codec, [self.device], retired=RETIRED)
        with patch("sentinel.codec_fixes.in_a_call", return_value=True):
            with self.assertRaises(ApplyRefusedError):
                apply_http_feedback(plan, codec, backup_dir=self.backups,
                                    device_resolver=self.resolve_device,
                                         retired=RETIRED)

        codec = FeedbackCodec(self.backups, url=LIVE_FEEDBACK)
        plan = prepare_http_feedback(codec, [self.device], retired=RETIRED)
        plan["rows"][0]["repairs"][0] = list(plan["rows"][0]["repairs"][0])
        plan["rows"][0]["repairs"][0][4] = "https://attacker.invalid/"
        with patch("sentinel.codec_fixes.in_a_call", return_value=False):
            with self.assertRaises(StalePlanError):
                apply_http_feedback(plan, codec, backup_dir=self.backups,
                                    device_resolver=self.resolve_device,
                                         retired=RETIRED)

    def test_reboot_backup_boot_command_and_uptime_verification(self):
        codec = RebootCodec(self.backups)
        plan = prepare_reboot(codec, [self.device])
        self.assertEqual(plan["rows"][0]["action"], "reboot")
        result = apply_reboot(plan, codec, backup_dir=self.backups,
                              device_resolver=self.resolve_device)
        self.assertEqual(codec.posts, [REBOOT_COMMAND])
        self.assertTrue(codec.backup_existed_at_write)
        self.assertTrue(Path(result["backup"]).exists())
        row = result["results"][0]
        self.assertEqual((row["rebooted"], row["uptime_before"],
                          row["uptime_after"]), (True, 86400, 30))

    def test_reboot_refuses_a_room_in_a_call_without_writing(self):
        codec = RebootCodec(self.backups)
        plan = prepare_reboot(codec, [self.device])
        codec.in_call = True
        with self.assertRaises(ApplyRefusedError):
            apply_reboot(plan, codec, backup_dir=self.backups,
                         device_resolver=self.resolve_device)
        self.assertEqual(codec.posts, [])

    def test_reboot_refuses_school_hours_unless_overridden(self):
        codec = RebootCodec(self.backups)
        plan = prepare_reboot(codec, [self.device])
        with self.assertRaises(ApplyRefusedError) as ctx:
            apply_reboot(plan, codec, config=SchoolHoursConfig(),
                         backup_dir=self.backups,
                         device_resolver=self.resolve_device)
        self.assertIn("school hours", str(ctx.exception))
        self.assertEqual(codec.posts, [])
        result = apply_reboot(plan, codec, config=SchoolHoursConfig(),
                              allow_school_hours=True,
                              backup_dir=self.backups,
                              device_resolver=self.resolve_device)
        self.assertTrue(result["results"][0]["rebooted"])

    def test_reboot_refuses_a_codec_whose_identity_changed(self):
        codec = RebootCodec(self.backups)
        plan = prepare_reboot(codec, [self.device])
        codec.version = "ce11.0.0.1"
        with self.assertRaises(StalePlanError):
            apply_reboot(plan, codec, backup_dir=self.backups,
                         device_resolver=self.resolve_device)
        self.assertEqual(codec.posts, [])

    def test_reboot_that_never_comes_back_is_a_failure_not_a_success(self):
        codec = RebootCodec(self.backups)
        codec.comes_back = False
        plan = prepare_reboot(codec, [self.device])
        clock = [0]

        def sleep(seconds):
            clock[0] += seconds

        with self.assertRaises(ApplyRefusedError) as ctx, \
                codec_clock(sleep=sleep, monotonic=lambda: clock[0]), \
                patch("sentinel.codec_fixes.REBOOT_WAIT_SEC", 30):
            apply_reboot(plan, codec, backup_dir=self.backups,
                         device_resolver=self.resolve_device)
        self.assertIn("did not verifiably come back", str(ctx.exception))

    def test_reboot_without_a_reported_uptime_verifies_via_the_outage(self):
        codec = RebootCodec(self.backups, uptime=None)
        plan = prepare_reboot(codec, [self.device])
        result = apply_reboot(plan, codec, backup_dir=self.backups,
                              device_resolver=self.resolve_device)
        self.assertTrue(result["results"][0]["rebooted"])

    def test_an_empty_reboot_plan_is_refused(self):
        codec = RebootCodec(self.backups)
        with self.assertRaises(ApplyRefusedError):
            apply_reboot({"kind": "reboot", "rows": []}, codec,
                         backup_dir=self.backups,
                         device_resolver=self.resolve_device)

    def test_an_unreachable_room_lands_in_prepare_errors_not_rows(self):
        codec = RebootCodec(self.backups)
        codec.outage_reads = 10 ** 9
        plan = prepare_reboot(codec, [self.device])
        self.assertEqual(plan["rows"], [])
        self.assertEqual(plan["errors"][0]["device_name"], "Room")

    def test_exact_participant_hangup_rechecks_identity_and_verifies(self):
        pexip = FakePexipOps()
        plan = prepare_participant_hangup(pexip, "p1")
        self.assertTrue(apply_participant_hangup(pexip, plan)["disconnected"])
        self.assertEqual(pexip.disconnected, ["p1"])

        pexip = FakePexipOps()
        plan = prepare_participant_hangup(pexip, "p1")
        pexip.participants[0]["call_uuid"] = "replacement"
        with self.assertRaises(StalePlanError):
            apply_participant_hangup(pexip, plan)
