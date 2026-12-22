import unittest

from sentinel.codec_config import (capture_configurations,
                                   survey_auto_answer)
from sentinel.config import DeviceConfig
from sentinel.pexip_capture import Capture

from fixtures import make_config


class CodecFake:
    def get(self, device, path):
        if "AutoAnswer" in path:
            return b"<AutoAnswer><Mode>On</Mode><Delay>0</Delay></AutoAnswer>", "https", 2
        settings = "".join(f"<S{i}>v</S{i}>" for i in range(220))
        return f'<Configuration product="Codec" version="1">{settings}</Configuration>'.encode(), "https", 3


class PexipCaptureFake:
    def __init__(self):
        self.config_calls = 0

    @staticmethod
    def _objects(payload):
        return payload.get("objects", [])

    def _request(self, method, path, params=None):
        if "configuration" in path:
            self.config_calls += 1
            rows = [] if self.config_calls == 1 else [{"name": "New VMR"}]
        elif "status/v1/conference" in path:
            rows = [{"id": "c1", "name": "Live"}]
        elif "status/v1/participant" in path:
            rows = [{"id": "p1", "display_name": "Room", "conference": "Live"}]
        else:
            rows = [{"id": "h1", "start_time": "2026-08-19T10:00:00"}]
        return {"objects": rows}

    def participant_history(self, limit=200):
        return [{"id": "p1", "start_time": "2026-08-19T10:00:00"}]


class ExtractedServiceTests(unittest.TestCase):
    def test_codec_survey_and_capture(self):
        device = DeviceConfig(name="Room", school="School", ip="10.0.0.1")
        config = make_config(devices=[device])
        rows = survey_auto_answer(config, CodecFake())
        self.assertEqual(rows[0]["status"], "confirmed")
        self.assertTrue(rows[0]["actual_auto_answer"])
        capture = capture_configurations([device], CodecFake, workers=1)
        self.assertTrue(capture[0]["ok"])
        self.assertEqual(capture[0]["setting_count"], 220)

    def test_capture_samples_history_and_vmr_diff(self):
        ticks = iter([0, 0, 2])
        logs = []
        capture = Capture(PexipCaptureFake(), "https://pexip", logs.append,
                          now_fn=lambda: "2026-08-19T10:00:00",
                          monotonic_fn=lambda: next(ticks),
                          sleep_fn=lambda _seconds: None)
        result = capture.run(1, .25, settle_sec=0)
        self.assertIn("p1", result["participants_seen"])
        self.assertEqual(result["vmrs_created"], ["New VMR"])
        self.assertEqual(len(result["history_participants"]), 1)
