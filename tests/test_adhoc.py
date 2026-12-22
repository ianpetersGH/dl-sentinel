"""Ad-hoc dialling: the connect API, and what changes for an external bridge.

Three behaviours in the orchestrator only make sense against a VMR on our
own Pexip — the dial-out fallback, participant verification, and ending the
conference at teardown. Pointed at a Zoom meeting they ask the Management
Node about a conference it has never heard of, so a session records what
kind of destination it is dialling rather than guessing later.
"""

import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from sentinel.db import DB
from sentinel.destinations import KIND_EXTERNAL, KIND_VMR
from sentinel.orchestrator import LEG_CONNECTED, LEG_FAILED, Orchestrator
from sentinel.web import create_app

from fixtures import make_config, make_service
from helpers import authenticated_client
from test_orchestrator import FakeCodec, FakePexip, fast_clock

TOKEN = "sekrit"
MEETING = "12345678901"
ZOOM = f"{MEETING}@zoomcrc.com"


class RecordingPexip(FakePexip):
    """FakePexip that also remembers which conferences it was asked about,
    so "we never called Pexip at all" is testable."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.participant_lookups = []

    def find_participant(self, conference, hints):
        self.participant_lookups.append(conference)
        return super().find_participant(conference, hints)


class OrchestratorExternalTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.codec = FakeCodec()
        self.pexip = RecordingPexip()
        self.log = []
        sleep_fn, monotonic_fn = fast_clock()
        self.orch = Orchestrator(make_config(sip=True, auto_answer=True),
                                 self.codec, self.db,
                                 self.log.append, pexip_client=self.pexip,
                                 sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    def tearDown(self):
        self.db.close()

    def test_a_zoom_destination_is_recorded_as_external(self):
        self.codec.set("Room A")
        self.orch.connect_now(["Room A"], ZOOM, background=False)
        row = self.db.calls.load_open_sessions()[0]
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(self.orch.sessions_snapshot()[0]["destination_kind"],
                         KIND_EXTERNAL)

    def test_a_vmr_destination_still_reads_as_a_vmr(self):
        self.codec.set("Room A")
        self.orch.connect_now(["Room A"], "12345", background=False)
        self.assertEqual(self.db.calls.load_open_sessions()[0]["destination_kind"],
                         KIND_VMR)

    def test_pexip_is_not_asked_to_verify_an_external_call(self):
        # Pexip is not in this call, so asking would report a missing room
        # for a class that is running perfectly well.
        self.codec.set("Room A")
        sid = self.orch.connect_now(["Room A"], ZOOM, background=False)
        leg = self.db.calls.session_legs(sid)[0]
        self.assertEqual(leg["state"], LEG_CONNECTED)
        self.assertEqual(leg["pexip_verified"], 0)
        self.assertEqual(self.pexip.participant_lookups, [])

    def test_the_dialout_fallback_is_skipped_for_an_external_call(self):
        # Pexip can only pull a room into a conference it hosts.
        self.codec.set("Room A", dial_ok=False)
        sid = self.orch.connect_now(["Room A"], ZOOM, background=False)
        self.assertEqual(self.db.calls.session_legs(sid)[0]["state"], LEG_FAILED)
        self.assertEqual(self.pexip.dialouts, [])

    def test_the_dialout_fallback_still_runs_for_a_vmr(self):
        self.codec.set("Room A", dial_ok=False)
        self.orch.connect_now(["Room A"], "12345", background=False)
        self.assertEqual(len(self.pexip.dialouts), 1)

    def test_teardown_does_not_end_someone_elses_conference(self):
        self.codec.set("Room A")
        sid = self.orch.connect_now(["Room A"], ZOOM, background=False)
        self.orch.disconnect(sid, background=False)
        self.assertEqual(self.pexip.conference_disconnects, [])
        # The rooms still hang up — that is the part that matters.
        self.assertEqual(self.db.calls.session_legs(sid)[0]["state"], "disconnected")

    def test_teardown_still_ends_our_own_conference(self):
        self.codec.set("Room A")
        sid = self.orch.connect_now(["Room A"], "12345", background=False)
        self.orch.disconnect(sid, background=False)
        self.assertEqual(self.pexip.conference_disconnects, ["12345"])

    def test_force_disconnect_leaves_an_external_bridge_alone(self):
        # No Session object here (post-restart teardown), so the destination
        # string is all there is to go on.
        self.orch.force_disconnect(["Room A"], ZOOM, destination_kind=None)
        self.assertEqual(self.pexip.conference_disconnects, [])

    def test_pull_room_in_is_refused_for_an_external_call(self):
        self.codec.set("Room A")
        sid = self.orch.connect_now(["Room A"], ZOOM, background=False)
        with self.assertRaises(ValueError) as ctx:
            self.orch.dialout_leg(sid, "Room A")
        self.assertIn("external bridge", str(ctx.exception))

    def test_the_kind_survives_a_restart(self):
        self.codec.set("Room A")
        sid = self.orch.connect_now(["Room A"], ZOOM, background=False)

        sleep_fn, monotonic_fn = fast_clock()
        restarted = Orchestrator(make_config(sip=True, auto_answer=True),
                                 self.codec, self.db,
                                 self.log.append, pexip_client=self.pexip,
                                 sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)
        self.assertIn(sid, restarted.restore_sessions())
        restarted.disconnect(sid, background=False)
        self.assertEqual(self.pexip.conference_disconnects, [])


class ConnectApiTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service(make_config(sip=True, auto_answer=True))
        self.dialled = []
        self.service.orchestrator.connect_now = self._connect_now
        self.client = authenticated_client(create_app(self.service), TOKEN)

    def tearDown(self):
        self.service.db.close()

    def _connect_now(self, devices, destination, destination_kind=None,
                     **kwargs):
        self.dialled.append((list(devices), destination, destination_kind))
        return 501

    def post(self, body, token=TOKEN):
        return self.client.post("/api/connect", json=body,
                                headers={"X-CSRF-Token": token})

    def test_a_zoom_meeting_is_assembled_server_side(self):
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": "123 4567 8901",
                                   "passcode": "6789", "host_key": "987654"}})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["destination"],
                         f"{MEETING}.6789..987654@zoomcrc.com")
        self.assertEqual(self.dialled[0][1], f"{MEETING}.6789..987654@zoomcrc.com")
        self.assertEqual(self.dialled[0][2], KIND_EXTERNAL)

    def test_the_response_says_what_was_actually_dialled(self):
        # The panel builds the same string for preview only; this is the
        # authoritative one, so a disagreement is visible immediately.
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": MEETING}})
        self.assertEqual(resp.get_json()["destination"], ZOOM)
        self.assertEqual(resp.get_json()["destination_kind"], KIND_EXTERNAL)

    def test_a_plain_vmr_still_works_unchanged(self):
        resp = self.post({"devices": ["Room A"], "destination": "12345"})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(self.dialled[0][1], "12345")
        self.assertEqual(self.dialled[0][2], KIND_VMR)

    def test_a_bad_meeting_id_is_a_400_that_says_why(self):
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": "not-a-meeting"}})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("digits", resp.get_json()["description"])
        self.assertEqual(self.dialled, [])       # nothing was dialled

    def test_a_bad_host_key_is_a_400(self):
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": MEETING, "host_key": "12"}})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("exactly 6", resp.get_json()["description"])

    def test_a_missing_destination_is_a_400(self):
        resp = self.post({"devices": ["Room A"]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("destination is required",
                      resp.get_json()["description"])

    def test_a_zoom_block_of_the_wrong_shape_is_a_400(self):
        resp = self.post({"devices": ["Room A"], "zoom": "12345678901"})
        self.assertEqual(resp.status_code, 400)

    def test_a_regional_crc_host_is_dialled_not_rewritten(self):
        """All three Zoom blocks in web.py carry the domain (#291).
        Defaulting it away dials a real address at the wrong CRC, which
        from the classroom looks exactly like a broken codec."""
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": MEETING,
                                   "domain": "eu01.zoomcrc.com"}})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["destination"],
                         f"{MEETING}@eu01.zoomcrc.com")
        self.assertEqual(self.dialled[0][1], f"{MEETING}@eu01.zoomcrc.com")

    def test_a_host_that_is_not_a_crc_is_refused(self):
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": MEETING,
                                   "domain": "evil.example"}})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.dialled, [])

    def test_a_falsy_non_string_domain_is_refused_not_defaulted(self):
        """The type guard has to run before the default, or 0/False/[]
        are swallowed by the `or` rather than refused."""
        for bad in (0, False, [], {}):
            resp = self.post({"devices": ["Room A"],
                              "zoom": {"meeting_id": MEETING, "domain": bad}})
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(self.dialled, [])

    def test_an_absent_domain_still_means_the_default_crc(self):
        resp = self.post({"devices": ["Room A"],
                          "zoom": {"meeting_id": MEETING, "domain": None}})
        self.assertEqual(resp.get_json()["destination"], ZOOM)

    # -- a saved external room (#291, spec §7) ---------------------------

    def _register(self, name="OAKMERE SOC 150A", destination=ZOOM):
        return self.service.db.schedule.create_external_destination(
            name, destination, KIND_EXTERNAL)

    def test_a_registered_room_is_resolved_and_dialled_by_id(self):
        """The dropdown sends the id; the server decides what that means.

        Which is the point: the string a page is holding came from whatever
        it last loaded, and the registry is what the class board, the
        scheduler and this call all have to agree about.
        """
        dest_id = self._register()
        resp = self.post({"devices": ["Room A"],
                          "external_destination_id": dest_id})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["destination"], ZOOM)
        self.assertEqual(resp.get_json()["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(self.dialled[0], (["Room A"], ZOOM, KIND_EXTERNAL))

    def test_a_registry_row_is_dialled_as_external_whatever_it_stores(self):
        # A row in that table is somebody else's bridge by definition. A
        # stored 'vmr' would otherwise turn the dial-out fallback,
        # participant verification and the teardown disconnect back on
        # against a conference that was never ours.
        dest_id = self._register(destination=ZOOM)
        self.service.db.conn.execute(
            "UPDATE external_destinations SET kind = 'vmr' WHERE id = ?",
            (dest_id,))
        self.service.db.conn.commit()
        resp = self.post({"devices": ["Room A"],
                          "external_destination_id": dest_id})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(self.dialled[0][2], KIND_EXTERNAL)

    def test_a_room_id_that_arrived_as_a_string_is_taken(self):
        # A form field posts "7" where an agent posts 7, and the registry
        # id tolerates both everywhere else it is read.
        dest_id = self._register()
        resp = self.post({"devices": ["Room A"],
                          "external_destination_id": str(dest_id)})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(self.dialled[0][1], ZOOM)

    def test_a_room_deleted_since_the_page_loaded_is_a_clean_refusal(self):
        """The reason the id is sent rather than the string. A deleted room
        posted as its address would be dialled at a bridge nothing of ours
        knows about any more — an ad-hoc call to nowhere, and silent."""
        dest_id = self._register()
        self.service.db.schedule.delete_external_destination(dest_id)
        resp = self.post({"devices": ["Room A"],
                          "external_destination_id": dest_id})
        self.assertEqual(resp.status_code, 400)
        self.assertIn(f"Unknown external room: {dest_id}",
                      resp.get_json()["description"])
        self.assertEqual(self.dialled, [])

    def test_a_room_and_an_address_together_are_refused(self):
        # Two different answers to where these rooms are dialling. Ranking
        # them would dial somewhere the operator did not ask for.
        dest_id = self._register()
        for extra in ({"destination": "12345"},
                      {"zoom": {"meeting_id": MEETING}}):
            resp = self.post({"devices": ["Room A"],
                              "external_destination_id": dest_id, **extra})
            self.assertEqual(resp.status_code, 400, extra)
            self.assertIn("not both", resp.get_json()["description"])
        self.assertEqual(self.dialled, [])

    def test_a_blank_destination_alongside_a_room_is_not_a_contradiction(self):
        # The dropdown leaves the VMR box in the form; an empty string from
        # a hidden field is nobody saying anything, exactly as it is on a
        # series body.
        dest_id = self._register()
        resp = self.post({"devices": ["Room A"], "destination": "  ",
                          "external_destination_id": dest_id})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(self.dialled[0][1], ZOOM)

    def test_bodies_written_before_the_registry_are_untouched(self):
        # An absent or empty id must not turn a perfectly good raw
        # destination into "you asked for two things".
        for body in ({"devices": ["Room A"], "destination": "12345"},
                     {"devices": ["Room A"], "destination": "12345",
                      "external_destination_id": None},
                     {"devices": ["Room A"], "destination": "12345",
                      "external_destination_id": ""}):
            self.dialled.clear()
            resp = self.post(body)
            self.assertEqual(resp.status_code, 202, body)
            self.assertEqual(self.dialled[0], (["Room A"], "12345", KIND_VMR))

    def test_the_panel_offers_the_saved_room_dropdown(self):
        page = self.client.get("/").data
        self.assertIn(b"connect-room", page)

    def test_connecting_still_needs_the_token(self):
        resp = self.post({"devices": ["Room A"], "zoom": {"meeting_id": MEETING}},
                         token="wrong")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.dialled, [])

    def test_the_panel_offers_the_zoom_fields(self):
        page = self.client.get("/").data
        self.assertIn(b"zoom-meeting", page)
        self.assertIn(b"zoom-hostkey", page)


class SessionsPrivacyTests(unittest.TestCase):
    """Authenticated call detail includes the raw destination, and since
    #291 so does the display label: the passcode and host key are shown in
    full wherever the destination appears, because an operator cannot tell a
    mistyped invite from a dead codec without seeing them."""

    def setUp(self):
        # Pin the orchestrator's clock so destination assertions cannot
        # accidentally match digits in real timestamp microseconds.
        patcher = mock.patch("sentinel.orchestrator.datetime")
        patcher.start().now.return_value = datetime(2026, 1, 15, 9, 0, 0)
        self.addCleanup(patcher.stop)
        self.db = DB(Path(":memory:"))
        self.codec = FakeCodec()
        for name in ("Room A", "Room B"):
            self.codec.set(name)
        sleep_fn, monotonic_fn = fast_clock()
        self.service = make_service(make_config(sip=True, auto_answer=True), self.db)
        self.service.orchestrator = Orchestrator(
            make_config(sip=True, auto_answer=True), self.codec, self.db,
            self.service.log, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)
        self.client = authenticated_client(create_app(self.service), TOKEN)

    def tearDown(self):
        self.db.close()

    def _dial_zoom(self):
        return self.service.orchestrator.connect_now(
            ["Room A"], f"{MEETING}.4321..987654@zoomcrc.com",
            background=False)

    def test_authenticated_session_read_gets_raw_destination(self):
        self._dial_zoom()
        session = self.client.get("/api/sessions").get_json()["sessions"][0]
        self.assertIn("4321", session["destination"])
        self.assertIn("987654", session["destination"])

    def test_the_display_label_carries_the_whole_dialled_string(self):
        self._dial_zoom()
        session = self.client.get("/api/sessions").get_json()["sessions"][0]
        self.assertEqual(session["destination_label"],
                         f"Zoom meeting {MEETING}.4321..987654")

    def test_authenticated_occurrence_detail_returns_the_raw_destination(self):
        sid = self.db.schedule.insert_series(
            "Zoom Class", f"{MEETING}.4321..987654@zoomcrc.com", "09:00", "10:00", "0,1,2,3,4",
            "2026-01-01", "2026-12-31", json.dumps(["Room A"]))
        self.db.schedule.add_occurrence(sid, "2026-01-15")
        occ_id = self.db.schedule.get_occurrences("2026-01-15", "2026-01-15")[0]["occurrence_id"]
        self.service.orchestrator.connect_now(
            ["Room A"], f"{MEETING}.4321..987654@zoomcrc.com",
            occurrence_id=occ_id, background=False)

        detail = self.client.get(
            f"/api/schedule/occurrences/{occ_id}").get_json()
        self.assertIn("4321", detail["session"]["destination"])
        self.assertIn("987654", detail["session"]["destination"])
        self.assertEqual(detail["session"]["destination_label"],
                         f"Zoom meeting {MEETING}.4321..987654")


class FailedSessionPruningTests(unittest.TestCase):
    """#55: _set_session_state prunes _sessions only on SESSION_DISCONNECTED.
    A session every leg of which failed to dial never reaches that state, so
    it is retained forever in a service that runs for a term."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.codec = FakeCodec()
        for name in ("Room A", "Room B"):
            self.codec.set(name, dial_ok=False)
        sleep_fn, monotonic_fn = fast_clock()
        self.orch = Orchestrator(make_config(sip=True, auto_answer=True),
                                 self.codec, self.db,
                                 lambda m: None, sleep_fn=sleep_fn,
                                 monotonic_fn=monotonic_fn)

    def tearDown(self):
        self.db.close()

    def test_sessions_that_failed_outright_do_not_accumulate(self):
        for _ in range(3):
            self.orch.connect_now(["Room A", "Room B"], "12345@example.org",
                                  background=False)
        self.assertEqual(self.orch.sessions(), [])


if __name__ == "__main__":
    unittest.main()
