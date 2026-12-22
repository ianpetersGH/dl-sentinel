"""A persisted school day through real scheduling/call ownership, fake I/O only.

This composes materialization, the bell, actual worker threads, Zoom evidence,
pause/restart, drops, and a concurrent operator End. No service thread starts.
"""

import io
import json
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from fixtures import make_config, make_service
from helpers import FakePexip, FakePexipConfig, SignallingLock
from sentinel.config import DeviceConfig, FarEndConfig, PexipConfig, ZoomConfig
from sentinel.db import DB
from sentinel.farend import ABSENT, IN_CLASS, UNKNOWN, WAITING_ROOM, FarEndMonitor, FarEndZoomClient
from sentinel.scheduler import SchedulerThread
from sentinel.teardown import end_occurrence
from sentinel.zoom import API_BASE, TOKEN_URL, ZoomClient
from sentinel.zoom_meetings import ZoomMeetings
from test_teardown_recovery import ControlledCodec


class SchoolClock:
    def __init__(self):
        self.wall = datetime(2026, 12, 7, 8, tzinfo=ZoneInfo("America/New_York"))
        self.elapsed = 1000.0

    def at(self, hour, minute=0):
        value = self.wall.replace(hour=hour, minute=minute)
        self.elapsed += (value - self.wall).total_seconds()
        self.wall = value

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


class SchoolCodec(ControlledCodec):
    def __init__(self):
        super().__init__()
        self.operations = []
        self.devices, self.directions = [], {}
        self.dial_credentials = []
        self.status_credentials, self.quality_credentials, self.disconnect_credentials = [], [], []

    def calls_for(self, room):
        device = next(device for device in self.devices if device.name == room)
        return self.calls.setdefault(device.ip, [])

    def dial(self, device, number, protocol="Sip"):
        self.operations.append(("dial", device.name, number))
        self.dial_credentials.append((device.name, device.password))
        self.dialed.append((device.name, number))
        peer = next((dev for dev in self.devices if number in (dev.sip_uri, dev.ip)), None)
        if peer:
            self.calls[device.ip] = [("11", number, "Connected")]
            identity = device.ip if number == peer.ip else device.sip_uri
            self.calls[peer.ip] = [("22", identity, "Connected")]
            self.directions[(device.ip, "11")] = "Outgoing"
            self.directions[(peer.ip, "22")] = "Incoming"
            return {"call_id": "11"}
        self.calls[device.ip] = [("1", number, "Connected")]
        return {"call_id": "1", "conference_id": "7"}

    def fetch_status_xml(self, device):
        self.status_credentials.append((device.name, device.password))
        xml, protocol, latency = super().fetch_status_xml(replace(device, name=device.ip))
        root = ET.fromstring(xml)
        for call in root.findall(".//Call[@item]"):
            direction = self.directions.get((device.ip, call.get("item")))
            if direction:
                node = call.find("Direction")
                if node is None:
                    node = ET.SubElement(call, "Direction")
                node.text = direction
        return ET.tostring(root), protocol, latency

    def disconnect_call(self, device, call_id=None):
        self.operations.append(("hangup", device.name, call_id))
        self.disconnect_credentials.append((device.name, device.password))
        self.disconnected.append((device.name, call_id))
        if device.name in self.refusing:
            raise OSError("hangup timed out")
        self.calls[device.ip] = [call for call in self.calls.get(device.ip, [])
                               if call_id is not None and str(call[0]) != str(call_id)]
        return True

    def media_loss_pct(self, device):
        self.quality_credentials.append((device.name, device.password))
        return None


class SchoolPexip(FakePexip, FakePexipConfig):
    def __init__(self):
        FakePexip.__init__(self)
        FakePexipConfig.__init__(self, retain_created=True, sip_domain="rooms.invalid")


class SchoolZoom:
    """Actual Zoom client protocol with mutable, paginated synthetic rosters."""
    def __init__(self):
        self.rosters = {}
        self.unavailable = set()
        self.requests = []

    def __call__(self, method, url, *, headers=None, **kwargs):
        self.requests.append((method, url))
        if url.startswith(TOKEN_URL + "?"):
            body = {"access_token": "synthetic-school-token", "expires_in": 3600}
        else:
            if method != "GET" or not url.startswith(API_BASE + "/"):
                raise AssertionError("Unexpected fake request; there is no network fallback")
            parsed = urlsplit(url)
            parts = parsed.path.split("/")
            meeting = parts[parts.index("meetings") + 1]
            if meeting in self.unavailable:
                raise HTTPError(url, 500, "synthetic unavailable", {}, io.BytesIO(b"{}"))
            if parsed.path.endswith("/participants"):
                start = int(parse_qs(parsed.query).get("next_page_token", ["0"])[0])
                records = self.rosters[meeting]
                body = {"participants": records[start:start + 2],
                        "next_page_token": str(start + 2) if start + 2 < len(records) else ""}
            else:
                body = {"id": meeting, "start_time": "2026-12-07T14:00:00Z"}
        return 200, {}, json.dumps(body).encode()


class SimulatedSchoolDayTests(unittest.TestCase):
    DAY = "2026-12-07"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "school.db"
        self.clock, self.codec, self.zoom = SchoolClock(), SchoolCodec(), SchoolZoom()
        self.zoom_clock = self.clock.monotonic
        network = patch("socket.create_connection", side_effect=AssertionError("Network is forbidden"))
        self.network_guard = network.start()
        self.addCleanup(network.stop)
        self.addCleanup(self.network_guard.assert_not_called)
        self.config = make_config(devices=[
            DeviceConfig(name="Room " + name, school="North" if name == "A" else "South",
                         ip=f"192.0.2.{index}", sip_uri=f"room-{name.lower()}@rooms.invalid", auto_answer=True)
            for index, name in enumerate("ABCD", 1)], dial_direction="codec",
            zoom=ZoomConfig("synthetic-school", "synthetic-id", "synthetic-secret"),
            far_end=FarEndConfig(first_check_sec=0, poll_interval_sec=30))
        self.codec.devices = self.config.devices
        self.db = DB(self.path)
        self.addCleanup(lambda: self.db.close())
        self.targets = {}
        self._bind()
        clock = self.clock

        class WallTime(datetime):
            @classmethod
            def now(cls, tz=None):
                value = clock.wall.astimezone(tz) if tz else clock.wall.astimezone().replace(tzinfo=None)
                return value

        for target, value in (("sentinel.orchestrator.datetime", WallTime),
                              ("sentinel.teardown.datetime", WallTime),
                              ("sentinel.orchestrator.now_utc", lambda: clock.wall.astimezone(timezone.utc)),
                              ("sentinel.fallback.now_utc", lambda: clock.wall.astimezone(timezone.utc)),
                              ("sentinel.board.now_utc", lambda: clock.wall.astimezone(timezone.utc)),
                              ("sentinel.materialize.local_today_in", lambda zone: self.DAY)):
            guard = patch(target, value)
            guard.start()
            self.addCleanup(guard.stop)
        self.addCleanup(lambda: self.assertTrue(self.orch.join_workers(5)))

    def _bind(self, pexip=None):
        self.service = make_service(self.config, self.db)
        self.orch = self.service.orchestrator
        self.orch.codec, self.orch.pexip = self.codec, pexip
        self.orch.sleep, self.orch.monotonic = self.clock.sleep, self.clock.monotonic
        self.scheduler = SchedulerThread(self.db, self.orch, self.service.log,
            alerter=self.service.alerter, config=self.config, now_fn=lambda: self.clock.wall,
            monotonic_fn=self.clock.monotonic, timezone_name=self.config.timezone)
        self.monitor = FarEndMonitor(self.orch, self.config, self.service.alerter, self.service.log,
            client_factory=lambda credentials: FarEndZoomClient(
                credentials.account_id, credentials.client_id, credentials.client_secret,
                transport=self.zoom, clock=self.zoom_clock), now_fn=lambda: self.clock.wall,
            monotonic_fn=self.clock.monotonic)

    def series(self, name, start, end, rooms="AB", *, outside=False, paused=False, vmr=None, bridged=False):
        participants = ["Room " + room for room in rooms]
        fields = {"outside_participant_expected": outside, "paused": paused}
        if vmr is None or bridged:
            mid = str(81234567000 + len(self.targets))
            destination = mid + ".1234@zoomcrc.com"
            did = self.db.schedule.create_external_destination(name, destination)
            fields.update(destination_kind="external", external_destination_id=did,
                          external_mode="bridged" if bridged else "direct")
            self.zoom.rosters[mid] = [self.sip(room) for room in participants]
        else:
            destination, mid = vmr, None
        sid = self.db.schedule.insert_series(name, vmr or "", start, end, "0,1", self.DAY,
            "2026-12-08", json.dumps(participants), **fields)
        self.targets[sid] = (destination, mid)
        return sid

    def sip(self, room, status="in_meeting"):
        device = next(d for d in self.config.devices if d.name == room)
        return {"device": "H.323/SIP", "sip_uri": device.sip_uri, "status": status}

    def occurrence(self, sid):
        return next(row for row in self.db.schedule.get_occurrences(self.DAY, self.DAY)
                    if row["series_id"] == sid)

    def tick(self, hour, minute=0):
        self.clock.at(hour, minute)
        self.scheduler.tick()
        self.assertTrue(self.orch.join_workers(5), "scheduler workers did not drain")

    def state(self, sid, room):
        return self.monitor.findings(self.occurrence(sid)["session_id"], "Room " + room)[0]["state"]

    def restart(self):
        self.assertTrue(self.orch.join_workers(5))
        self.db.close()
        self.db = DB(self.path)
        self._bind()
        return self.orch.restore_sessions()

    def test_no_pexip_school_day_survives_evidence_changes_restart_and_bell_race(self):
        closed = self.series("Closed room pair", "08:15", "08:30")
        outside = self.series("Real outside teacher", "08:30", "08:45", outside=True)
        inbound = self.series("Paused outside schedule", "08:30", "08:45", "CD", outside=True, paused=True)
        morning = self.series("Morning rooms", "09:00", "09:45", "ABC")
        following = self.series("Following rooms", "09:45", "10:15")
        cancelled = self.series("Cancelled class", "10:30", "11:00")
        afternoon = self.series("Afternoon rooms", "13:00", "13:45")
        late = self.series("Last class", "15:00", "15:30", "CD")
        self.db.schedule.add_district_closure(self.DAY, "North", "Delay", until="09:00")
        self.db.schedule.add_cancellation(cancelled, self.DAY, "Synthetic cancellation")
        self.db.schedule.add_exception_day("2026-12-08", "Synthetic global closure")
        self.tick(8)
        self.assertEqual(self.occurrence(closed)["status"], "cancelled")
        self.assertEqual(self.occurrence(cancelled)["status"], "cancelled")
        self.assertEqual(self.db.schedule.get_occurrences("2026-12-08", "2026-12-08"), [])
        self.tick(8, 30)
        self.assertEqual(self.codec.dialed, [("Room B", self.targets[outside][0])])
        self.assertEqual(self.occurrence(inbound)["status"], "paused")
        self.tick(8, 45)
        self.tick(9)
        mid = self.targets[morning][1]
        self.zoom.rosters[mid] = [self.sip("Room A"), self.sip("Room B", "in_waiting_room")]
        self.tick(9, 2)
        self.monitor.tick()
        self.assertEqual([self.state(morning, room) for room in "ABC"], [IN_CLASS, WAITING_ROOM, ABSENT])
        self.zoom.unavailable.add(mid)
        self.tick(9, 3)
        self.monitor.tick()
        self.assertEqual([self.state(morning, room) for room in "ABC"], [UNKNOWN] * 3)
        self.zoom.unavailable.clear()
        self.zoom.rosters[mid] = [self.sip("Room " + room) for room in "ABC"]
        self.tick(9, 5)
        self.monitor.tick()
        self.assertEqual([self.state(morning, room) for room in "ABC"], [IN_CLASS] * 3)
        self.codec.calls_for("Room B").clear()
        self.tick(9, 10)
        session = self.occurrence(morning)["session_id"]
        leg = next(row for row in self.db.calls.session_legs(session) if row["device_name"] == "Room B")
        self.assertEqual((leg["drop_count"], leg["redials"]), (1, 1))
        self.assertIsNone(leg["max_packet_loss_pct"])
        self.db.schedule.set_series_paused(morning, True, self.DAY)
        self.tick(9, 15)
        self._assert_paused_live_board(morning, session)
        self.clock.at(9, 20)
        calls_before = list(self.codec.dialed)
        self.assertEqual(self.restart(), [session])
        self.tick(9, 30)
        self.assertEqual(self.codec.dialed, calls_before)
        self._assert_paused_live_board(morning, session)
        saved = self.db.calls.session_legs(session)
        self.assertEqual(next(row["drop_count"] for row in saved if row["device_name"] == "Room B"), 1)
        self._concurrent_bell_and_end(morning, following)
        self.tick(10, 15)
        self.tick(11)
        self._reload_credentials()
        self._start_across_reload(afternoon)
        self._exercise_room_pair(afternoon)
        self.tick(13, 45)
        self.tick(15)
        self.assertEqual(self.occurrence(late)["status"], "active")
        late_session = self.occurrence(late)["session_id"]
        self.codec.refusing.add("Room C")
        self.tick(15, 30)
        ended = self.db.calls.occurrence_detail(self.occurrence(late)["occurrence_id"])
        self.assertEqual(datetime.fromisoformat(ended["ended_at"]), self.clock.wall)
        self.assertEqual(ended["session"]["state"], "disconnect_failed")
        self.assertIsNone(ended["session"]["ended_at"])
        self.assertEqual(self.restart(), [late_session])
        self.assertEqual(self.orch.live_class_states(), [])
        self.assertTrue(self.orch.session(late_session).closing)
        before = list(self.codec.dialed)
        self.tick(15, 35)
        self.assertEqual(self.codec.dialed, before)
        self.codec.refusing.clear()
        self.codec.disconnected.clear()
        self.assertEqual(self.orch.teardown(late_session), [])
        self.assertEqual(self.codec.disconnected, [("Room C", "1")])
        self.assertEqual(self.restart(), [])
        self.assertEqual(self.db.calls.load_open_sessions(), [])
        self.assertTrue(all(not calls for calls in self.codec.calls.values()))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM call_sessions WHERE ended_at IS NULL").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT SUM(drop_count) FROM call_legs").fetchone()[0], 2)
        self.assertEqual(self.occurrence(morning)["destination_snapshot_source"], "materialized")
        self.assertEqual(self.occurrence(morning)["outside_participant_expected"], 0)
        self.assertIsNone(self.orch.pexip)

    def _assert_paused_live_board(self, sid, session):
        self.assertTrue(self.db.schedule.get_series(sid)["paused"])
        rows = [row for row in self.service.class_board()["classes"]
                if row["occurrence_id"] == self.occurrence(sid)["occurrence_id"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], session)
        self.assertTrue(rows[0]["running"])

    def _reload_credentials(self, password="synthetic-reloaded"):
        before = self.service.runtime_snapshot()
        previous_password = before.config.devices[1].password
        schedule = self.db.schedule.list_series()
        raw = {"web": asdict(self.config.web), "devices": [asdict(dev) for dev in self.config.devices],
               "zoom": asdict(self.config.zoom), "far_end": asdict(self.config.far_end),
               "timezone": self.config.timezone, "dial_direction": "codec", "poll_interval_sec": 90}
        raw["devices"][1]["password"] = password
        raw["zoom"]["client_secret"] = "synthetic-rotated-secret"
        path = self.path.with_name("synthetic_config.json")
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.config.raw_path = path
        self.service.reload_config()
        after = self.service.runtime_snapshot()
        self.assertGreater(after.generation, before.generation)
        self.assertEqual(after.config.poll_interval_sec, 90)
        self.assertEqual(before.config.devices[1].password, previous_password)
        self.assertEqual(after.config.devices[1].password, password)
        self.codec.devices = self.config.devices
        self.assertEqual(self.db.schedule.list_series(), schedule)
        self.assertIs(self.service.config, self.config)
        self.assertIsNone(after.pexip)

    def _start_across_reload(self, sid):
        entered, release = threading.Event(), threading.Event()
        original = self.codec.dial
        credentials_before = len(self.codec.dial_credentials)

        def held(device, *args, **kwargs):
            result = original(device, *args, **kwargs)
            if device.name == "Room A":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("admitted dial was not released")
            return result

        with patch.object(self.codec, "dial", side_effect=held):
            self.clock.at(13)
            self.scheduler.tick()
            try:
                self.assertTrue(entered.wait(5))
                self._reload_credentials("synthetic-after-admission")
            finally:
                release.set()
                self.assertTrue(self.orch.join_workers(5))
        self.assertEqual(self.occurrence(sid)["status"], "active")
        self.assertCountEqual(self.codec.dial_credentials[credentials_before:],
                              [("Room A", ""), ("Room B", "synthetic-reloaded")])
        session_id = self.occurrence(sid)["session_id"]
        statuses_before, quality_before = len(self.codec.status_credentials), len(self.codec.quality_credentials)
        self.orch.monitor_session(session_id, background=False)
        self.orch.sample_quality(session_id)
        self.assertIn(("Room B", "synthetic-reloaded"), self.codec.status_credentials[statuses_before:])
        self.assertNotIn(("Room B", "synthetic-after-admission"), self.codec.status_credentials[statuses_before:])
        self.assertCountEqual(self.codec.quality_credentials[quality_before:],
                              [("Room A", ""), ("Room B", "synthetic-reloaded")])

    def test_bound_migration_clients_share_live_monitor_authentication(self):
        """Combines migration snapshots with the account coordinator dependency."""
        sid = self.series("Shared Zoom context", "09:00", "09:45")
        self.tick(9)
        self.tick(9, 2)
        self.monitor.tick()
        token_count = sum(url.startswith(TOKEN_URL) for _, url in self.zoom.requests)
        self.assertEqual(token_count, 1)
        live = ZoomMeetings(self.config, client_factory=lambda credentials: ZoomClient(
            credentials.account_id, credentials.client_id, credentials.client_secret,
            transport=self.zoom, clock=self.zoom_clock))
        for _ in range(2):
            bound = live.snapshot()
            bound.client().request("GET", "/meetings/" + self.targets[sid][1])
        self.assertEqual(sum(url.startswith(TOKEN_URL) for _, url in self.zoom.requests), token_count)

    def _concurrent_bell_and_end(self, previous, following):
        stale = self.db.calls.occurrence_detail(self.occurrence(previous)["occurrence_id"])
        waiting, entered, release = threading.Event(), threading.Event(), threading.Event()
        guard = self.orch._occurrence_commands.setdefault(stale["occurrence_id"], threading.RLock())
        self.orch._occurrence_commands[stale["occurrence_id"]] = SignallingLock(guard, waiting)
        original, errors = self.codec.disconnect_call, []

        def held(device, call_id=None):
            if device.name == "Room A":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("bell hangup not released")
            return original(device, call_id)

        def run(action):
            try:
                action()
            except BaseException as error:
                errors.append(error)

        self.clock.at(9, 45)
        bell = threading.Thread(target=run, args=(self.scheduler.tick,))
        operator = threading.Thread(target=run, args=(lambda: end_occurrence(self.db, self.orch, stale),))
        with patch.object(self.codec, "disconnect_call", side_effect=held):
            bell.start()
            try:
                self.assertTrue(entered.wait(5))
                operator.start()
                self.assertTrue(waiting.wait(5))
            finally:
                release.set()
                bell.join(5)
                if operator.ident is not None:
                    operator.join(5)
            self.assertFalse(bell.is_alive())
            self.assertFalse(operator.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(self.orch.join_workers(5))
        before = list(self.codec.disconnected)
        self.assertEqual(end_occurrence(self.db, self.orch, stale), [])
        self.assertEqual(self.codec.disconnected, before)
        for room in ("Room A", "Room B"):
            self.assertEqual(self.codec.calls_for(room), [("1", self.targets[following][0], "Connected")])
        self.assertIsNotNone(self.occurrence(previous)["ended_at"])
        self.assertEqual(self.occurrence(following)["status"], "active")

    def _exercise_room_pair(self, sid):
        from sentinel.config import FallbackConfig, FallbackRoute
        from sentinel.fallback import RoomPairFallback

        self.config.fallback = FallbackConfig(True, [FallbackRoute(
            "Room A", "Room B", "registrar", True, False,
            "2026-12-06", "Synthetic school-day route verification")])
        self.service.fallback = RoomPairFallback(self.service, now_fn=lambda: self.clock.wall)
        original = self.db.schedule.get_series(sid)
        occurrence_id = self.occurrence(sid)["occurrence_id"]
        normal_session = self.occurrence(sid)["session_id"]
        before = len(self.codec.dialed)
        cleanup_before = len(self.codec.disconnect_credentials)
        pair = self.service.fallback.apply(self.service.fallback.prepare(occurrence_id))
        self.assertTrue(pair["ok"])
        self.assertEqual(pair["transport"], "room_pair")
        self.assertEqual(self.codec.dialed[before:], [("Room A", "room-b@rooms.invalid")])
        self.assertCountEqual(self.codec.disconnect_credentials[cleanup_before:],
                              [("Room A", ""), ("Room B", "synthetic-reloaded")])
        owners = self.db.calls.session_legs(pair["session_id"])
        self.assertEqual([(leg["peer_role"], leg["codec_call_id"]) for leg in owners],
                         [("caller", "11"), ("callee", "22")])
        self.assertIsNotNone(self.db.calls.session_detail(normal_session)["ended_at"])
        zoom_reads = len(self.zoom.requests)
        self.tick(13, 5)
        self.monitor.tick()
        self.assertEqual(len(self.zoom.requests), zoom_reads)
        self.codec.calls_for("Room B").clear()
        before = list(self.codec.dialed)
        self.tick(13, 10)
        self.tick(13, 11)
        self.assertEqual(self.codec.dialed, before, "a pair drop must not auto-redial")
        lost = next(leg for leg in self.db.calls.session_legs(pair["session_id"])
                    if leg["device_name"] == "Room B")
        self.assertEqual((lost["drop_count"], lost["redials"]), (1, 0))
        self.clock.at(13, 15)
        self.assertEqual(self.restart(), [pair["session_id"]])
        restored = self.orch.session(pair["session_id"])
        self.assertEqual(restored.transport, "room_pair")
        self.assertEqual(restored.legs[1].peer_destination, "room-a@rooms.invalid")
        self.tick(13, 16)
        self.monitor.tick()
        self.assertEqual(self.codec.dialed, before)
        self.assertEqual(len(self.zoom.requests), zoom_reads)
        self.service.fallback = RoomPairFallback(self.service, now_fn=lambda: self.clock.wall)
        self.codec.disconnected.clear()
        self.clock.at(13, 20)
        credentials_before = len(self.codec.dial_credentials)
        returned = self.service.fallback.apply(self.service.fallback.prepare(occurrence_id, "normal"))
        self.assertTrue(returned["ok"])
        self.assertEqual(returned["transport"], "normal")
        self.assertEqual(self.codec.disconnected, [("Room A", "11")])
        self.assertCountEqual(self.codec.dialed[-2:], [("Room A", self.targets[sid][0]),
                                                     ("Room B", self.targets[sid][0])])
        self.assertCountEqual(self.codec.dial_credentials[credentials_before:],
                              [("Room A", ""), ("Room B", "synthetic-after-admission")])
        self.assertEqual(self.db.schedule.get_series(sid), original)
        historical = self.db.calls.session_detail(pair["session_id"])
        self.assertEqual((historical["destination"], historical["destination_kind"]),
                         (self.targets[sid][0], "external"))
        self.assertEqual(historical["legs"][1]["drop_count"], 1)
        self.assertIsNotNone(historical["ended_at"])
        self.assertIsNone(self.orch.pexip)

    def test_dual_run_preserves_vmr_bridging_and_direct_handoff(self):
        pexip = SchoolPexip()
        self.orch.pexip = pexip
        self.config.pexip = PexipConfig("https://pexip.invalid", sip_domain="rooms.invalid")
        vmr = self.series("Existing VMR", "09:00", "09:45", vmr="60001")
        bridged = self.series("Existing bridged Zoom", "09:00", "09:45", "CD", vmr="60002", bridged=True, outside=True)
        direct = self.series("Direct after VMR", "09:45", "10:15")
        self.tick(8)
        self.assertEqual(len(pexip.created), 2)
        self.tick(9)
        self.assertEqual(len(pexip.dialouts), 1)
        for sid in (vmr, bridged):
            self.assertEqual(self.orch.session(self.occurrence(sid)["session_id"]).destination_kind, "vmr")
        with patch.object(pexip, "find_participant", side_effect=AssertionError("direct class queried Pexip")) as find, \
                patch.object(pexip, "disconnect_conference", wraps=pexip.disconnect_conference) as disconnect:
            self.tick(9, 45)
            session = self.orch.session(self.occurrence(direct)["session_id"])
            self.assertEqual(session.destination_kind, "external")
            self.tick(10)
            self.tick(10, 15)
        find.assert_not_called()
        self.assertCountEqual([call.args for call in disconnect.call_args_list], [("60001",), ("60002",)])
        self.assertCountEqual(pexip.conference_disconnects, ["60001", "60002"])
        self.assertEqual(self.db.calls.load_open_sessions(), [])
        self.assertEqual(self.occurrence(vmr)["vmr_alias"], "60001")
