"""Quality thresholds, restart verification, and clock sanity.

Three things the scheduler and orchestrator now do that nothing else watches:
notice a class that is connected but unusable, check restored legs against
the codecs rather than the database's memory of them, and notice a host whose
clock has moved.
"""

import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sentinel.codec import CodecClient
from sentinel.config import DeviceConfig
from sentinel.constants import SERVICE_EVENT_DEVICE
from sentinel.orchestrator import (
    END_OF_CLASS_NO_REDIAL_SEC,
    QUALITY_DEGRADED,
    QUALITY_OK,
)
from sentinel.scheduler import QUALITY_POLL_SEC
from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL, MODE_DIRECT
from sentinel.orchestrator import (
    LEG_DISCONNECTED,
    Orchestrator,
    SESSION_ACTIVE,
)
from sentinel.pexip import PexipClient
from sentinel.materialize import Materializer
from sentinel.scheduler import SchedulerThread
from sentinel.timeutil import (get_zone, occurrence_window, parse_stored_utc,
                               store_utc)

from fixtures import add_occurrence, local_clock, make_config
from test_orchestrator import FakeCodec, fast_clock
from test_scheduler import FakeAlerter, FakeOrchestrator

NY = get_zone("America/New_York")


class PacketLossExtractionTests(unittest.TestCase):
    """Receive loss comes from the participant's media streams; a missing
    or junk reading is unknown, never a healthy zero."""

    def test_the_worst_stream_wins(self):
        streams = [{"rx_packet_loss": 0.5}, {"rx_packet_loss": 9.25},
                   {"rx_packet_loss": 1.0}]
        self.assertEqual(PexipClient.packet_loss_pct(streams), 9.25)

    def test_a_string_reading_is_read(self):
        self.assertEqual(PexipClient.packet_loss_pct([{"rx_packet_loss": "3"}]),
                         3.0)

    def test_missing_stats_read_as_unknown_not_zero(self):
        # A zero would look like a perfectly healthy class.
        self.assertIsNone(PexipClient.packet_loss_pct([{"stream_type": "audio"}]))
        self.assertIsNone(PexipClient.packet_loss_pct([]))
        self.assertIsNone(PexipClient.packet_loss_pct(None))

    def test_junk_values_are_ignored(self):
        for junk in ("n/a", None, -1, 900):
            with self.subTest(junk=junk):
                self.assertIsNone(PexipClient.packet_loss_pct(
                    [{"rx_packet_loss": junk}]))


class LossyCodec(FakeCodec):
    """FakeCodec whose own counters report a scripted loss sequence."""

    def __init__(self, readings):
        super().__init__()
        self.readings = list(readings)
        self.reads = []

    def media_loss_pct(self, device):
        idx = min(len(self.reads), len(self.readings) - 1)
        self.reads.append(device.name)
        return self.readings[idx]


CE_MEDIA = b"""<?xml version="1.0"?>
<Status product="Cisco Codec" version="ce9.15.3.22">
  <MediaChannels>
    <Call item="2">
      <Channel item="120">
        <Direction>Incoming</Direction>
        <Netstat><LastIntervalLost>1</LastIntervalLost>
          <LastIntervalReceived>49</LastIntervalReceived></Netstat>
        <Type>Audio</Type>
      </Channel>
      <Channel item="122">
        <Direction>Incoming</Direction>
        <Netstat><LastIntervalLost>30</LastIntervalLost>
          <LastIntervalReceived>270</LastIntervalReceived></Netstat>
        <Type>Video</Type>
      </Channel>
      <Channel item="123">
        <Direction>Outgoing</Direction>
        <Netstat><LastIntervalLost>400</LastIntervalLost>
          <LastIntervalReceived>100</LastIntervalReceived></Netstat>
        <Type>Video</Type>
      </Channel>
      <Channel item="124">
        <Direction>Incoming</Direction>
        <Netstat><LastIntervalLost>0</LastIntervalLost>
          <LastIntervalReceived>0</LastIntervalReceived></Netstat>
        <Type>Video</Type>
      </Channel>
    </Call>
  </MediaChannels>
</Status>"""

# TC7 has no counters under MediaChannels; they are under Diagnostics, and
# the channel's name carries its direction.
TC7_MEDIA = b"""<?xml version="1.0"?>
<Status xmlns="http://www.tandberg.com/XML/CUIL/2.0" product="Cisco Codec"
        version="TC7.3.16">
  <MediaChannels item="1"><Call item="275">
    <IncomingVideoChannel item="13725"><ChannelRole item="1">Main</ChannelRole>
    </IncomingVideoChannel>
  </Call></MediaChannels>
</Status>"""

TC7_DIAGNOSTICS = b"""<?xml version="1.0"?>
<Status xmlns="http://www.tandberg.com/XML/CUIL/2.0" product="Cisco Codec"
        version="TC7.3.16">
  <Diagnostics item="1"><Call item="275"><Channels item="1">
    <IncomingAudioChannel item="13723"><Netstat item="1">
      <LastIntervalLost item="1">0</LastIntervalLost>
      <LastIntervalReceived item="1">200</LastIntervalReceived>
    </Netstat></IncomingAudioChannel>
    <IncomingVideoChannel item="13725"><Netstat item="1">
      <LastIntervalLost item="1">16</LastIntervalLost>
      <LastIntervalReceived item="1">1584</LastIntervalReceived>
    </Netstat></IncomingVideoChannel>
    <OutgoingVideoChannel item="13726"><Netstat item="1">
      <LastIntervalLost item="1">500</LastIntervalLost>
      <LastIntervalReceived item="1">500</LastIntervalReceived>
    </Netstat></OutgoingVideoChannel>
  </Channels></Call></Diagnostics>
</Status>"""

IDLE_MEDIA = b"""<?xml version="1.0"?><Status><MediaChannels/></Status>"""


class CodecMediaLossTests(unittest.TestCase):
    """#569: the codec's own counters, read the same way on CE and TC7."""

    def test_ce_takes_the_worst_incoming_stream(self):
        # Video 30 of 300 is 10%; the outgoing 80% is the far end's problem
        # to report, and an empty stream (sharing off) is no reading.
        self.assertAlmostEqual(CodecClient.parse_media_loss(CE_MEDIA), 10.0)

    def test_tc7_diagnostics_are_read_by_channel_name(self):
        self.assertAlmostEqual(CodecClient.parse_media_loss(TC7_DIAGNOSTICS),
                               1.0)

    def test_no_counters_is_unknown_not_zero(self):
        self.assertIsNone(CodecClient.parse_media_loss(TC7_MEDIA))
        self.assertIsNone(CodecClient.parse_media_loss(IDLE_MEDIA))

    def test_a_tc7_codec_falls_back_to_diagnostics(self):
        client = CodecClient()
        paths = []
        answers = {"/getxml?location=/Status/MediaChannels": TC7_MEDIA,
                   "/getxml?location=/Status/Diagnostics": TC7_DIAGNOSTICS}

        def get(device, path):
            paths.append(path)
            return answers[path], "https", 5
        client.get = get
        room = DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1")
        self.assertAlmostEqual(client.media_loss_pct(room), 1.0)
        self.assertEqual(paths, list(answers))

    def test_a_ce_codec_is_read_once(self):
        client = CodecClient()
        paths = []

        def get(device, path):
            paths.append(path)
            return CE_MEDIA, "https", 5
        client.get = get
        room = DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1")
        self.assertAlmostEqual(client.media_loss_pct(room), 10.0)
        self.assertEqual(paths, ["/getxml?location=/Status/MediaChannels"])


class QualityPexip:
    """Serves a scripted sequence of packet-loss readings, one per Pexip
    query: the dial-time participant lookup takes the first."""

    def __init__(self, readings):
        self.readings = list(readings)
        self.calls = 0

    def _next(self):
        idx = min(self.calls, len(self.readings) - 1)
        self.calls += 1
        return self.readings[idx]

    def find_participant(self, conference, hints):
        self._next()
        return {"id": "pex-1"}

    def participant_media_streams(self, participant_id):
        value = self._next()
        return [] if value is None else [{"rx_packet_loss": value}]

    @staticmethod
    def packet_loss_pct(streams):
        return PexipClient.packet_loss_pct(streams)


class HangingQualityPexip(QualityPexip):
    """QualityPexip whose media-stream read can hang (#406): once `hung` is
    set, it blocks on `release`, the way a Management Node that times out
    holds whichever thread asked for 32 s per request."""

    def __init__(self, readings):
        super().__init__(readings)
        self.hung = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def participant_media_streams(self, participant_id):
        if self.hung:
            self.entered.set()
            self.release.wait()
        return super().participant_media_streams(participant_id)


class WatchedLock:
    """Orchestrator._lock with a tripwire: `attempted` fires the next time
    the watched thread asks for it. Lets a test hold the lock, let a worker
    run up to it, and land a competing write first, deterministically."""

    def __init__(self, inner):
        self.inner = inner
        self.watched = None
        self.attempted = threading.Event()

    def watch(self, thread):
        self.watched = thread
        self.attempted.clear()

    def __enter__(self):
        if threading.current_thread() is self.watched:
            self.attempted.set()
        self.inner.acquire()
        return self

    def __exit__(self, *exc):
        self.inner.release()
        return False


class QualitySamplingTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org"),
        ])
        self.codec = FakeCodec()
        self.codec.set("Room A")

    def tearDown(self):
        self.db.close()

    def _connected_session(self, readings):
        pexip = QualityPexip(readings)
        orch = Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            pexip_client=pexip, sleep_fn=lambda s: None)
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        return orch, sid

    def _leg(self, sid):
        return self.db.calls.session_legs(sid)[0]

    def test_clean_call_is_flagged_ok(self):
        orch, sid = self._connected_session([0.2, 0.4])
        self.assertEqual(orch.sample_quality(sid), [])
        self.assertEqual(self._leg(sid)["quality_flag"], QUALITY_OK)

    def test_single_bad_sample_is_not_enough(self):
        # One blip is not a degraded class.
        orch, sid = self._connected_session([0.1, 12.0, 0.1])
        orch.sample_quality(sid)      # consumed by the connect-time verify
        self.assertEqual(orch.sample_quality(sid), [])

    def test_sustained_loss_flags_the_leg(self):
        orch, sid = self._connected_session([9.0])
        orch.sample_quality(sid)
        degraded = orch.sample_quality(sid)
        self.assertEqual(degraded, ["Room A"])
        self.assertEqual(self._leg(sid)["quality_flag"], QUALITY_DEGRADED)

    def test_worst_loss_is_retained(self):
        orch, sid = self._connected_session([3.0, 11.0, 1.0])
        for _ in range(4):
            orch.sample_quality(sid)
        self.assertAlmostEqual(self._leg(sid)["max_packet_loss_pct"], 11.0)

    def test_recovery_clears_the_flag_but_keeps_the_worst_reading(self):
        orch, sid = self._connected_session([9.0, 9.0, 0.1, 0.1, 0.1])
        for _ in range(5):
            orch.sample_quality(sid)
        leg = self._leg(sid)
        self.assertEqual(leg["quality_flag"], QUALITY_OK)
        self.assertAlmostEqual(leg["max_packet_loss_pct"], 9.0)

    def test_missing_stats_leave_the_leg_unflagged(self):
        orch, sid = self._connected_session([None])
        for _ in range(3):
            self.assertEqual(orch.sample_quality(sid), [])
        self.assertIsNone(self._leg(sid)["quality_flag"])

    def test_flag_stays_degraded_after_recovery(self):
        # F15: quality_flag must be sticky for the life of the leg, like
        # max_packet_loss_pct beside it — it used to flip straight back to
        # QUALITY_OK the moment breaches stopped, so a class that was
        # unusable for ten minutes and then recovered showed no degraded
        # media at all in the report/weekly email.
        orch, sid = self._connected_session([0.1, 9.0, 9.0, 0.1, 0.1])
        for _ in range(4):
            orch.sample_quality(sid)
        leg = self._leg(sid)
        self.assertEqual(leg["quality_flag"], QUALITY_DEGRADED)
        self.assertAlmostEqual(leg["max_packet_loss_pct"], 9.0)

    def test_quality_lookup_uses_working_hints(self):
        # F20: the participant lookup used to hint with
        # (pexip_participant_id, device_name), which find_participant can
        # never match — it only compares against remote_alias/source_alias/
        # remote_address/display_name, never a Pexip participant UUID or a
        # sentinel_config.json friendly name — so quality sampling always
        # fell through to the slower per-participant media-stream lookup.
        class StrictPexip:
            def find_participant(self, conference, hints):
                lowered = [h.lower() for h in hints if h]
                return ({"id": "pex-1"}
                        if "18101@example.org" in lowered else None)

            def participant_media_streams(self, participant_id):
                return ([{"rx_packet_loss": 9.0}]
                        if participant_id == "pex-1" else [])

            @staticmethod
            def packet_loss_pct(streams):
                return PexipClient.packet_loss_pct(streams)

        orch = Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            pexip_client=StrictPexip(), sleep_fn=lambda s: None)
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        orch.sample_quality(sid)      # first breach, not sustained yet
        degraded = orch.sample_quality(sid)
        # Two consecutive readings actually reach the leg now that the hints
        # can match — under the old (pexip_participant_id, device_name)
        # hints this would stay [] forever, with quality silently reading
        # as "no data" regardless of how bad the call really was.
        self.assertEqual(degraded, ["Room A"])
        self.assertAlmostEqual(self._leg(sid)["max_packet_loss_pct"], 9.0)

    def test_no_pexip_and_no_codec_counters_means_no_quality_data(self):
        orch = Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            sleep_fn=lambda s: None)
        sid = orch.connect_now(["Room A"], "dl@x", background=False)
        self.assertEqual(orch.sample_quality(sid), [])
        self.assertIsNone(self._leg(sid)["quality_flag"])

    def _codec_session(self, readings, pexip=None):
        codec = LossyCodec(readings)
        codec.set("Room A")
        orch = Orchestrator(self.config, codec, self.db, lambda m: None,
                            pexip_client=pexip, sleep_fn=lambda s: None)
        sid = orch.connect_now(["Room A"], "dl@x", background=False)
        return orch, sid, codec

    def test_with_no_pexip_the_codec_counters_flag_sustained_loss(self):
        # #569: with Pexip gone the codec is the only witness.
        orch, sid, codec = self._codec_session([8.0, 9.5])
        self.assertEqual(orch.sample_quality(sid), [])
        self.assertEqual(orch.sample_quality(sid), ["Room A"])
        leg = self._leg(sid)
        self.assertEqual(leg["quality_flag"], QUALITY_DEGRADED)
        self.assertAlmostEqual(leg["max_packet_loss_pct"], 9.5)
        self.assertEqual(codec.reads, ["Room A", "Room A"])

    def test_with_no_pexip_a_clean_codec_reading_is_ok(self):
        orch, sid, _codec = self._codec_session([0.0])
        self.assertEqual(orch.sample_quality(sid), [])
        self.assertEqual(self._leg(sid)["quality_flag"], QUALITY_OK)

    def test_a_leg_pexip_holds_is_still_read_from_pexip(self):
        orch, sid, codec = self._codec_session([50.0],
                                               pexip=QualityPexip([0.2]))
        orch.sample_quality(sid)
        self.assertEqual(self._leg(sid)["quality_flag"], QUALITY_OK)
        self.assertEqual(codec.reads, [])

    def test_a_leg_pexip_never_found_is_read_from_the_codec(self):
        # A codec-dialled leg Pexip could not match has no participant id.
        class Blind(QualityPexip):
            def find_participant(self, conference, hints):
                return None
        orch, sid, codec = self._codec_session([12.0, 12.0],
                                               pexip=Blind([0.0]))
        orch.sample_quality(sid)
        self.assertEqual(orch.sample_quality(sid), ["Room A"])
        self.assertEqual(codec.reads, ["Room A", "Room A"])

    def test_pexip_failure_does_not_raise(self):
        class Broken(QualityPexip):
            def find_participant(self, conference, hints):
                raise RuntimeError("mgmt node down")
        orch = Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            pexip_client=Broken([]), sleep_fn=lambda s: None)
        sid = orch.connect_now(["Room A"], "dl@x", background=False)
        self.assertEqual(orch.sample_quality(sid), [])

    def test_sample_landing_after_teardown_does_not_reconnect_the_leg(self):
        # #406: sampling now runs on its own thread, so teardown can land
        # between the Pexip read and the quality write. The write used to
        # pass the leg's state back in, read before the lock was taken, and
        # so put a torn-down leg back to CONNECTED.
        pexip = HangingQualityPexip([0.4])
        orch = Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            pexip_client=pexip, sleep_fn=lambda s: None)
        sid = orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        leg = orch.session(sid).legs[0]
        lock = orch._lock = WatchedLock(orch._lock)

        pexip.hung = True
        sampler = threading.Thread(target=orch.sample_quality, args=(sid,),
                                   daemon=True)
        sampler.start()
        self.assertTrue(pexip.entered.wait(5))
        with lock:
            lock.watch(sampler)
            pexip.release.set()
            # The reading is back and the sampler is at the lock with its
            # write; teardown gets there first.
            self.assertTrue(lock.attempted.wait(5))
            orch.disconnect(sid, background=False)
        sampler.join(5)

        self.assertFalse(sampler.is_alive())
        self.assertEqual(leg.state, LEG_DISCONNECTED)
        self.assertEqual(self._leg(sid)["state"], LEG_DISCONNECTED)


class SchedulerQualityTests(unittest.TestCase):
    DATE = "2026-01-15"

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.orch = FakeOrchestrator()
        self.alerter = FakeAlerter()
        self.clock = [datetime(2026, 1, 15, 9, 0, tzinfo=NY)]
        self.mono = [1000.0]

        series_id = self.db.schedule.insert_series(
            "Algebra 2", "12345@x", "09:00", "10:00", "3",
            self.DATE, self.DATE, json.dumps(["Room A"]))
        add_occurrence(self.db, series_id, self.DATE)
        self.occ_id = self.db.schedule.get_occurrences(self.DATE, self.DATE)[0]["occurrence_id"]

        self.sched = SchedulerThread(
            self.db, self.orch, lambda m: None, alerter=self.alerter,
            now_fn=local_clock(lambda: self.clock[0]), monotonic_fn=lambda: self.mono[0],
            timezone_name="America/New_York")
        self.sched._materialized_date = self.DATE

    def tearDown(self):
        self.db.close()

    def _status(self):
        return self.db.schedule.get_occurrences(self.DATE, self.DATE)[0]["status"]

    def test_sustained_degradation_downgrades_the_class_once(self):
        self.orch.quality_degraded = ["Room A"]
        self.sched.tick()                       # starts the class
        self.mono[0] += 60
        self.clock[0] += timedelta(minutes=1)
        self.sched.tick()                       # first quality sample

        self.assertEqual(self._status(), "degraded")
        self.assertIn("Class Quality Degraded", self.alerter.titles())

        self.mono[0] += 60
        self.clock[0] += timedelta(minutes=1)
        self.sched.tick()
        self.assertEqual(self.alerter.titles().count("Class Quality Degraded"), 1)

    def test_quality_is_rate_limited_off_the_tick(self):
        self.sched.tick()                        # starts the class
        self.mono[0] += 10
        self.clock[0] += timedelta(seconds=10)
        self.sched.tick()                        # first sample, once active
        before = self.orch.quality_samples
        self.assertEqual(before, 1)

        # The tick runs every 10s; sampling must not follow it.
        self.mono[0] += 5
        self.clock[0] += timedelta(seconds=5)
        self.sched.tick()
        self.assertEqual(self.orch.quality_samples, before)

        self.mono[0] += 60
        self.clock[0] += timedelta(seconds=60)
        self.sched.tick()
        self.assertEqual(self.orch.quality_samples, before + 1)

    def test_clean_class_stays_active(self):
        self.sched.tick()
        self.mono[0] += 60
        self.clock[0] += timedelta(minutes=1)
        self.sched.tick()
        self.assertEqual(self._status(), "active")
        self.assertNotIn("Class Quality Degraded", self.alerter.titles())


class QualityOffTheTickTests(unittest.TestCase):
    """#406: quality sampling reads the Pexip Management Node, and one that
    hangs by timeout holds the caller 32 s per listing. Sampling used to
    run inline on the scheduler tick, so the bell-time end and start of a
    class that needs no Management Node at all (direct Zoom) waited behind
    it. Real SchedulerThread and Orchestrator; only Pexip is faked."""

    DATE = "2026-01-15"
    ZOOM = "12345678901.6789..123456@zoomcrc.com"

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=True),
            DeviceConfig(name="Room Z", school="Brookside", ip="10.0.0.9",
                         sip_uri="11209@example.org", auto_answer=True),
        ])
        self.codec = FakeCodec()
        self.codec.set("Room A")
        self.codec.set("Room Z")
        self.pexip = HangingQualityPexip([9.0])
        self.orch = Orchestrator(self.config, self.codec, self.db, lambda m: None,
                                 pexip_client=self.pexip, sleep_fn=lambda s: None)
        # Cleanups run last-in first-out: free the hung node, then join.
        self.addCleanup(self.orch.stop)
        self.addCleanup(self.pexip.release.set)
        self.alerter = FakeAlerter()
        self.clock = [datetime(2026, 1, 15, 9, 15, tzinfo=NY)]
        self.mono = [1000.0]

        dest = self.db.schedule.create_external_destination("Zoom CRC", self.ZOOM)
        direct = {"destination_kind": KIND_EXTERNAL,
                  "external_destination_id": dest, "external_mode": MODE_DIRECT}
        # A: a VMR class live across the bell, so its quality is sampled.
        # C ends and D starts at 10:00: direct Zoom, codec-dialled, neither
        # needs the Management Node.
        for name, alias, start, end, room, kind in (
                ("A", "60001@example.org", "09:00", "10:30", "Room A", {}),
                ("C", "", "09:15", "10:00", "Room Z", direct),
                ("D", "", "10:00", "10:45", "Room Z", direct)):
            series_id = self.db.schedule.insert_series(name, alias, start, end, "3",
                                                       self.DATE, self.DATE,
                                                       json.dumps([room]), **kind)
            add_occurrence(self.db, series_id, self.DATE)

        self.sched = SchedulerThread(
            self.db, self.orch, lambda m: None, alerter=self.alerter,
            config=self.config, now_fn=local_clock(lambda: self.clock[0]),
            monotonic_fn=lambda: self.mono[0],
            timezone_name="America/New_York")
        self.sched._materialized_date = self.DATE

    def _advance(self, seconds):
        self.clock[0] += timedelta(seconds=seconds)
        self.mono[0] += seconds

    def _settle(self):
        self.assertTrue(self.orch.join_workers(5))

    def _tick_without_waiting(self):
        """Tick on a helper thread, so a tick stuck on the hung node fails
        the test instead of hanging the suite."""
        ticker = threading.Thread(target=self.sched.tick, daemon=True)
        ticker.start()
        ticker.join(5)
        self.assertFalse(ticker.is_alive(),
                         "the scheduler tick waited on the Management Node")

    def _occ(self, name):
        return next(o for o in self.db.schedule.get_occurrences(self.DATE, self.DATE)
                    if o["name"] == name)

    def _quality_threads(self, session_id):
        with self.orch._lock:
            return [t for t in self.orch._workers
                    if t.name == f"SentinelQuality-{session_id}" and t.is_alive()]

    def _start_classes(self):
        self.sched.tick()                       # A and C start
        self._settle()
        self.assertEqual(self.orch.session_state(self._occ("A")["session_id"]),
                         SESSION_ACTIVE)

    def test_hung_management_node_does_not_delay_bell_time_end_and_start(self):
        self._start_classes()
        self.clock[0] = datetime(2026, 1, 15, 10, 0, tzinfo=NY)
        self.mono[0] += 45 * 60
        self.pexip.hung = True

        self._tick_without_waiting()      # A is due a sample; C ends; D starts

        self.assertTrue(self.pexip.entered.wait(5))
        self.assertEqual(self._occ("C")["status"], "completed")
        self.assertIsNotNone(self._occ("D")["session_id"])

    def test_due_tick_skips_a_sample_still_in_flight(self):
        self._start_classes()
        a_sid = self._occ("A")["session_id"]
        c_sid = self._occ("C")["session_id"]
        other_entered, other_release = threading.Event(), threading.Event()
        self.addCleanup(other_release.set)

        def hold_direct_room(_device):
            other_entered.set()
            if not other_release.wait(5):
                raise AssertionError("test did not release direct-room quality read")
            return None

        # C has its own valid codec sample, which can overlap A's Pexip
        # sample on any platform. Count per session, not every quality
        # thread in the process, and make that overlap deterministic.
        self.codec.media_loss_pct = hold_direct_room
        self.pexip.hung = True
        self._advance(10)
        self._tick_without_waiting()      # first pass, stuck on the node
        self.assertTrue(self.pexip.entered.wait(5))
        self.assertTrue(other_entered.wait(5))
        self.assertEqual(len(self._quality_threads(a_sid)), 1)
        self.assertEqual(len(self._quality_threads(c_sid)), 1)

        self._advance(QUALITY_POLL_SEC)
        self._tick_without_waiting()      # due again, still in flight
        self.assertEqual(len(self._quality_threads(a_sid)), 1)
        self.assertEqual(len(self._quality_threads(c_sid)), 1)

        self.pexip.hung = False
        self.pexip.release.set()
        other_release.set()
        self._settle()
        calls = self.pexip.calls
        self._advance(QUALITY_POLL_SEC)
        self._tick_without_waiting()      # the guard cleared: a new pass
        self._settle()
        self.assertEqual(self.pexip.calls, calls + 1)

    def test_sustained_loss_still_degrades_the_class_once(self):
        # The verdict now reads what the last finished pass stored on the
        # legs, so it lands one tick after the second bad sample.
        self._start_classes()
        for _ in range(2):                      # two over-threshold passes
            self._advance(QUALITY_POLL_SEC)
            self.sched.tick()
            self._settle()

        self._advance(10)
        self.sched.tick()
        self.assertEqual(self._occ("A")["status"], "degraded")
        self.assertIn("Class Quality Degraded", self.alerter.titles())

        self._advance(QUALITY_POLL_SEC)
        self.sched.tick()
        self._settle()
        self.assertEqual(self.alerter.titles().count("Class Quality Degraded"), 1)


class ClockSanityTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.alerter = FakeAlerter()
        self.clock = [datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)]
        self.mono = [1000.0]
        self.sched = SchedulerThread(
            self.db, FakeOrchestrator(), lambda m: None, alerter=self.alerter,
            poll_interval=10, now_fn=local_clock(lambda: self.clock[0]),
            monotonic_fn=lambda: self.mono[0])
        self.sched._materialized_date = "2026-01-15"

    def tearDown(self):
        self.db.close()

    def _advance(self, wall_sec, mono_sec):
        self.clock[0] += timedelta(seconds=wall_sec)
        self.mono[0] += mono_sec
        self.sched.tick()

    def _clock_events(self):
        return [e for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)
                if e[1] in ("clock_jump", "scheduler_oversleep")]

    def test_normal_ticks_are_quiet(self):
        self.sched.tick()
        for _ in range(3):
            self._advance(10, 10)
        self.assertEqual(self._clock_events(), [])
        self.assertEqual(self.alerter.alerts, [])

    def test_forward_clock_jump_is_recorded(self):
        self.sched.tick()
        self._advance(3600, 10)          # wall raced ahead of elapsed time
        [event] = self._clock_events()
        self.assertEqual(event[1], "clock_jump")
        self.assertIn("forward", event[-1])
        self.assertEqual(self.alerter.alerts, [])

    def test_backward_clock_jump_is_recorded(self):
        self.sched.tick()
        self._advance(-600, 10)
        [event] = self._clock_events()
        self.assertEqual(event[1], "clock_jump")
        self.assertIn("backward", event[-1])

    def test_clock_jump_event_uses_naive_local_time_not_aware_utc(self):
        # F11: clock_jump/scheduler_oversleep events used to be written as
        # aware UTC (now.isoformat()), while every other event kind —
        # including this scheduler's own other two — writes naive local. An
        # event from the same instant could land on a different calendar
        # day once local time was past ~20:00.
        self.sched.tick()
        self._advance(3600, 10)
        events = self.db.fleet.device_events(SERVICE_EVENT_DEVICE)
        ts = next(e[0] for e in events if e[1] == "clock_jump")
        self.assertNotIn("+00:00", ts)
        self.assertNotIn("Z", ts)
        # 2026-01-15 09:00 UTC + 3600s wall = 10:00 UTC = 05:00 EST
        # (America/New_York, the scheduler's default zone, in winter).
        self.assertTrue(ts.startswith("2026-01-15T05:00"), ts)

    def test_oversleep_is_recorded(self):
        self.sched.tick()
        self._advance(300, 300)          # clock consistent, but we slept
        kinds = [e[1] for e in self._clock_events()]
        self.assertEqual(kinds, ["scheduler_oversleep"])
        self.assertEqual(self.alerter.alerts, [])

    def test_small_drift_is_tolerated(self):
        self.sched.tick()
        self._advance(15, 10)            # 5s of ordinary jitter
        self.assertEqual(self._clock_events(), [])


class RestoredSessionEndTests(unittest.TestCase):
    """A restored session's end comes from its occurrence row."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org"),
        ])
        self.codec = FakeCodec()
        self.codec.set("Room A")

    def tearDown(self):
        self.db.close()

    def _orchestrator(self):
        sleep_fn, monotonic_fn = fast_clock()
        return Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    def _crashed_session(self, auto_reconnect=True, occurrence_id=1):
        orch = self._orchestrator()
        sid = orch.connect_now(["Room A"], "dl-test@example.org",
                               occurrence_id=occurrence_id,
                               auto_reconnect=auto_reconnect, background=False)
        return sid

    def _class_ending_in(self, seconds):
        """A running class's occurrence, due to end `seconds` from now: what
        a restored session reads its end from (#444). Returns the id and the
        stored (start, end)."""
        today = datetime.now(NY).strftime("%Y-%m-%d")
        series = self.db.schedule.insert_series(
            "French 3", "dl-test@example.org", "08:00", "08:45", "0123456",
            today, today, json.dumps(["Room A"]))
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=40)
        end = now + timedelta(seconds=seconds)
        self.db.schedule.add_occurrence(series, today, starts_at_utc=store_utc(start),
                                        ends_at_utc=store_utc(end), status="active")
        occ = self.db.schedule.get_occurrences(today, today)[0]["occurrence_id"]
        return occ, start, end

    def test_room_gone_after_restart_in_the_last_minutes_is_left_out(self):
        # A restored session reads its end from the occurrence, so the
        # first monitor pass does not re-dial a room gone in its last minutes.
        occ, _start, _end = self._class_ending_in(END_OF_CLASS_NO_REDIAL_SEC - 60)
        sid = self._crashed_session(occurrence_id=occ)
        self.codec.set("Room A", connects=False)

        revived = self._orchestrator()
        revived.restore_sessions()
        dials = len(self.codec.dialed)
        revived.monitor_session(sid, background=False)

        self.assertEqual(self.db.calls.session_legs(sid)[0]["state"],
                         LEG_DISCONNECTED)
        self.assertEqual(len(self.codec.dialed), dials)

    def test_an_extended_class_keeps_its_later_end_across_a_restart(self):
        # The occurrence row is what an Extend writes, so a class extended
        # out of its last minutes before the restart is re-dialled as usual.
        occ, start, end = self._class_ending_in(END_OF_CLASS_NO_REDIAL_SEC - 60)
        self.assertTrue(self.db.schedule.extend_occurrence(
            occ, store_utc(start), store_utc(end + timedelta(minutes=10)), 600,
            end, lambda: datetime.now(timezone.utc)))
        sid = self._crashed_session(occurrence_id=occ)
        self.codec.set("Room A", connects=False)

        revived = self._orchestrator()
        revived.restore_sessions()
        dials = len(self.codec.dialed)
        revived.monitor_session(sid, background=False)

        self.assertGreater(len(self.codec.dialed), dials)


class OccurrenceUtcTests(unittest.TestCase):
    """Materialization writes resolved instants; the scheduler reads them."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def _series(self, start_date, end_date, days, start="09:00", end="10:00"):
        return self.db.schedule.insert_series("Algebra 2", "12345@x", start, end, days,
                                              start_date, end_date, json.dumps(["Room A"]))

    def test_materializer_stores_utc_instants(self):
        start = datetime.now() + timedelta(days=1)
        weekday = start.weekday()
        self._series(start.strftime("%Y-%m-%d"),
                     (start + timedelta(days=1)).strftime("%Y-%m-%d"), str(weekday))
        Materializer(self.db, timezone_name="America/New_York").run()

        row = self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]
        self.assertIsNotNone(row["starts_at_utc"])
        starts = parse_stored_utc(row["starts_at_utc"])
        self.assertEqual(starts.astimezone(NY).strftime("%H:%M"), "09:00")

    def test_backfill_on_the_next_materialize_pass(self):
        start = datetime.now() + timedelta(days=1)
        series_id = self._series(start.strftime("%Y-%m-%d"),
                                 start.strftime("%Y-%m-%d"), str(start.weekday()))
        self.db.schedule.add_occurrence(series_id, start.strftime("%Y-%m-%d"))
        self.assertIsNone(
            self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]["starts_at_utc"])

        Materializer(self.db, timezone_name="America/New_York").run()
        self.assertIsNotNone(
            self.db.schedule.get_occurrences("2000-01-01", "2100-01-01")[0]["starts_at_utc"])

    def test_a_past_row_without_instants_gets_them_on_the_next_pass(self):
        # Outside the horizon and long finished, so only the backfill
        # writes it; its window then reads like any other.
        series_id = self._series("2025-03-03", "2025-03-03", "0")
        self.db.schedule.add_occurrence(series_id, "2025-03-03", status="completed")

        Materializer(self.db, timezone_name="America/New_York").run()

        occ = self.db.schedule.get_occurrences("2025-03-03", "2025-03-03")[0]
        start, end = occurrence_window(occ, NY)
        self.assertEqual(start.astimezone(NY).strftime("%H:%M"), "09:00")
        self.assertEqual(end.astimezone(NY).strftime("%H:%M"), "10:00")

    def test_a_row_without_instants_has_no_window(self):
        series_id = self._series("2025-03-03", "2025-03-03", "0")
        self.db.schedule.add_occurrence(series_id, "2025-03-03", status="completed")
        occ = self.db.schedule.get_occurrences("2025-03-03", "2025-03-03")[0]
        with self.assertRaises(ValueError):
            occurrence_window(occ, NY)

    def test_a_class_running_across_local_midnight_is_not_swept(self):
        # Dated yesterday but still inside its window — the stale sweep must
        # not tear it down just because the calendar day rolled over.
        series_id = self._series("2026-01-15", "2026-01-15", "3",
                                 start="23:30", end="00:30")
        self.db.schedule.add_occurrence(series_id, "2026-01-15",
                                        "2026-01-16T04:30:00+00:00",
                                        "2026-01-16T05:30:00+00:00")
        occ_id = self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["occurrence_id"]
        self.db.schedule.update_occurrence_status(occ_id, "active", session_id=1)

        orch = FakeOrchestrator()
        orch.sessions[1] = "active"
        # 00:10 local on the 16th: past midnight, still mid-class.
        clock = [datetime(2026, 1, 16, 5, 10, tzinfo=timezone.utc)]
        sched = SchedulerThread(self.db, orch, lambda m: None,
                                now_fn=local_clock(lambda: clock[0]),
                                timezone_name="America/New_York")
        sched._materialized_date = "2026-01-16"

        sched.tick()
        self.assertEqual(orch.forced, [])
        self.assertEqual(orch.disconnects, [])
        self.assertEqual(
            self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["status"],
            "active")

        # And it does come down once the window really ends.
        clock[0] = datetime(2026, 1, 16, 5, 35, tzinfo=timezone.utc)
        sched.tick()
        self.assertEqual(orch.disconnects, [1])

    def test_firing_uses_the_stored_instant_not_the_local_string(self):
        # A class stored at 14:00Z fires when UTC says so, whatever the
        # host's own local timezone happens to be.
        series_id = self._series("2026-01-15", "2026-01-15", "3")
        self.db.schedule.add_occurrence(series_id, "2026-01-15",
                                        "2026-01-15T14:00:00+00:00",
                                        "2026-01-15T15:00:00+00:00")
        occ_id = self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["occurrence_id"]

        orch = FakeOrchestrator()
        clock = [datetime(2026, 1, 15, 13, 59, tzinfo=timezone.utc)]
        sched = SchedulerThread(self.db, orch, lambda m: None,
                                now_fn=local_clock(lambda: clock[0]),
                                timezone_name="America/New_York")
        sched._materialized_date = "2026-01-15"

        sched.tick()
        self.assertEqual(orch.connects, [])       # a minute before the bell

        clock[0] = datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc)
        sched.tick()
        self.assertEqual(len(orch.connects), 1)
        del occ_id


if __name__ == "__main__":
    unittest.main()
