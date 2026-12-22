"""The active dial-out probe (#30 Phase 3).

Everything here runs against fakes. What these tests pin
is the logic that turns what Pexip reports into a verdict, and the refusals
that keep it from ringing an occupied room.
"""

import unittest
from pathlib import Path

from sentinel.config import DeviceConfig
from sentinel.dialout_probe import (
    PROBE_CONNECTED,
    PROBE_ERROR,
    PROBE_NO_PARTICIPANT,
    PROBE_REFUSED,
    PROBE_STUCK_CONNECTING,
)
from sentinel.db import DB
from sentinel.dialout_probe import DialoutProbe, classify, is_connected

from helpers import ScriptedProbePexip

ROOM = DeviceConfig(name="Local STC Dining Hall", school="STC",
                    ip="10.20.32.50", sip_uri="90019@example.org",
                    auto_answer=True)


class FakeCodec:
    def __init__(self, calls=(), error=None):
        self.calls = list(calls)
        self.error = error

    def fetch_status_xml(self, device):
        if self.error:
            raise self.error
        # (xml_bytes, protocol, latency_ms) — the real signature. An earlier
        # version of this fake returned bare bytes, which let the tests pass
        # over a probe that crashed on the first live codec it touched.
        return b"<Status/>", "https", 12

    def parse_status(self, xml):
        return {"calls": self.calls}


def _connected(addr="10.20.32.50"):
    return {"service_type": "conference", "remote_address": addr,
            "connect_time": "2026-07-29T18:00:00"}


def _connecting(addr=""):
    return {"service_type": "connecting", "remote_address": addr,
            "connect_time": None}


class ClassifyTest(unittest.TestCase):
    def test_connected_wins(self):
        self.assertEqual(classify(True, True), PROBE_CONNECTED)

    def test_seen_but_never_connected_is_stuck(self):
        """NTC ETC's signature: a participant wedged in `connecting`."""
        self.assertEqual(classify(True, False), PROBE_STUCK_CONNECTING)

    def test_never_seen_is_no_participant(self):
        """STC ETC's signature: nothing ever appears at all."""
        self.assertEqual(classify(False, False), PROBE_NO_PARTICIPANT)


class IsConnectedTest(unittest.TestCase):
    def test_null_connect_time_is_not_connected(self):
        """The discriminator. A participant existing means Pexip accepted the
        dial, not that the room answered — which is exactly the state an
        unreachable room sits in indefinitely."""
        self.assertFalse(is_connected(_connecting()))

    def test_connect_time_and_matching_address(self):
        self.assertTrue(is_connected(_connected(), "10.20.32.50"))

    def test_wrong_remote_address_is_not_this_room(self):
        self.assertFalse(is_connected(_connected("10.0.0.9"), "10.20.32.50"))

    def test_missing_participant(self):
        self.assertFalse(is_connected(None))


class ProbeOutcomeTest(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def probe(self, pexip, codec=None):
        return DialoutProbe(pexip, codec_client=codec or FakeCodec(),
                            db=self.db, log=lambda *a: None,
                            observe_sec=3, sleep_fn=lambda s: None)

    def test_a_room_that_answers_is_connected_and_recorded(self):
        pexip = ScriptedProbePexip(states=[_connecting(), _connected()])
        res = self.probe(pexip).run(ROOM, "60001")
        self.assertEqual(res["outcome"], PROBE_CONNECTED)
        stored = self.db.fleet.latest_dialout_probes()["Local STC Dining Hall"]
        self.assertEqual(stored["outcome"], PROBE_CONNECTED)
        self.assertEqual(stored["participant_id"], "pid-abc")

    def test_a_stranded_leg_is_stuck_not_connected(self):
        pexip = ScriptedProbePexip(states=[_connecting()] * 10)
        res = self.probe(pexip).run(ROOM, "60001")
        self.assertEqual(res["outcome"], PROBE_STUCK_CONNECTING)

    def test_nothing_ever_appearing_is_no_participant(self):
        res = self.probe(ScriptedProbePexip(states=[])).run(ROOM, "60001")
        self.assertEqual(res["outcome"], PROBE_NO_PARTICIPANT)

    def test_a_rejected_dial_is_refused_not_unreachable(self):
        """The only dial-out failures already in the ledger are HTTP 400s, one
        against a room that works (§6.5). A refusal describes the request, so
        it must never be recorded as evidence about the room."""
        pexip = ScriptedProbePexip(dial_error=RuntimeError("HTTP 400: Bad Request"))
        res = self.probe(pexip).run(ROOM, "60001")
        self.assertEqual(res["outcome"], PROBE_REFUSED)
        self.assertIn("400", res["detail"])
        self.assertEqual(pexip.dialled, [])

    def test_observation_failure_is_error_not_a_verdict_about_the_room(self):
        class Boom(ScriptedProbePexip):
            def get_participant(self, pid):
                raise RuntimeError("management node unreachable")
        pexip = Boom()
        res = self.probe(pexip).run(ROOM, "60001")
        self.assertEqual(res["outcome"], PROBE_ERROR)
        # "Always tears down, including on the paths that raise" — a leg left
        # ringing a classroom because the observation loop threw is the one
        # outcome the probe must not have.
        self.assertEqual(pexip.disconnected, ["pid-abc"])


class ProbeSafetyTest(unittest.TestCase):
    def probe(self, pexip, codec=None):
        return DialoutProbe(pexip, codec_client=codec, db=None,
                            log=lambda *a: None, observe_sec=2,
                            sleep_fn=lambda s: None)

    def test_node_with_a_live_participant_is_not_idle(self):
        busy = ScriptedProbePexip(live=[{"display_name": "Spanish II"}])
        self.assertFalse(self.probe(busy).node_is_idle())

    def test_idle_node(self):
        self.assertTrue(self.probe(ScriptedProbePexip()).node_is_idle())

    def test_a_codec_already_in_a_call_is_not_idle(self):
        """A room can be busy in a call Pexip cannot see — a direct dial, or a
        Zoom meeting. Dialling into that is the intrusion this prevents."""
        codec = FakeCodec(calls=[{"remote": "10.0.0.5"}])
        idle, detail = self.probe(ScriptedProbePexip(), codec).codec_is_idle(ROOM)
        self.assertFalse(idle)
        self.assertIn("in 1 call", detail)

    def test_an_unreachable_codec_is_not_idle(self):
        """A probe cannot certify a room it cannot see is empty."""
        codec = FakeCodec(error=OSError("timed out"))
        idle, detail = self.probe(ScriptedProbePexip(), codec).codec_is_idle(ROOM)
        self.assertFalse(idle)
        self.assertIn("unreachable", detail)

    def test_teardown_uses_per_participant_disconnect(self):
        """Never conference-level: the probe must not be able to end a call it
        did not start. Conference disconnect would take an entire class down."""
        pexip = ScriptedProbePexip(states=[_connected()])
        self.probe(pexip, FakeCodec()).run(ROOM, "60001")
        self.assertEqual(pexip.disconnected, ["pid-abc"])
        self.assertEqual(pexip.conference_disconnects, [])

    def test_a_failed_dial_is_still_torn_down(self):
        """The stranded-leg case is precisely the one that must be cleaned up,
        and the one the codec cannot help with — it never answered."""
        pexip = ScriptedProbePexip(states=[_connecting()] * 10)
        self.probe(pexip, FakeCodec()).run(ROOM, "60001")
        self.assertEqual(pexip.disconnected, ["pid-abc"])


class LiveRegisteredAliasesTest(unittest.TestCase):
    """Which aliases hold a registration on a node the deployment still has.

    Modelled on the live node: `198.51.100.110` accepted registrations in 2022
    and is no longer among the configured worker VMs, so four rooms carry
    bindings that can never be routed to.
    """

    def _client(self, workers, registrations):
        from sentinel.config import PexipConfig
        from sentinel.pexip import PexipClient

        class Stub(PexipClient):
            def __init__(self):
                super().__init__(PexipConfig(address="https://pexip.example",
                                             username="u", password="p"))

            def get_worker_vms(self):
                return workers

            def get_registrations(self):
                return registrations

        return Stub()

    WORKERS = [{"name": "conf1", "address": "198.51.100.101"},
               {"name": "PexipEdge1", "address": "198.51.100.111"}]

    def test_registration_on_a_live_node_counts(self):
        c = self._client(self.WORKERS, [
            {"alias": "18115@example.org", "node": "198.51.100.101"}])
        self.assertEqual(c.live_registered_aliases(), {"18115@example.org"})

    def test_registration_on_a_departed_node_does_not(self):
        c = self._client(self.WORKERS, [
            {"alias": "18103@example.org", "node": "198.51.100.110"}])
        self.assertEqual(c.live_registered_aliases(), set())

    def test_one_live_binding_is_enough_when_a_stale_one_also_exists(self):
        """Most working rooms carry two: a 2022 binding on the old node and a
        current one. The stale copy must not disqualify them."""
        c = self._client(self.WORKERS, [
            {"alias": "18115@example.org", "node": "198.51.100.110"},
            {"alias": "18115@example.org", "node": "198.51.100.101"}])
        self.assertEqual(c.live_registered_aliases(), {"18115@example.org"})

    def test_aliases_are_lowercased(self):
        c = self._client(self.WORKERS, [
            {"alias": "18115@Example.org", "node": "198.51.100.101"}])
        self.assertEqual(c.live_registered_aliases(), {"18115@example.org"})

    def test_a_worker_without_an_address_is_ignored(self):
        """status/v1/worker_vm reports address: None on this version, which is
        why the configuration resource is used. If one ever comes back blank,
        it must not turn into a node named 'None' that matches nothing."""
        c = self._client(self.WORKERS + [{"name": "ghost", "address": None}], [
            {"alias": "18115@example.org", "node": "None"}])
        self.assertEqual(c.live_registered_aliases(), set())


class DisconnectParticipantTest(unittest.TestCase):
    """Per-participant disconnect, against a stubbed transport.

    The command exists on this install — an earlier claim that it did not was
    read off the bundled API PDF rather than the node.
    """

    def _client(self, responses):
        from sentinel.config import PexipConfig
        from sentinel.pexip import PexipClient

        class Stub(PexipClient):
            def __init__(self):
                super().__init__(PexipConfig(address="https://pexip.example",
                                             username="u", password="p"))
                self.responses = list(responses)
                self.calls = []

            def _request(self, method, path, params=None, body=None):
                self.calls.append((method, path, body))
                resp = self.responses.pop(0)
                if isinstance(resp, Exception):
                    raise resp
                return resp

        return Stub()

    def test_disconnects_by_id(self):
        client = self._client([{"status": "success"}])
        self.assertTrue(client.disconnect_participant("pid-1"))
        method, path, body = client.calls[0]
        self.assertEqual((method, path),
                         ("POST", "/api/admin/command/v1/participant/disconnect/"))
        self.assertEqual(body, {"participant_id": "pid-1"})

    def test_no_id_makes_no_request(self):
        client = self._client([])
        self.assertFalse(client.disconnect_participant(""))
        self.assertEqual(client.calls, [])

    def test_a_400_saying_the_participant_is_gone_is_not_an_error(self):
        """What a dial that never produced a participant returns. Verified
        against the live node: this install answers with a 400, not a 404, so
        handling only 404 made every unreachable-room probe end by telling the
        operator to check a node that was already clean."""
        from sentinel.pexip import PexipError
        client = self._client([PexipError(
            'POST /api/admin/command/v1/participant/disconnect/ -> HTTP 400 '
            '{"disconnect": {"participant_id": ["Failed to find participant."]}}')])
        self.assertFalse(client.disconnect_participant("pid-gone"))

    def test_a_404_is_also_not_an_error(self):
        from sentinel.pexip import PexipError
        client = self._client([PexipError("... -> HTTP 404 not found")])
        self.assertFalse(client.disconnect_participant("pid-gone"))

    def test_a_real_failure_still_raises(self):
        """"Pexip is unreachable" must stay distinguishable from "that leg is
        already gone"."""
        from sentinel.pexip import PexipError
        client = self._client([PexipError("... -> HTTP 500 server error")])
        with self.assertRaises(PexipError):
            client.disconnect_participant("pid-1")


class ProbeFeedsReadinessTest(unittest.TestCase):
    """End to end: a probe result changes what readiness reports."""

    def setUp(self):
        self.db = DB(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def _readiness(self):
        from sentinel.readiness import compute_class_readiness
        return compute_class_readiness(
            participants=[ROOM.name], vmr_alias="7001",
            fleet={ROOM.name: {"status": "OK"}}, config_devices=[ROOM],
            known_vmr_aliases={"7001"},
            dialout_probes=self.db.fleet.latest_dialout_probes(),
            destination_kind=None, external_mode=None, destination="7001",
            dial_direction=None)

    def test_unproven_until_probed_then_verified(self):
        self.assertEqual(self._readiness()["dialout_state"], "unproven")
        DialoutProbe(ScriptedProbePexip(states=[_connected()]), codec_client=FakeCodec(),
                     db=self.db, log=lambda *a: None, observe_sec=2,
                     sleep_fn=lambda s: None).run(ROOM, "60001")
        self.assertEqual(self._readiness()["dialout_state"], "verified")

    def test_a_failed_probe_blocks_the_room(self):
        DialoutProbe(ScriptedProbePexip(states=[]), codec_client=FakeCodec(),
                     db=self.db, log=lambda *a: None, observe_sec=2,
                     sleep_fn=lambda s: None).run(ROOM, "60001")
        res = self._readiness()
        self.assertEqual(res["dialout_state"], "blocked")
        self.assertTrue(res["dialout_warnings"])


if __name__ == "__main__":
    unittest.main()
