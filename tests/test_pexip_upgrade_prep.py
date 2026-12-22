"""2.17.0: changes that keep Sentinel working across Pexip upgrades.

The dial body states `streaming`; a create keeps the new VMR's id; a PIN is
cleared with ""; status filters are re-applied client-side; a reworded
disconnect refusal is checked against the node; VMR sync refuses a listing
that lost every room; a retired room without a stored id is found by alias;
and the smoke check reads the node against the committed 30.1 baseline.
"""

import copy
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

import sentinel.http as http_module
from fixtures import WebTestCase
from helpers import TEST_API_TOKEN, FakePexipConfig
from sentinel import pexip_smoke
from sentinel.config import PexipConfig
from sentinel.constants import SERVICE_EVENT_DEVICE
from sentinel.db import DB
from sentinel.materialize import Materializer, is_managed_tag
from sentinel.mcp_adapter import APIError, MCPServer
from sentinel.pexip import (PexipClient, PexipError, PexipUnreachable,
                            dial_body, dial_participant_id)
from sentinel.pexip_schema_baseline import SCHEMAS
from sentinel.schedule_apply import delete_retired_room
from test_mcp_adapter import FakeAPI
from test_pexip import StubPexip


class DialBodyTests(unittest.TestCase):
    def test_streaming_is_always_sent_as_false(self):
        client = StubPexip([{"data": {"participant_id": "p1"}}],
                           system_location="Local")
        client.dial_out("60001", "room@example.org", role="chair")
        body = client.calls[0][3]
        self.assertIs(body["streaming"], False)
        self.assertEqual(body["routing"], "routing_rule")

    def test_the_body_fits_the_30_1_schema(self):
        # Checked against the 30.1 baseline schema: every field
        # we send exists, and the only required fields are the two we
        # always send. `streaming` is non-nullable but defaults to False,
        # which is why omitting it has always worked on 30.1.
        fields = SCHEMAS["command/v1/participant/dial"]["fields"]
        body = dial_body("60001", "x@y", role="chair",
                         remote_display_name="n", system_location="Local")
        self.assertLessEqual(set(body), set(fields))
        self.assertEqual(fields["streaming"],
                         {"type": "boolean", "nullable": False,
                          "blank": False, "default": False})
        compact = {"fields": fields, "filtering": []}
        self.assertEqual(pexip_smoke.required_fields(compact),
                         ["conference_alias", "destination"])

    def test_a_release_without_the_default_would_require_streaming(self):
        schema = copy.deepcopy(SCHEMAS["command/v1/participant/dial"])
        schema["fields"]["streaming"].pop("default")
        self.assertIn("streaming", pexip_smoke.required_fields(schema))

    def test_participant_id_from_either_response_shape(self):
        self.assertEqual(dial_participant_id(
            {"data": {"participant_id": "a"}}), "a")
        self.assertEqual(dial_participant_id(
            {"data": {"participant_ids": ["b", "c"]}}), "b")
        for payload in ({}, {"data": {}}, {"data": []}, None,
                        {"data": {"participant_ids": []}}):
            self.assertIsNone(dial_participant_id(payload))
        client = StubPexip([{"status": "success",
                             "data": {"participant_ids": ["z"]}}])
        self.assertEqual(client.dial_out("60001", "x@y"), "z")


class CreateConferenceIdTests(unittest.TestCase):
    PATH = "/api/admin/configuration/v1/conference/"

    def test_id_from_a_relative_location(self):
        client = StubPexip([({}, {"Location": self.PATH + "41/"})])
        self.assertEqual(client.create_conference("A", ["60001"])["id"], 41)
        self.assertEqual(len(client.calls), 1)

    def test_id_from_an_absolute_location(self):
        client = StubPexip([({}, {"Location":
                                  "https://pexman.example" + self.PATH + "7/"})])
        self.assertEqual(client.create_conference("A", ["60001"])["id"], 7)

    def test_a_body_id_wins_and_needs_no_header(self):
        client = StubPexip([({"id": 3}, {})])
        self.assertEqual(client.create_conference("A", ["60001"])["id"], 3)

    def test_no_location_falls_back_to_the_name(self):
        client = StubPexip([
            ({}, {}),
            {"meta": {}, "objects": [{"id": 9, "name": "a"},
                                     {"id": 12, "name": "A"}]},
        ])
        # Exact (casefolded) name; the first match wins.
        self.assertEqual(client.create_conference("A", ["60001"])["id"], 9)
        self.assertEqual(client.calls[1][1:3], (self.PATH, {"name": "A"}))

    def test_a_foreign_location_is_ignored(self):
        client = StubPexip([
            ({}, {"Location": "/api/admin/configuration/v1/device/5/"}),
            {"meta": {}, "objects": []},
        ])
        self.assertNotIn("id", client.create_conference("A", ["60001"]))

    def test_a_failed_lookup_never_fails_the_create(self):
        client = StubPexip([({}, {}), PexipError("GET -> HTTP 503")])
        self.assertEqual(client.create_conference("A", ["60001"]), {})

    def test_the_real_transport_passes_location_through(self):
        class Response:
            status = 201
            headers = {"Location": CreateConferenceIdTests.PATH + "88/"}

            def read(self, size=-1):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        original = http_module.urlopen
        http_module.urlopen = lambda *a, **kw: Response()
        self.addCleanup(setattr, http_module, "urlopen", original)
        client = PexipClient(PexipConfig(address="https://pexip.example",
                                         username="u", password="p"))
        self.assertEqual(client.create_conference("A", ["60001"]),
                         {"id": 88})


class ClientSideFilterTests(unittest.TestCase):
    def test_participants_of_another_conference_are_dropped(self):
        # A node that ignored the filter would return every leg.
        client = StubPexip([
            {"objects": [{"name": "Spanish", "aliases": [{"alias": "60001"}]}]},
            {"meta": {}, "objects": [
                {"id": "a", "conference": "Spanish"},
                {"id": "b", "conference": "Algebra"},
                {"id": "c"},          # no field: cannot prove otherwise
            ]},
        ])
        ids = [p["id"] for p in client.participants("60001")]
        self.assertEqual(ids, ["a", "c"])

    def test_live_conference_matches_the_name(self):
        client = StubPexip([
            {"objects": []},
            {"meta": {}, "objects": [{"id": 1, "name": "Other"},
                                     {"id": 2, "name": "dl-test"}]},
        ])
        self.assertEqual(client.live_conference("dl-test")["id"], 2)

    def test_layouts_are_read_from_valid_choices(self):
        client = StubPexip([{"fields": {"host_view": {
            "valid_choices": ["one_main_zero_pips", "brand_new_layout"]}}}])
        values = [v for v, _ in client.get_layout_options()]
        self.assertEqual(values, ["one_main_zero_pips", "brand_new_layout"])


class DisconnectWordingTests(unittest.TestCase):
    REWORDED = PexipError("POST /api/admin/command/v1/participant/disconnect/"
                          " -> HTTP 400 {\"error\": \"No such participant\"}")

    def test_a_reworded_refusal_for_a_gone_leg_is_false(self):
        client = StubPexip([self.REWORDED, PexipError("GET -> HTTP 404")])
        self.assertFalse(client.disconnect_participant("p1"))

    def test_a_reworded_refusal_for_a_live_leg_raises(self):
        client = StubPexip([self.REWORDED, {"id": "p1"}])
        with self.assertRaises(PexipError):
            client.disconnect_participant("p1")

    def test_cannot_tell_raises_the_refusal(self):
        client = StubPexip([self.REWORDED, PexipError("GET -> HTTP 503")])
        with self.assertRaises(PexipError):
            client.disconnect_participant("p1")

    def test_a_server_error_is_never_second_guessed(self):
        client = StubPexip([PexipError("POST … -> HTTP 503")])
        with self.assertRaises(PexipError):
            client.disconnect_participant("p1")
        self.assertEqual(len(client.calls), 1)


class VmrListingGuardTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.log = []
        for n in range(3):
            vid = self.db.schedule.insert_vmr(f"Class {n}", f"6000{n}")
            self.db.schedule.set_vmr_provision_state(vid, "created",
                                                     conference_id=10 + n)

    def sync(self, conferences):
        pexip = FakePexipConfig(conferences=conferences)
        alerts = []
        result = Materializer(self.db, log_fn=self.log.append).sync_vmrs(
            pexip, alert_fn=lambda t, m: alerts.append(t))
        return pexip, alerts, result

    def test_a_listing_with_none_of_our_rooms_recreates_nothing(self):
        pexip, alerts, result = self.sync(
            [{"id": 99, "name": "Hand-built", "aliases": [{"alias": "70000"}]}])
        self.assertEqual(pexip.created, [])
        self.assertIsNone(result)               # readiness: unknown
        self.assertEqual(alerts, ["VMR Reconciliation Skipped"])
        kinds = [e[1] for e in self.db.fleet.device_events(SERVICE_EVENT_DEVICE)]
        self.assertIn("vmr_reconciliation_failed", kinds)

    def test_an_empty_listing_is_also_refused(self):
        pexip, alerts, _ = self.sync([])
        self.assertEqual(pexip.created, [])

    def test_one_real_deletion_is_still_repaired(self):
        pexip, alerts, _ = self.sync([
            {"id": 10, "name": "Class 0", "aliases": [{"alias": "60000"}]},
            {"id": 11, "name": "Class 1", "aliases": [{"alias": "60001"}]},
        ])
        self.assertEqual(pexip.created, [("Class 2", ["60002"])])
        self.assertIn("Managed VMR Missing", alerts)

    def test_below_the_threshold_the_old_behaviour_stands(self):
        self.db.schedule.retire_vmr(self.db.schedule.list_vmrs()[0]["id"])
        pexip, alerts, _ = self.sync([])
        self.assertEqual(len(pexip.created), 2)


class RetiredRoomLookupTests(unittest.TestCase):
    class Client:
        def __init__(self, conf=None, error=None):
            self.conf, self.error, self.deleted = conf, error, []

        def conference_for_alias(self, alias):
            if self.error:
                raise self.error
            return self.conf

        def delete_conference(self, conf_id):
            self.deleted.append(conf_id)

    VMR = {"alias": "60004", "managed_by_sentinel": 1,
           "pexip_conference_id": None}

    def test_an_owned_room_without_a_stored_id_is_deleted(self):
        for tag in ("dl-sentinel", "dl-sentinel:4"):
            client = self.Client({"id": 31, "tag": tag})
            self.assertIsNone(delete_retired_room(client, dict(self.VMR)))
            self.assertEqual(client.deleted, [31])

    def test_a_room_tagged_by_someone_else_is_left(self):
        for tag in ("", "hand-built", "dl-sentinel-smoke"):
            client = self.Client({"id": 31, "tag": tag})
            note = delete_retired_room(client, dict(self.VMR))
            self.assertIn("no record", note)
            self.assertEqual(client.deleted, [])

    def test_an_unreadable_node_deletes_nothing(self):
        client = self.Client(error=PexipError("GET -> HTTP 503"))
        self.assertIn("no record", delete_retired_room(client, dict(self.VMR)))
        self.assertEqual(client.deleted, [])

    def test_the_managed_tag_test(self):
        self.assertTrue(is_managed_tag("dl-sentinel"))
        self.assertTrue(is_managed_tag("dl-sentinel:12"))
        for tag in (None, "", "dl-sentinel-smoke", "dl-sentinelx", "x"):
            self.assertFalse(is_managed_tag(tag))

    def test_conference_for_alias_matches_exactly(self):
        client = StubPexip([{"meta": {}, "objects": [
            {"id": 1, "aliases": [{"alias": "600041"}]},
            {"id": 2, "aliases": [{"alias": "60004"},
                                  {"alias": "60004@example.org"}]},
        ]}])
        self.assertEqual(client.conference_for_alias("60004")["id"], 2)
        self.assertIsNone(StubPexip([]).conference_for_alias(""))


def _published(resource, schemas=SCHEMAS):
    """A schema as the node publishes it, rebuilt from the baseline."""
    compact = schemas[resource]
    return {"fields": copy.deepcopy(compact["fields"]),
            "filtering": {k: 1 for k in compact["filtering"]}}


class FakeNode:
    """Everything the smoke check calls, answering like the 30.1 node."""

    def __init__(self, schemas=None, conferences=None):
        self.schemas = copy.deepcopy(schemas or SCHEMAS)
        self.conferences = conferences if conferences is not None else [
            {"id": n, "name": f"Class {n}", "tag": "dl-sentinel",
             "aliases": [{"alias": f"6000{n}"}]} for n in range(7)]
        self.versions_error = None
        self.create_id = True
        self.dial_answers = True
        self.created, self.deleted, self.updates, self.dials = [], [], [], []
        self.disconnected = []
        self.temp = {}

    def node_versions(self):
        if self.versions_error:
            raise self.versions_error
        return {"management": [{"name": "pexman", "version": "42.1"}],
                "workers": [{"name": "conf1", "version": "42.1"}]}

    def get_schema(self, resource):
        return _published(resource, self.schemas)

    def _all(self):
        return self.conferences + list(self.temp.values())

    def get_conferences(self):
        return self._all()

    def _list(self, path, params=None, max_results=None):
        return self._all()

    def participants_all(self, limit=100):
        return [{f: "x" for f in pexip_smoke.RELIED_FIELDS[
            "status/v1/participant"]}]

    def live_registered_aliases(self):
        return {"room1@example.org"}

    def get_registrations(self):
        return [{"alias": "room1@example.org", "node": "10.0.0.5"}]

    def get_system_locations(self):
        return [{"id": 1, "name": "Local"}]

    def get_routing_rules(self):
        return [{"name": "out", "enable": True, "match_outgoing_calls": True}]

    def participant_history(self, limit=500, **filters):
        return [{}]

    def create_conference(self, name, aliases, pin=None, host_view=None,
                          guest_view=None, tag=None):
        self.created.append((name, aliases, tag))
        self.temp[aliases[0]] = {"id": 500, "name": name, "pin": "",
                                 "tag": tag,
                                 "aliases": [{"alias": aliases[0]}]}
        return {"id": 500} if self.create_id else {}

    def conference_for_alias(self, alias):
        return self.temp.get(alias)

    def update_conference(self, conf_id, **fields):
        self.updates.append(fields)
        for conf in self.temp.values():
            if "pin" in fields:
                conf["pin"] = fields["pin"] or ""

    def delete_conference(self, conf_id):
        self.deleted.append(conf_id)
        self.temp.clear()

    def dial_out(self, alias, destination, role="guest",
                 remote_display_name=None):
        self.dials.append((alias, destination, role))
        return "leg-1"

    def get_participant(self, pid):
        return {"id": pid, "connect_time": "now" if self.dial_answers
                else None}

    def participants(self, alias):
        return []

    def disconnect_participant(self, pid):
        self.disconnected.append(pid)
        return True


def _config():
    return types.SimpleNamespace(
        pexip=types.SimpleNamespace(address="https://pexman.example",
                                    system_location="Local",
                                    default_host_view="",
                                    default_guest_view=""),
        devices=[types.SimpleNamespace(sip_uri="room1@example.org")])


class SmokeCheckTests(unittest.TestCase):
    def run_check(self, node, db=None, **kw):
        ticks = iter(range(0, 10_000))
        check = pexip_smoke.SmokeCheck(node, _config(), db=db,
                                       sleep_fn=lambda s: None,
                                       clock=lambda: next(ticks))
        return check.run(**kw)

    def status(self, result, name):
        return next(r for r in result["checks"] if r["check"] == name)

    def test_the_30_1_baseline_passes_and_writes_nothing(self):
        node = FakeNode()
        result = self.run_check(node)
        self.assertEqual(result["verdict"], "pass",
                         [r for r in result["checks"] if r["status"] != "pass"])
        self.assertEqual(self.status(result, "write_test")["status"], "skip")
        self.assertEqual(node.created, [])
        self.assertEqual(set(result["schema_snapshot"]), set(SCHEMAS))
        self.assertEqual(result["schema_snapshot"], SCHEMAS)

    def test_a_removed_relied_on_field_fails(self):
        schemas = copy.deepcopy(SCHEMAS)
        del schemas["status/v1/participant"]["fields"]["connect_time"]
        result = self.run_check(FakeNode(schemas))
        row = self.status(result, "schemas")
        self.assertEqual(row["status"], "fail")
        self.assertIn("connect_time", row["detail"])
        self.assertEqual(result["verdict"], "fail")

    def test_a_new_required_dial_field_fails(self):
        schemas = copy.deepcopy(SCHEMAS)
        schemas["command/v1/participant/dial"]["fields"]["purpose"] = {
            "type": "string", "nullable": False, "blank": False}
        row = self.status(self.run_check(FakeNode(schemas)), "dial_request")
        self.assertEqual(row["status"], "fail")
        self.assertIn("purpose", row["detail"])

    def test_streaming_losing_its_default_still_passes_because_we_send_it(self):
        schemas = copy.deepcopy(SCHEMAS)
        schemas["command/v1/participant/dial"]["fields"]["streaming"].pop(
            "default")
        row = self.status(self.run_check(FakeNode(schemas)), "dial_request")
        self.assertEqual(row["status"], "pass")
        self.assertIn("streaming", row["data"]["required"])

    def test_a_dropped_filter_fails(self):
        schemas = copy.deepcopy(SCHEMAS)
        schemas["status/v1/participant"]["filtering"].remove("conference")
        row = self.status(self.run_check(FakeNode(schemas)), "filters")
        self.assertEqual(row["status"], "fail")

    def test_pin_no_longer_blankable_fails(self):
        schemas = copy.deepcopy(SCHEMAS)
        schemas["configuration/v1/conference"]["fields"]["pin"]["blank"] = False
        row = self.status(self.run_check(FakeNode(schemas)),
                          "conference_writes")
        self.assertEqual(row["status"], "fail")

    def test_a_relied_on_field_change_warns_with_the_diff(self):
        schemas = copy.deepcopy(SCHEMAS)
        schemas["status/v1/participant"]["fields"]["connect_time"]["type"] = \
            "string"
        row = self.status(self.run_check(FakeNode(schemas)), "schemas")
        self.assertEqual(row["status"], "warn")
        self.assertEqual(row["data"]["diffs"]["status/v1/participant"]
                         ["changed"]["connect_time"]["type"],
                         ["datetime", "string"])

    def test_a_refused_login_stops_after_one_row(self):
        node = FakeNode()
        node.versions_error = PexipError(
            "GET /api/admin/status/v1/management_vm/ -> HTTP 401")
        result = self.run_check(node)
        self.assertEqual(result["stopped"], "authentication refused")
        self.assertEqual(len(result["checks"]), 1)

    def test_an_unreachable_node_stops_after_one_row(self):
        node = FakeNode()
        node.versions_error = PexipUnreachable("GET /x -> <urlopen error timed out>")
        result = self.run_check(node)
        self.assertEqual(result["stopped"], "Management Node unreachable")

    def test_a_refused_list_shape_fails_one_check_and_the_pass_continues(self):
        # 42.1 changing a list's shape must read as that, not as no node.
        for why in ("invalid list response", "invalid pagination metadata",
                    "repeated pagination page; listing incomplete", "non-JSON response"):
            with self.subTest(why):
                node = FakeNode()
                node.versions_error = PexipError(
                    f"GET /api/admin/status/v1/management_vm/ -> {why}")
                result = self.run_check(node)
                self.assertNotIn("stopped", result)
                row = self.status(result, "versions")
                self.assertEqual(row["status"], "fail")
                self.assertIn(why, row["detail"])
                self.assertEqual(self.status(result, "schemas")["status"], "pass")

    def test_the_client_raises_unreachable_only_for_transport_failures(self):
        cfg = PexipConfig(address="https://pexip.example", username="u", password="p")
        for error, unreachable in ((URLError("timed out"), True),
                                   (ConnectionRefusedError(61, "refused"), True),
                                   (http_module.ResponseTooLarge("too big"), False)):
            with self.subTest(error=error), \
                    mock.patch("sentinel.pexip.call", side_effect=error):
                client = PexipClient(cfg, sleep_fn=lambda s: None)
                with self.assertRaises(PexipError) as caught:
                    client.get_schema("status/v1/participant")
                self.assertIs(isinstance(caught.exception, PexipUnreachable), unreachable)

    def test_a_moved_resource_does_not_stop_the_pass(self):
        node = FakeNode()
        node.versions_error = PexipError("GET /x -> HTTP 404")
        result = self.run_check(node)
        self.assertNotIn("stopped", result)
        self.assertGreater(len(result["checks"]), 5)

    def test_write_test_round_trip(self):
        node = FakeNode()
        result = self.run_check(node, write=True)
        row = self.status(result, "write_test")
        self.assertEqual(row["status"], "pass", row)
        name, aliases, tag = node.created[0]
        self.assertTrue(aliases[0].startswith("dl-sentinel-smoke-"))
        self.assertEqual(tag, "dl-sentinel-smoke")
        self.assertFalse(is_managed_tag(tag))
        self.assertEqual(node.updates, [{"pin": "4826"}, {"pin": None}])
        self.assertEqual(node.deleted, [500])
        self.assertEqual(node.dials, [])

    def test_a_create_without_an_id_fails_the_write_test(self):
        node = FakeNode()
        node.create_id = False
        row = self.status(self.run_check(node, write=True), "write_test")
        self.assertEqual(row["status"], "fail")
        self.assertEqual(node.deleted, [500])

    def test_dial_test_connects_and_hangs_up(self):
        node = FakeNode()
        result = self.run_check(node, write=True,
                                dial_destination="ian@example.org")
        row = self.status(result, "write_test")
        self.assertEqual(row["status"], "pass", row)
        self.assertEqual(node.dials[0][1:], ("ian@example.org", "guest"))
        self.assertTrue(node.dials[0][0].startswith("dl-sentinel-smoke-"))
        self.assertEqual(node.disconnected, ["leg-1"])

    def test_an_unanswered_dial_warns(self):
        node = FakeNode()
        node.dial_answers = False
        row = self.status(self.run_check(node, write=True,
                                         dial_destination="x@y"),
                          "write_test")
        self.assertEqual(row["status"], "warn")
        self.assertEqual(node.disconnected, ["leg-1"])

    def test_a_failure_mid_test_still_deletes_the_temporary_vmr(self):
        node = FakeNode()
        node.update_conference = mock.Mock(side_effect=PexipError("HTTP 400"))
        result = self.run_check(node, write=True)
        self.assertEqual(self.status(result, "write_test")["status"], "fail")
        self.assertEqual(node.deleted, [500])

    def test_managed_vmrs_are_found_and_ids_compared(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        ok = db.schedule.insert_vmr("Class 1", "60001")
        db.schedule.set_vmr_provision_state(ok, "created", conference_id=1)
        blank = db.schedule.insert_vmr("Class 2", "60002")
        db.schedule.set_vmr_provision_state(blank, "created")
        row = self.status(self.run_check(FakeNode(), db=db), "managed_vmrs")
        self.assertEqual(row["status"], "warn")
        self.assertEqual(row["data"]["without_id"], ["60002"])
        gone = db.schedule.insert_vmr("Class 9", "60009")
        db.schedule.set_vmr_provision_state(gone, "created", conference_id=9)
        row = self.status(self.run_check(FakeNode(), db=db), "managed_vmrs")
        self.assertEqual(row["status"], "fail")
        self.assertEqual(row["data"]["missing"], ["60009"])

    def test_an_unoffered_layout_in_use_fails(self):
        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        db.schedule.insert_vmr("Class 1", "60001",
                               host_view="retired_layout")
        row = self.status(self.run_check(FakeNode(), db=db),
                          "conference_writes")
        self.assertEqual(row["status"], "fail")
        self.assertIn("retired_layout", row["detail"])

    def test_a_missing_system_location_fails(self):
        node = FakeNode()
        node.get_system_locations = lambda: [{"name": "Elsewhere"}]
        row = self.status(self.run_check(node), "system_location")
        self.assertEqual(row["status"], "fail")

    def test_rooms_registered_elsewhere_are_reported_not_failed(self):
        node = FakeNode()
        node.get_registrations = lambda: [
            {"alias": "room1@example.org"}, {"alias": "room2@example.org"},
            {"alias": "not-ours@example.org"}]
        config = _config()
        config.devices.append(types.SimpleNamespace(
            sip_uri="sip:Room2@example.org"))
        result = pexip_smoke.SmokeCheck(node, config).run()
        row = self.status(result, "registrations")
        self.assertEqual(row["status"], "pass")
        self.assertEqual(row["data"]["rooms_registered_on_configured_nodes"], 1)
        self.assertEqual(row["data"]["rooms_registered_only_elsewhere"],
                         ["room2@example.org"])

    def test_no_live_registrations_fails(self):
        node = FakeNode()
        node.live_registered_aliases = lambda: set()
        row = self.status(self.run_check(node), "registrations")
        self.assertEqual(row["status"], "fail")


class SmokeCheckWebTests(WebTestCase):
    logged_in = False

    def post(self, path, body):
        return self.client.post(path, json=body, headers={
            "Authorization": f"Bearer {TEST_API_TOKEN}"})

    def test_the_read_only_endpoint_refuses_write(self):
        for body in ({"write": True}, {"dial_destination": "x@y"}):
            response = self.post("/api/agent/pexip/smoke-check", body)
            self.assertEqual(response.status_code, 400, body)

    def test_the_write_endpoint_validates_the_destination(self):
        for body in ({"dial_destination": ""}, {"dial_destination": 5},
                     {"dial_destination": "x" * 251}, {"rooms": []}):
            response = self.post("/api/agent/pexip/smoke-check/write", body)
            self.assertEqual(response.status_code, 400, body)

    def test_jobs_pass_the_mode_through(self):
        started = []

        def fake_start(operation, fn):
            started.append((operation, fn))
            return {"ok": True}, 202

        with mock.patch("sentinel.web.agent._pexip", return_value="client"), \
                mock.patch("sentinel.web.agent._start_agent_job",
                           side_effect=fake_start), \
                mock.patch("sentinel.pexip_smoke.run_smoke_check",
                           return_value={"verdict": "pass"}) as run:
            self.assertEqual(self.post("/api/agent/pexip/smoke-check",
                                       {}).status_code, 202)
            self.assertEqual(self.post(
                "/api/agent/pexip/smoke-check/write",
                {"dial_destination": " ian@example.org "}).status_code, 202)
            for _, fn in started:
                fn()
        self.assertEqual([op for op, _ in started],
                         ["pexip_smoke_check", "pexip_smoke_check"])
        self.assertEqual([(c.kwargs["write"], c.kwargs["dial_destination"])
                          for c in run.call_args_list],
                         [(False, None), (True, "ian@example.org")])


class SmokeCheckMCPTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.server = MCPServer(self.api)

    def test_read_only_by_default(self):
        self.server.call_tool("start_pexip_smoke_check", {})
        self.assertEqual(self.api.calls[-1][:3],
                         ("POST", "/api/agent/pexip/smoke-check", {}))

    def test_write_and_dial(self):
        self.server.call_tool("start_pexip_smoke_check", {"write": True})
        self.assertEqual(self.api.calls[-1][:3],
                         ("POST", "/api/agent/pexip/smoke-check/write", {}))
        self.server.call_tool("start_pexip_smoke_check",
                              {"write": True, "dial_destination": "x@y"})
        self.assertEqual(self.api.calls[-1][2], {"dial_destination": "x@y"})

    def test_a_dial_needs_write(self):
        with self.assertRaises(APIError):
            self.server.call_tool("start_pexip_smoke_check",
                                  {"dial_destination": "x@y"})
        with self.assertRaises(APIError):
            self.server.call_tool("start_pexip_smoke_check", {"write": "yes"})
        self.assertEqual(self.api.calls, [])


class SmokeBaselineShapeTests(unittest.TestCase):
    def test_every_relied_on_resource_has_a_baseline(self):
        for resource in list(pexip_smoke.RELIED_FIELDS) + list(
                pexip_smoke.FILTERS):
            self.assertIn(resource, SCHEMAS)

    def test_the_baseline_carries_what_the_code_relies_on(self):
        for resource, fields in pexip_smoke.RELIED_FIELDS.items():
            missing = [f for f in fields if f not in SCHEMAS[resource]["fields"]]
            self.assertEqual(missing, [], resource)

    def test_compact_round_trips(self):
        for resource in SCHEMAS:
            self.assertEqual(pexip_smoke.compact_schema(_published(resource)),
                             SCHEMAS[resource])

    def test_a_datetime_default_is_stable_but_still_a_default(self):
        schema = {"fields": {"creation_time": {
            "type": "datetime", "nullable": False, "blank": False,
            "default": "2026-12-14T16:06:25.042211"}}}
        compact = pexip_smoke.compact_schema(schema)
        self.assertEqual(compact["fields"]["creation_time"]["default"], "now")
        self.assertEqual(pexip_smoke.required_fields(compact), [])

    def test_a_conference_create_needs_only_a_name_on_30_1(self):
        self.assertEqual(pexip_smoke.required_fields(
            SCHEMAS["configuration/v1/conference"]), ["name"])

    def test_diff_reports_each_kind_of_change(self):
        old = {"fields": {"a": {"type": "string"}, "b": {"type": "string"}},
               "filtering": ["a"]}
        new = {"fields": {"a": {"type": "integer"}, "c": {"type": "string"}},
               "filtering": ["c"]}
        self.assertEqual(pexip_smoke.diff_schema(old, new), {
            "removed": ["b"], "added": ["c"],
            "changed": {"a": {"type": ["string", "integer"]}},
            "filters_removed": ["a"], "filters_added": ["c"]})


if __name__ == "__main__":
    unittest.main()
