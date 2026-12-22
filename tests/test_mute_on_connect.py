"""Per-room mute once a codec-placed call connects.

Willowview Valley Elementary joined the OAKMERE Psychology Zoom with its
microphones open, and turning on the codec's Conference AutoAnswer Mute did
nothing: a direct external class is always dialled by the codec itself, and
that setting only covers calls the codec answers. `mute_on_connect` has
Sentinel send the mute after the call it placed comes up — at the bell and
on a mid-class re-dial — and leaves Pexip-placed calls to AutoAnswer Mute.
"""

import json
import tempfile
import unittest
from pathlib import Path

from fixtures import make_config
from helpers import FakeAlerter, FakeCodec, FakePexip
from test_class_board import ScriptedCodec
from test_codec_commands import StubClient, make_device
from test_orchestrator import make_orchestrator

from sentinel.codec import CodecCommandError
from sentinel.config import ConfigError, DeviceConfig, load_config
from sentinel.db import DB
from sentinel.orchestrator import LEG_CONNECTED, LEG_FAILED, Orchestrator

MUTE_OK = b"""<?xml version="1.0"?>
<Command><MuteResult status="OK"/></Command>
"""

MUTE_ERROR = b"""<?xml version="1.0"?>
<Command><MuteResult status="Error"><Reason>Not allowed</Reason></MuteResult></Command>
"""

DEST = "81234560003.11223344@zoomcrc.com"


class MutingCodecMixin:
    def __init__(self):
        super().__init__()
        self.muted = []
        self.mute_error = None

    def mute_microphones(self, device):
        if self.mute_error is not None:
            raise self.mute_error
        self.muted.append(device.name)
        return True


class MutingCodec(MutingCodecMixin, FakeCodec):
    pass


class MutingScriptedCodec(MutingCodecMixin, ScriptedCodec):
    pass


def events(db, room):
    return [e[1] for e in db.fleet.device_events(room)]


class MuteCommandTests(unittest.TestCase):
    def test_mute_posts_the_microphones_mute_command(self):
        client = StubClient([MUTE_OK])
        self.assertTrue(client.mute_microphones(make_device()))
        self.assertIn('<Audio><Microphones><Mute command="True"/>',
                      client.posted[0])

    def test_a_refused_mute_raises_with_the_reason(self):
        client = StubClient([MUTE_ERROR])
        with self.assertRaises(CodecCommandError) as ctx:
            client.mute_microphones(make_device())
        self.assertIn("Not allowed", str(ctx.exception))


class MuteOnConnectConfigTests(unittest.TestCase):
    def _load(self, device_extra):
        device = {"name": "Room A", "ip": "10.0.0.1", **device_extra}
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"devices": [device]}, f)
        self.addCleanup(Path(f.name).unlink)
        return load_config(Path(f.name))

    def test_off_unless_asked_for(self):
        self.assertFalse(self._load({}).devices[0].mute_on_connect)

    def test_read_from_the_device_block_without_an_unknown_key_warning(self):
        cfg = self._load({"mute_on_connect": True})
        self.assertTrue(cfg.devices[0].mute_on_connect)
        self.assertFalse(any("mute_on_connect" in w for w in cfg.warnings))

    def test_only_a_literal_boolean_is_accepted(self):
        for value in ("true", 1):
            with self.assertRaises(ConfigError, msg=repr(value)):
                self._load({"mute_on_connect": value})

    def test_shown_in_the_effective_config(self):
        cfg = self._load({"mute_on_connect": True})
        self.assertTrue(cfg.effective_dict()["devices"][0]["mute_on_connect"])


class MuteAtTheBellTests(unittest.TestCase):
    def _orch(self, mute=True, **kw):
        orch, _, db, log = make_orchestrator(**kw)
        codec = MutingCodec()
        orch.codec = codec
        for dev in orch.config.devices:
            dev.mute_on_connect = mute and dev.name == "Room A"
        self.addCleanup(db.close)
        return orch, codec, db, log

    def test_a_codec_dialled_room_is_muted_once_connected(self):
        orch, codec, db, _ = self._orch()
        codec.set("Room A")
        codec.set("Room B")
        orch.connect_now(["Room A", "Room B"], DEST, background=False)

        self.assertEqual(codec.muted, ["Room A"])
        self.assertIn("muted_on_connect", events(db, "Room A"))
        self.assertNotIn("muted_on_connect", events(db, "Room B"))

    def test_nothing_is_muted_when_the_option_is_off(self):
        orch, codec, _, _ = self._orch(mute=False)
        codec.set("Room A")
        orch.connect_now(["Room A"], DEST, background=False)
        self.assertEqual(codec.muted, [])

    def test_a_room_that_never_connects_is_not_muted(self):
        orch, codec, _, _ = self._orch()
        codec.set("Room A", connects=False)
        orch.connect_now(["Room A"], DEST, occurrence_id=1, background=False)
        self.assertEqual(orch.sessions_snapshot()[0]["legs"][0]["state"],
                         LEG_FAILED)
        self.assertEqual(codec.muted, [])

    def test_a_failed_mute_is_recorded_and_the_room_stays_in_the_class(self):
        orch, codec, db, log = self._orch()
        codec.set("Room A")
        codec.mute_error = OSError("timed out")
        orch.connect_now(["Room A"], DEST, background=False)

        self.assertEqual(orch.sessions_snapshot()[0]["legs"][0]["state"],
                         LEG_CONNECTED)
        self.assertIn("mute_failed", events(db, "Room A"))

    def test_a_pexip_placed_call_is_left_to_the_codecs_auto_answer_mute(self):
        orch, codec, _, _ = self._orch(pexip=FakePexip(), auto_answer=True,
                                       dial_direction="pexip")
        codec.set("Room A")
        orch.connect_now(["Room A"], "dl-test@example.org", background=False)
        self.assertEqual(orch.sessions_snapshot()[0]["legs"][0]["state"],
                         LEG_CONNECTED)
        self.assertEqual(codec.dialed, [])
        self.assertEqual(codec.muted, [])


class MuteOnRedialTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", mute_on_connect=True),
        ])
        self.codec = MutingScriptedCodec()
        self.orch = Orchestrator(config, self.codec, self.db, lambda m: None,
                                 alerter=FakeAlerter(),
                                 sleep_fn=lambda s: None,
                                 monotonic_fn=lambda: 1000.0)

    def test_a_room_dialled_back_in_mid_class_is_muted_again(self):
        # 2026-10-21: Willowview dropped at 08:44 and the re-dial is a fresh
        # codec-placed call, which comes up unmuted like the first one.
        sid = self.orch.connect_now(["Room A"], DEST, occurrence_id=1,
                                    background=False)
        self.assertEqual(self.codec.muted, ["Room A"])

        self.codec.set_in_call("Room A", False)
        result = self.orch.monitor_session(sid, background=False)

        self.assertEqual(result["recovered"], ["Room A"])
        self.assertEqual(self.codec.muted, ["Room A", "Room A"])


if __name__ == "__main__":
    unittest.main()
