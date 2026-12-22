"""The external-destination REST surface and its MCP tools (#291, spec
§3 / §7 / §9 item 6).

Four things are load-bearing here and each has its own class below:

* **The registry endpoints** — list, paste-parse, create, delete — and the
  delete refusal, which is the referential integrity spec §2 deliberately
  left out of the schema.
* **The series endpoint's exclusive-or**: `vmr_alias` or
  `external_destination_id`, never both and never neither.
* **The conflict check.** An external series has to hand its own
  destination keys to `check_conflict` or spec §6's exclusivity decision is
  unimplemented at the only surface that creates a series — and the blank
  alias a direct class stores would make every such class collide with
  every other one.
* **Back-compatibility.** Every body and every MCP call that worked before
  #291 still produces exactly the VMR class it always did.
"""

import unittest
from datetime import datetime, timedelta

from sentinel.constants import CLASS_VMR_ALIAS_BASE
from sentinel.destinations import (KIND_EXTERNAL, KIND_VMR, MODE_BRIDGED,
                                   MODE_DIRECT)
from sentinel.mcp_adapter import (APIError, MCPServer, SERIES_PROPERTIES,
                                  SERIES_REQUIRED, TOOL_SPECS)

from fixtures import IP_C, ROOM_C, SCHOOL_C, SIP_C, WebTestCase, default_rooms, room

TOKEN = "sekrit"

# The four shapes the builder emits, as OAKMERE actually sends them.
ZOOM_PLAIN = "12345678901@zoomcrc.com"
ZOOM_PASSCODE = "12345678901.4321@zoomcrc.com"
ZOOM_HOST_KEY = "12345678901...987654@zoomcrc.com"
ZOOM_BOTH = "12345678901.4321..987654@zoomcrc.com"


def _dates(offset_days=0, span_days=30):
    start = datetime.now() + timedelta(days=offset_days)
    return (start.strftime("%Y-%m-%d"),
            (start + timedelta(days=span_days)).strftime("%Y-%m-%d"))


class ExternalDestinationApiTestCase(WebTestCase):
    csrf_token = TOKEN

    def devices(self):
        return default_rooms(sip=True) + [
            room(ROOM_C, IP_C, SCHOOL_C, sip_uri=SIP_C)]

    def setUp(self):
        super().setUp()
        self.start_date, self.end_date = _dates()

    def post(self, path, body):
        return self.client.post(path, json=body,
                                headers={"X-CSRF-Token": TOKEN})

    def delete(self, path):
        return self.client.delete(path, headers={"X-CSRF-Token": TOKEN})

    def register(self, name="OAKMERE SOC 150A", destination=ZOOM_BOTH):
        response = self.post("/api/external-destinations",
                             {"name": name, "destination": destination})
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["id"]

    def series_payload(self, **overrides):
        body = {
            "name": "OAKMERE Sociology 101",
            "start_time": "09:00",
            "end_time": "10:00",
            "days_of_week": "0,1,2,3,4",
            "start_date": self.start_date,
            "end_date": self.end_date,
            "participants": ["Room A"],
        }
        body.update(overrides)
        return body

    def post_series(self, **overrides):
        return self.post("/api/schedule/series",
                         self.series_payload(**overrides))


class RegistryEndpointTests(ExternalDestinationApiTestCase):
    def test_an_empty_registry_lists_as_an_empty_array(self):
        response = self.client.get("/api/external-destinations")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"external_destinations": []})

    def test_a_pasted_address_is_stored_and_listed_in_full(self):
        self.register()
        row = self.client.get(
            "/api/external-destinations").get_json()["external_destinations"][0]
        self.assertEqual(row["name"], "OAKMERE SOC 150A")
        self.assertEqual(row["destination"], ZOOM_BOTH)
        self.assertEqual(row["kind"], KIND_EXTERNAL)
        self.assertEqual(row["series"], 0)
        # Spec §3: the passcode and host key are shown, not truncated:
        # they are the parts that are ever wrong.
        self.assertIn("4321", row["destination_label"])
        self.assertIn("987654", row["destination_label"])

    def test_the_confirmed_parts_can_be_posted_instead_of_the_string(self):
        response = self.post("/api/external-destinations", {
            "name": "OAKMERE BIO 120",
            "zoom": {"meeting_id": "123 4567 8901", "passcode": "4321",
                     "host_key": "987654"}})
        self.assertEqual(response.status_code, 201)
        row = self.service.db.schedule.get_external_destination(
            response.get_json()["id"])
        self.assertEqual(row["destination"], ZOOM_BOTH)

    def test_a_paste_is_normalized_to_the_form_the_builder_emits(self):
        """Otherwise the same meeting entered two ways is two rows nothing
        can tell apart."""
        dest_id = self.register(destination="  SIP:12345678901.4321..987654"
                                            "@ZoomCRC.com:5060  ")
        self.assertEqual(
            self.service.db.schedule.get_external_destination(dest_id)["destination"],
            ZOOM_BOTH)

    def test_every_zoom_shape_registers(self):
        for index, shape in enumerate(
                (ZOOM_PLAIN, ZOOM_PASSCODE, ZOOM_HOST_KEY, ZOOM_BOTH)):
            dest_id = self.register(name=f"Room {index}", destination=shape)
            self.assertEqual(
                self.service.db.schedule.get_external_destination(
                    dest_id)["destination"], shape)

    def test_a_mistyped_zoom_address_is_a_400_in_the_parsers_own_words(self):
        response = self.post("/api/external-destinations",
                             {"name": "Typo", "destination":
                              "12345678901.4321.987654@zoomcrc.com"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("host key", response.get_json()["description"].lower())

    def test_a_short_meeting_id_is_refused_by_zooms_own_rules(self):
        response = self.post("/api/external-destinations",
                             {"name": "Short", "destination":
                              "12345@zoomcrc.com"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Meeting ID", response.get_json()["description"])

    def test_a_regional_crc_survives_the_confirm_step(self):
        """`parse_zoom_crc` accepts `*.zoomcrc.com` and /parse hands the
        domain back, so the confirm block has to carry it — dropping it
        stores a real address that dials the wrong CRC and never
        connects, which is the failure this module exists to prevent."""
        regional = "12345678901.4321..987654@eu01.zoomcrc.com"
        parsed = self.post("/api/external-destinations/parse",
                           {"destination": regional}).get_json()
        self.assertEqual(parsed["domain"], "eu01.zoomcrc.com")
        response = self.post("/api/external-destinations", {
            "name": "OAKMERE EU", "zoom": {
                key: parsed[key] for key in
                ("meeting_id", "passcode", "host_key", "domain")}})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            self.service.db.schedule.get_external_destination(
                response.get_json()["id"])["destination"], regional)

    def test_both_entry_paths_store_one_identical_row(self):
        regional = "12345678901.4321..987654@eu01.zoomcrc.com"
        parsed = self.post("/api/external-destinations/parse",
                           {"destination": regional}).get_json()
        pasted = self.register(name="Pasted", destination=regional)
        confirmed = self.post("/api/external-destinations", {
            "name": "Confirmed", "zoom": {
                key: parsed[key] for key in
                ("meeting_id", "passcode", "host_key", "domain")}})
        self.assertEqual(
            self.service.db.schedule.get_external_destination(pasted)["destination"],
            self.service.db.schedule.get_external_destination(
                confirmed.get_json()["id"])["destination"])

    def test_a_confirm_block_naming_a_host_that_is_not_the_crc_is_400(self):
        response = self.post("/api/external-destinations", {
            "name": "Elsewhere",
            "zoom": {"meeting_id": "12345678901", "domain": "evil.example"}})
        self.assertEqual(response.status_code, 400)
        self.assertIn("zoomcrc.com", response.get_json()["description"])

    def test_a_non_string_domain_is_400_not_a_500(self):
        response = self.post("/api/external-destinations", {
            "name": "Weird",
            "zoom": {"meeting_id": "12345678901", "domain": {"host": "x"}}})
        self.assertEqual(response.status_code, 400)

    def test_a_non_zoom_bridge_is_validated_loosely_and_stored_external(self):
        """Spec §3: the registry is general, and only Zoom gets Zoom's
        rules. classify() says 'no reason to reclassify' for a partner SIP
        bridge; the row is still an external one, because that is what the
        table means."""
        dest_id = self.register(name="Partner bridge",
                                destination="course.1184@partner.edu")
        row = self.service.db.schedule.get_external_destination(dest_id)
        self.assertEqual(row["destination"], "course.1184@partner.edu")
        self.assertEqual(row["kind"], KIND_EXTERNAL)

    def test_a_destination_that_is_not_user_at_host_is_400(self):
        for bad in ("nothing-here", "@partner.edu", "course@",
                    "course 1184@partner.edu", "a\x00b@partner.edu",
                    "course @partner.edu"):
            response = self.post("/api/external-destinations",
                                 {"name": f"Bad {bad!r}", "destination": bad})
            self.assertEqual(response.status_code, 400, bad)

    def test_a_loose_destination_is_stored_in_one_spelling(self):
        """A hand-typed registry row is one of the two paths that produce
        two spellings of one far end, and the bridged-mode duplicate check
        is downstream of this one."""
        dest_id = self.register(name="Partner",
                                destination="sip:Course.1184@Partner.EDU:5060")
        self.assertEqual(
            self.service.db.schedule.get_external_destination(dest_id)["destination"],
            "Course.1184@partner.edu")

    def test_a_missing_name_or_destination_is_400_naming_the_field(self):
        for field in ("name", "destination"):
            body = {"name": "OAKMERE SOC 150A", "destination": ZOOM_BOTH}
            del body[field]
            response = self.post("/api/external-destinations", body)
            self.assertEqual(response.status_code, 400)
            self.assertIn(field, response.get_json()["description"])

    def test_a_bad_zoom_block_is_400_not_a_500(self):
        response = self.post("/api/external-destinations",
                             {"name": "Bad block", "zoom": "12345678901"})
        self.assertEqual(response.status_code, 400)

    def test_a_duplicate_name_is_409_naming_the_room_it_clashes_with(self):
        self.register()
        response = self.post("/api/external-destinations",
                             {"name": "oakmere soc 150a",
                              "destination": ZOOM_PLAIN})
        self.assertEqual(response.status_code, 409)
        self.assertIn("OAKMERE SOC 150A", response.get_json()["description"])

    def test_parse_returns_the_split_for_the_confirm_step(self):
        response = self.post("/api/external-destinations/parse",
                             {"destination": " sip:12345678901.4321..987654"
                                             "@zoomcrc.com "})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "meeting_id": "12345678901", "passcode": "4321",
            "host_key": "987654", "domain": "zoomcrc.com",
            "destination": ZOOM_BOTH})

    def test_parse_reads_the_three_dot_host_key_form(self):
        """The shape people get wrong: read as two fields it silently
        turns a host into a guest."""
        parsed = self.post("/api/external-destinations/parse",
                           {"destination": ZOOM_HOST_KEY}).get_json()
        self.assertEqual(parsed["host_key"], "987654")
        self.assertEqual(parsed["passcode"], "")
        self.assertEqual(parsed["destination"], ZOOM_HOST_KEY)

    def test_parse_writes_nothing(self):
        self.post("/api/external-destinations/parse",
                  {"destination": ZOOM_BOTH})
        self.assertEqual(self.service.db.schedule.list_external_destinations(), {})

    def test_parse_refuses_a_non_zoom_address_in_operator_words(self):
        response = self.post("/api/external-destinations/parse",
                             {"destination": "course@partner.edu"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("zoomcrc.com", response.get_json()["description"])

    def test_parse_of_a_missing_destination_is_400(self):
        response = self.post("/api/external-destinations/parse", {})
        self.assertEqual(response.status_code, 400)

    def test_a_refusal_says_whether_the_paste_was_a_zoom_address(self):
        """The schedule's external-room panel offers to save a refused
        paste as-is only when it was some other bridge: a refused Zoom
        address is a typo that would never connect."""
        for paste, zoom in (("12345678901.4321.987654@zoomcrc.com", True),
                            ("sip:123@EU01.ZoomCRC.com:5061", True),
                            ("course@partner.edu", False),
                            ("not an address", False)):
            with self.subTest(paste=paste):
                response = self.post("/api/external-destinations/parse",
                                     {"destination": paste})
                self.assertEqual(response.status_code, 400)
                body = response.get_json()
                self.assertEqual(body["zoom"], zoom)
                self.assertTrue(body["description"])

    def test_parse_builds_the_address_a_zoom_block_dials(self):
        """Connect Now's preview: the parts, built by the rule /api/connect
        uses, so the browser never spells a Zoom address itself."""
        for parts, dials in (
                ({"meeting_id": "123 4567 8901"}, ZOOM_PLAIN),
                ({"meeting_id": "12345678901", "passcode": "4321"},
                 ZOOM_PASSCODE),
                ({"meeting_id": "12345678901", "host_key": "987654"},
                 ZOOM_HOST_KEY),
                ({"meeting_id": "12345678901", "passcode": "4321",
                  "host_key": "987654"}, ZOOM_BOTH)):
            with self.subTest(parts=parts):
                parsed = self.post("/api/external-destinations/parse",
                                   {"zoom": parts}).get_json()
                self.assertEqual(parsed["destination"], dials)

    def test_a_zoom_block_the_connect_rule_refuses_is_a_400(self):
        for zoom, words in (({"meeting_id": "123"}, "Meeting ID"),
                            ({"meeting_id": "12345678901", "host_key": "12"},
                             "Host key"),
                            ("12345678901", "zoom must be an object")):
            with self.subTest(zoom=zoom):
                response = self.post("/api/external-destinations/parse",
                                     {"zoom": zoom})
                self.assertEqual(response.status_code, 400)
                self.assertIn(words, response.get_json()["description"])
                self.assertTrue(response.get_json()["zoom"])
        self.assertEqual(self.service.db.schedule.list_external_destinations(), {})

    def test_deleting_a_room_nothing_uses_works(self):
        dest_id = self.register()
        self.assertEqual(self.delete(
            f"/api/external-destinations/{dest_id}").status_code, 200)
        self.assertEqual(self.service.db.schedule.list_external_destinations(), {})

    def test_deleting_an_unknown_room_is_404(self):
        self.assertEqual(
            self.delete("/api/external-destinations/9999").status_code, 404)

    def test_delete_is_refused_while_an_active_class_dials_it(self):
        dest_id = self.register()
        self.assertEqual(
            self.post_series(external_destination_id=dest_id).status_code, 201)
        response = self.delete(f"/api/external-destinations/{dest_id}")
        self.assertEqual(response.status_code, 409)
        self.assertIn("OAKMERE Sociology 101",
                      response.get_json()["description"])
        self.assertIn(dest_id, self.service.db.schedule.list_external_destinations())

    def test_the_list_counts_the_active_classes_on_each_room(self):
        dest_id = self.register()
        self.post_series(external_destination_id=dest_id)
        self.post_series(external_destination_id=dest_id, name="Second",
                         start_time="11:00", end_time="12:00")
        rows = self.client.get(
            "/api/external-destinations").get_json()["external_destinations"]
        self.assertEqual(rows[0]["series"], 2)

    def test_a_class_moved_back_to_a_vmr_stops_holding_the_room(self):
        """It no longer dials the bridge, so it must not be able to keep
        the row from being deleted either."""
        dest_id = self.register()
        created = self.post_series(external_destination_id=dest_id)
        self.post("/api/schedule/series",
                  self.series_payload(id=created.get_json()["id"],
                                      vmr_alias="60001"))
        rows = self.client.get(
            "/api/external-destinations").get_json()["external_destinations"]
        self.assertEqual(rows[0]["series"], 0)
        self.assertEqual(self.delete(
            f"/api/external-destinations/{dest_id}").status_code, 200)


class SeriesDestinationChoiceTests(ExternalDestinationApiTestCase):
    def test_a_body_with_neither_destination_is_400_naming_vmr_alias(self):
        response = self.post_series()
        self.assertEqual(response.status_code, 400)
        self.assertIn("vmr_alias", response.get_json()["description"])

    def test_a_body_with_both_destinations_is_400(self):
        dest_id = self.register()
        response = self.post_series(vmr_alias="60001",
                                    external_destination_id=dest_id)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not both", response.get_json()["description"])

    def test_a_numeric_alias_alongside_a_room_is_still_both(self):
        """An alias is numeric by convention here, so a JSON number is its
        natural form. Reading it as "no alias given" made a body that named
        both destinations quietly create a direct external class with no
        conference — the opposite of what it asked for — while the MCP
        adapter refused the same body, leaving the authoritative layer the
        permissive one."""
        dest_id = self.register()
        response = self.post_series(vmr_alias=7001,
                                    external_destination_id=dest_id)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not both", response.get_json()["description"])
        self.assertEqual(self.service.db.schedule.list_series(), [])

    def test_a_non_string_alias_on_its_own_is_still_400(self):
        response = self.post_series(vmr_alias=7001)
        self.assertEqual(response.status_code, 400)
        self.assertIn("vmr_alias", response.get_json()["description"])

    def test_a_blank_alias_still_reads_as_no_destination_at_all(self):
        for blank in ("", "   "):
            response = self.post_series(vmr_alias=blank)
            self.assertEqual(response.status_code, 400)
            self.assertIn("vmr_alias", response.get_json()["description"])

    def test_an_unknown_room_id_is_400_naming_it(self):
        response = self.post_series(external_destination_id=4242)
        self.assertEqual(response.status_code, 400)
        self.assertIn("4242", response.get_json()["description"])

    def test_a_non_numeric_room_id_is_400(self):
        for bad in ("OAKMERE", True, 3.5, []):
            response = self.post_series(external_destination_id=bad)
            self.assertEqual(response.status_code, 400, bad)

    def test_an_id_wider_than_sqlite_is_a_400_not_a_500(self):
        """The validator exists to turn exactly this into a sentence; left
        to the driver it is an OverflowError on bind."""
        for bad in (10 ** 25, str(10 ** 25), 0, -1):
            response = self.post_series(external_destination_id=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("external_destination_id",
                          response.get_json()["description"])

    def test_a_direct_class_stores_a_blank_alias_and_provisions_nothing(self):
        dest_id = self.register()
        created = self.post_series(external_destination_id=dest_id)
        self.assertEqual(created.status_code, 201)
        row = self.service.db.schedule.get_series(created.get_json()["id"])
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(row["external_destination_id"], dest_id)
        self.assertEqual(row["external_mode"], MODE_DIRECT)
        self.assertEqual(row["vmr_alias"], "")

    def test_the_id_is_accepted_as_the_string_a_form_field_sends(self):
        dest_id = self.register()
        created = self.post_series(external_destination_id=str(dest_id))
        self.assertEqual(created.status_code, 201)
        self.assertEqual(
            self.service.db.schedule.get_series(
                created.get_json()["id"])["external_destination_id"], dest_id)

    def test_an_unknown_mode_is_refused_rather_than_downgraded(self):
        """Silently treating it as direct would take away the conference
        the operator asked to bridge through."""
        dest_id = self.register()
        response = self.post_series(external_destination_id=dest_id,
                                    external_mode="bridge")
        self.assertEqual(response.status_code, 400)
        self.assertIn(MODE_BRIDGED, response.get_json()["description"])

    def test_a_bridged_class_gets_an_alias_allocated_for_it(self):
        """Spec §7 forbids the body carrying an alias and spec §4 needs a
        real one, so the server allocates it — from the same band the VMR
        panel suggests from."""
        dest_id = self.register()
        created = self.post_series(external_destination_id=dest_id,
                                   external_mode=MODE_BRIDGED)
        self.assertEqual(created.status_code, 201)
        row = self.service.db.schedule.get_series(created.get_json()["id"])
        self.assertEqual(row["vmr_alias"], str(CLASS_VMR_ALIAS_BASE))
        self.assertEqual(row["external_mode"], MODE_BRIDGED)
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)

    def test_two_bridged_classes_do_not_share_an_allocated_alias(self):
        first = self.register(name="OAKMERE SOC 150A")
        second = self.register(name="OAKMERE BIO 120", destination=ZOOM_PLAIN)
        one = self.post_series(external_destination_id=first,
                               external_mode=MODE_BRIDGED)
        two = self.post_series(external_destination_id=second, name="Bio",
                               start_time="11:00", end_time="12:00",
                               external_mode=MODE_BRIDGED)
        aliases = {self.service.db.schedule.get_series(r.get_json()["id"])["vmr_alias"]
                   for r in (one, two)}
        self.assertEqual(len(aliases), 2)

    def test_editing_a_bridged_class_keeps_the_conference_it_is_held_in(self):
        """A second allocation per save would strand the conference the
        class is currently in and orphan a room on the Management Node."""
        dest_id = self.register()
        created = self.post_series(external_destination_id=dest_id,
                                   external_mode=MODE_BRIDGED)
        series_id = created.get_json()["id"]
        alias = self.service.db.schedule.get_series(series_id)["vmr_alias"]
        edited = self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_BRIDGED, start_time="13:00", end_time="14:00"))
        self.assertEqual(edited.status_code, 201)
        self.assertEqual(self.service.db.schedule.get_series(series_id)["vmr_alias"],
                         alias)

    def test_a_vmr_class_switched_to_bridged_keeps_its_own_alias(self):
        dest_id = self.register()
        created = self.post_series(vmr_alias="60123")
        series_id = created.get_json()["id"]
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_BRIDGED))
        row = self.service.db.schedule.get_series(series_id)
        self.assertEqual(row["vmr_alias"], "60123")
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)

    def test_an_old_style_edit_converts_the_class_back_to_a_vmr(self):
        """The body says vmr_alias, so a stale registry id must not be left
        deciding what the class dials."""
        dest_id = self.register()
        created = self.post_series(external_destination_id=dest_id)
        series_id = created.get_json()["id"]
        self.post("/api/schedule/series",
                  self.series_payload(id=series_id, vmr_alias="60001"))
        row = self.service.db.schedule.get_series(series_id)
        self.assertEqual(row["destination_kind"], KIND_VMR)
        self.assertEqual(row["vmr_alias"], "60001")
        self.assertIsNone(row["external_mode"])


class ExternalConflictTests(ExternalDestinationApiTestCase):
    def test_two_classes_on_one_bridge_at_once_are_refused_by_name(self):
        dest_id = self.register()
        self.post_series(external_destination_id=dest_id)
        response = self.post_series(external_destination_id=dest_id,
                                    name="Clashing class",
                                    participants=["Room B"])
        self.assertEqual(response.status_code, 409)
        description = response.get_json()["description"]
        self.assertIn("OAKMERE SOC 150A", description)
        self.assertIn("OAKMERE Sociology 101", description)

    def test_two_classes_on_different_bridges_do_not_collide(self):
        """The blank alias every direct class stores would otherwise make
        every one of them collide with every other one (spec §8 trap 1)."""
        first = self.register(name="OAKMERE SOC 150A")
        second = self.register(name="OAKMERE BIO 120", destination=ZOOM_PLAIN)
        self.assertEqual(
            self.post_series(external_destination_id=first).status_code, 201)
        self.assertEqual(
            self.post_series(external_destination_id=second, name="Bio",
                             participants=["Room B"]).status_code, 201)

    def test_an_external_class_still_collides_on_a_shared_room(self):
        first = self.register(name="OAKMERE SOC 150A")
        second = self.register(name="OAKMERE BIO 120", destination=ZOOM_PLAIN)
        self.post_series(external_destination_id=first)
        response = self.post_series(external_destination_id=second,
                                    name="Bio")
        self.assertEqual(response.status_code, 409)
        self.assertIn("Room A", response.get_json()["description"])

    def test_a_vmr_class_and_an_external_class_do_not_collide(self):
        dest_id = self.register()
        self.assertEqual(self.post_series(vmr_alias="60001").status_code, 201)
        self.assertEqual(
            self.post_series(external_destination_id=dest_id, name="OAKMERE",
                             participants=["Room B"]).status_code, 201)

    def test_a_bridged_class_still_holds_its_bridge_exclusively(self):
        dest_id = self.register()
        self.post_series(external_destination_id=dest_id,
                         external_mode=MODE_BRIDGED)
        response = self.post_series(external_destination_id=dest_id,
                                    external_mode=MODE_BRIDGED,
                                    name="Second bridged",
                                    participants=["Room B"])
        self.assertEqual(response.status_code, 409)
        self.assertIn("OAKMERE SOC 150A", response.get_json()["description"])

    def test_editing_a_class_does_not_conflict_with_itself(self):
        dest_id = self.register()
        series_id = self.post_series(
            external_destination_id=dest_id).get_json()["id"]
        edited = self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id, name="Renamed"))
        self.assertEqual(edited.status_code, 201)


class SeriesBackCompatTests(ExternalDestinationApiTestCase):
    def test_a_body_without_destination_fields_makes_a_vmr_class(self):
        created = self.post_series(vmr_alias="12345@example.org")
        self.assertEqual(created.status_code, 201)
        row = self.service.db.schedule.get_series(created.get_json()["id"])
        self.assertEqual(row["destination_kind"], KIND_VMR)
        self.assertEqual(row["vmr_alias"], "12345@example.org")
        self.assertIsNone(row["external_destination_id"])
        self.assertIsNone(row["external_mode"])

    def test_a_vmr_conflict_keeps_its_original_wording(self):
        self.post_series(vmr_alias="60001")
        response = self.post_series(vmr_alias="60001", name="Other",
                                    participants=["Room B"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["description"],
                         "Conflict: VMR alias 60001 is already used by series "
                         "'OAKMERE Sociology 101' at this time.")

    def test_copying_a_vmr_class_is_unchanged(self):
        series_id = self.post_series(vmr_alias="60001").get_json()["id"]
        body = self.client.post(
            f"/api/schedule/series/{series_id}/copy",
            headers={"X-CSRF-Token": TOKEN}).get_json()
        self.assertEqual(body["vmr_alias"], "60001")
        self.assertNotIn("external_destination_id", body)

    def test_copying_an_external_class_yields_a_submittable_body(self):
        dest_id = self.register()
        series_id = self.post_series(
            external_destination_id=dest_id,
            external_mode=MODE_BRIDGED).get_json()["id"]
        body = self.client.post(
            f"/api/schedule/series/{series_id}/copy",
            headers={"X-CSRF-Token": TOKEN}).get_json()
        self.assertNotIn("vmr_alias", body)
        self.assertEqual(body["external_destination_id"], dest_id)
        self.assertEqual(body["external_mode"], MODE_BRIDGED)

        # Submitting it creates a second class with its own conference.
        body["name"] = "Copied class"
        body["start_time"], body["end_time"] = "13:00", "14:00"
        created = self.post("/api/schedule/series", body)
        self.assertEqual(created.status_code, 201)
        copied = self.service.db.schedule.get_series(created.get_json()["id"])
        original = self.service.db.schedule.get_series(series_id)
        self.assertNotEqual(copied["vmr_alias"], original["vmr_alias"])


class AllocatedAliasClaimTests(ExternalDestinationApiTestCase):
    """The invariant: an alias, once allocated to a series, is never handed
    to another one.

    Before #291 nothing could un-claim an alias the server had chosen,
    because the server never chose one — `next_free_vmr_alias` derives
    "taken" from the `series` and `vmrs` tables, and for a bridged class
    the series column was the only record of the claim. An edit overwrites
    that column, with `''` when the class goes direct or with another
    number when it goes back to a plain VMR, while the conference stays on
    Pexip. The next bridged class would then be handed a number whose
    conference already exists under someone else's name, `materialize`
    would find it and skip the create, and two unrelated courses would
    share a room with nothing left to repair it.
    """

    def bridged(self, dest_id, **overrides):
        response = self.post_series(external_destination_id=dest_id,
                                    external_mode=MODE_BRIDGED, **overrides)
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["id"]

    def alias_of(self, series_id):
        return self.service.db.schedule.get_series(series_id)["vmr_alias"]

    def test_an_alias_released_by_an_edit_is_not_re_allocated(self):
        first = self.register(name="OAKMERE SOC 150A")
        second = self.register(name="OAKMERE BIO 120", destination=ZOOM_PLAIN)

        x = self.bridged(first, name="X")
        allocated = self.alias_of(x)
        self.assertEqual(allocated, str(CLASS_VMR_ALIAS_BASE))

        # X leaves bridged mode; its conference is still on Pexip.
        self.post("/api/schedule/series", self.series_payload(
            id=x, name="X", external_destination_id=first,
            external_mode=MODE_DIRECT))
        self.assertEqual(self.alias_of(x), "")

        z = self.bridged(second, name="Z", participants=["Room B"])
        self.assertNotEqual(self.alias_of(z), allocated,
                            "Z was handed the conference X had provisioned")

    def test_a_bridged_class_turned_direct_keeps_the_number_claimed(self):
        dest_id = self.register()
        series_id = self.bridged(dest_id)
        allocated = self.alias_of(series_id)
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_DIRECT))
        self.assertNotEqual(self.service.db.schedule.next_free_vmr_alias(), allocated)

    def test_a_bridged_class_turned_back_into_a_vmr_class_keeps_it_too(self):
        """The more ordinary edit, and the one that keeping the alias on the
        series row could never have covered: the operator names a different
        alias, so the old one cannot stay in that column at all."""
        dest_id = self.register()
        series_id = self.bridged(dest_id)
        allocated = self.alias_of(series_id)
        self.post("/api/schedule/series",
                  self.series_payload(id=series_id, vmr_alias="70000"))
        self.assertEqual(self.alias_of(series_id), "70000")
        self.assertNotEqual(self.service.db.schedule.next_free_vmr_alias(), allocated)

    def test_the_conference_is_declared_not_merely_reserved(self):
        dest_id = self.register()
        series_id = self.bridged(dest_id, name="OAKMERE Sociology 101")
        rows = self.client.get("/api/vmrs").get_json()["vmrs"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["alias"], self.alias_of(series_id))
        self.assertEqual(rows[0]["name"], "OAKMERE Sociology 101")
        self.assertTrue(rows[0]["managed"])
        self.assertEqual(rows[0]["series"], 1)
        # It is the class's own room, so retiring it is refused while the
        # class is active — the ordinary VMR guard, reached for free.
        self.assertEqual(
            self.delete(f"/api/vmrs/{rows[0]['id']}").status_code, 409)

    def test_converting_a_vmr_class_to_bridged_claims_its_alias_too(self):
        """The other way a class becomes bridged, and the natural one — a
        course moving onto OAKMERE. Its conference was built by materialize's
        `wanted` loop from the series row alone, so there is no `vmrs` row
        to inherit and the series row is again the only record of the
        claim. Keying the declaration off "did this call allocate it" left
        this route wide open."""
        dest_id = self.register()
        series_id = self.post_series(vmr_alias="60000").get_json()["id"]
        self.assertEqual(self.service.db.schedule.list_vmrs(), [])

        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_BRIDGED))
        self.assertEqual(self.alias_of(series_id), "60000")
        self.assertEqual([v["alias"] for v in self.service.db.schedule.list_vmrs()],
                         ["60000"])

        # …and the claim holds when the class leaves bridged mode again.
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_DIRECT))
        self.assertEqual(self.alias_of(series_id), "")
        self.assertNotEqual(self.service.db.schedule.next_free_vmr_alias(), "60000")
        other = self.bridged(self.register(name="OAKMERE BIO 120",
                                           destination=ZOOM_PLAIN),
                             name="Cedarwood Ecology", participants=["Room B"])
        self.assertNotEqual(self.alias_of(other), "60000")

    def test_an_alias_already_declared_is_not_declared_twice(self):
        """A room the operator built in the VMR panel is already claimed;
        inserting it again would collide with the UNIQUE index."""
        dest_id = self.register()
        self.post("/api/vmrs", {"name": "Shared room", "alias": "60123"})
        series_id = self.post_series(vmr_alias="60123").get_json()["id"]
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_BRIDGED))
        self.assertEqual(self.alias_of(series_id), "60123")
        rows = self.service.db.schedule.list_vmrs()
        self.assertEqual([v["alias"] for v in rows], ["60123"])
        self.assertEqual(rows[0]["name"], "Shared room")

    def test_a_refused_series_claims_nothing(self):
        """The number is taken while the request is still being validated,
        so a request that never writes a series must not leave a room."""
        dest_id = self.register()
        self.post_series(vmr_alias="70000")
        clash = self.post_series(external_destination_id=dest_id,
                                 external_mode=MODE_BRIDGED, name="Clashing")
        self.assertEqual(clash.status_code, 409)
        self.assertEqual(self.service.db.schedule.list_vmrs(), [])
        self.assertEqual(self.service.db.schedule.next_free_vmr_alias(),
                         str(CLASS_VMR_ALIAS_BASE))

    def test_the_allocated_room_carries_the_classes_layout(self):
        dest_id = self.register()
        self.bridged(dest_id, host_view="four_mains_zero_pips")
        self.assertEqual(self.service.db.schedule.list_vmrs()[0]["host_view"],
                         "four_mains_zero_pips")

    def test_an_omitted_mode_on_an_edit_keeps_the_class_bridged(self):
        """`update_series` takes _KEEP for these fields for exactly this
        reason; the rule has to hold one layer up too. The schedule form
        does not know about the mode yet, so a save that resends the room
        and omits it must not silently unbridge the class and strand its
        conference."""
        dest_id = self.register()
        series_id = self.bridged(dest_id)
        allocated = self.alias_of(series_id)
        edited = self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            start_time="13:00", end_time="14:00"))
        self.assertEqual(edited.status_code, 201)
        row = self.service.db.schedule.get_series(series_id)
        self.assertEqual(row["external_mode"], MODE_BRIDGED)
        self.assertEqual(row["vmr_alias"], allocated)

    def test_an_omitted_mode_on_a_create_is_still_direct(self):
        dest_id = self.register()
        series_id = self.post_series(
            external_destination_id=dest_id).get_json()["id"]
        self.assertEqual(
            self.service.db.schedule.get_series(series_id)["external_mode"],
            MODE_DIRECT)

    def test_an_omitted_mode_does_not_bridge_a_class_that_was_direct(self):
        dest_id = self.register()
        series_id = self.post_series(external_destination_id=dest_id,
                                     external_mode=MODE_DIRECT).get_json()["id"]
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            start_time="13:00", end_time="14:00"))
        row = self.service.db.schedule.get_series(series_id)
        self.assertEqual(row["external_mode"], MODE_DIRECT)
        self.assertEqual(row["vmr_alias"], "")
        self.assertEqual(self.service.db.schedule.list_vmrs(), [])

    def test_a_deliberate_toggle_still_moves_the_class_off_its_number(self):
        """The mode really being toggled is a real instruction, and the
        conference it leaves behind is declared, visible and retirable
        rather than an invisible orphan."""
        dest_id = self.register()
        series_id = self.bridged(dest_id)
        first = self.alias_of(series_id)
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_DIRECT))
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, external_destination_id=dest_id,
            external_mode=MODE_BRIDGED))
        second = self.alias_of(series_id)
        self.assertNotEqual(second, first)
        rooms = self.client.get("/api/vmrs").get_json()["vmrs"]
        self.assertEqual(sorted(v["alias"] for v in rooms), [first, second])
        stranded = next(v for v in rooms if v["alias"] == first)
        self.assertEqual(stranded["series"], 0)
        self.assertEqual(
            self.delete(f"/api/vmrs/{stranded['id']}").status_code, 200)

    def test_renaming_a_bridged_class_renames_the_room_it_named(self):
        dest_id = self.register()
        series_id = self.bridged(dest_id, name="OAKMERE Sociology 101")
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, name="OAKMERE Sociology 101 (spring)",
            external_destination_id=dest_id, external_mode=MODE_BRIDGED))
        self.assertEqual(self.service.db.schedule.list_vmrs()[0]["name"],
                         "OAKMERE Sociology 101 (spring)")

    def test_a_room_the_operator_named_is_not_renamed_by_a_class(self):
        """One alias can serve several classes, so the room's name is not
        any one class's to rewrite once somebody else has set it."""
        dest_id = self.register()
        self.post("/api/vmrs", {"name": "Shared room", "alias": "60123"})
        series_id = self.post_series(vmr_alias="60123").get_json()["id"]
        self.post("/api/schedule/series", self.series_payload(
            id=series_id, name="Renamed class",
            external_destination_id=dest_id, external_mode=MODE_BRIDGED))
        self.assertEqual(self.service.db.schedule.list_vmrs()[0]["name"], "Shared room")

    def test_a_racing_claim_is_a_409_not_a_500(self):
        """The window between picking a free number and declaring it. The
        pre-existing VMR create has the same one, but answers in words."""
        dest_id = self.register()
        real_insert = self.service.db.schedule.insert_vmr

        def steal(name, alias, **kwargs):
            # Somebody else claims the number between the two statements.
            real_insert("Racer", alias)
            return real_insert(name, alias, **kwargs)

        self.service.db.schedule.insert_vmr = steal
        try:
            response = self.post_series(external_destination_id=dest_id,
                                        external_mode=MODE_BRIDGED)
        finally:
            self.service.db.schedule.insert_vmr = real_insert
        self.assertEqual(response.status_code, 409)
        self.assertIn("claimed by something else",
                      response.get_json()["description"])


class ExternalDestinationMcpTests(unittest.TestCase):
    """The MCP half of spec §7: three tools, no prepare/apply pair, and
    `vmr_alias` no longer unconditionally required."""

    class FakeAPI:
        def __init__(self):
            self.calls = []

        def request(self, method, path, body=None, query=None,
                    multipart=None):
            self.calls.append((method, path, body, query, multipart))
            return {"ok": True}

    def setUp(self):
        self.api = self.FakeAPI()
        self.server = MCPServer(self.api)

    def test_the_three_registry_tools_dispatch_to_their_routes(self):
        self.server.call_tool("list_external_destinations", {})
        self.assertEqual(self.api.calls[-1][:2],
                         ("GET", "/api/external-destinations"))
        self.server.call_tool("create_external_destination",
                              {"name": "OAKMERE SOC 150A",
                               "destination": ZOOM_BOTH})
        self.assertEqual(self.api.calls[-1][:2],
                         ("POST", "/api/external-destinations"))
        self.assertEqual(self.api.calls[-1][2]["destination"], ZOOM_BOTH)
        self.server.call_tool("delete_external_destination",
                              {"destination_id": 4})
        self.assertEqual(self.api.calls[-1][:2],
                         ("DELETE", "/api/external-destinations/4"))

    def test_there_is_no_prepare_apply_pair_for_the_registry(self):
        """Spec §7: this is not a fleet job, so CLAUDE.md's prepare/apply
        rule must not acquire a fourth entry."""
        self.assertEqual(
            [name for name in TOOL_SPECS
             if "external_destination" in name and
             (name.startswith("prepare_") or name.startswith("apply_"))], [])

    def test_the_series_schema_carries_the_destination_fields(self):
        self.assertIn("external_destination_id", SERIES_PROPERTIES)
        self.assertIn("external_mode", SERIES_PROPERTIES)
        self.assertNotIn("vmr_alias", SERIES_REQUIRED)
        for tool in ("create_series", "update_series"):
            self.assertIn("external_destination_id",
                          TOOL_SPECS[tool]["properties"])
            self.assertNotIn("vmr_alias", TOOL_SPECS[tool]["required"])

    def test_an_existing_call_still_makes_an_ordinary_vmr_class(self):
        self.server.call_tool("create_series", {
            "name": "Math", "vmr_alias": "60001", "start_time": "09:00",
            "end_time": "10:00", "participants": ["Room A"]})
        self.assertEqual(self.api.calls[-1][1], "/api/schedule/series")
        self.assertEqual(self.api.calls[-1][2]["vmr_alias"], "60001")

    def test_an_external_call_dispatches_without_an_alias(self):
        self.server.call_tool("create_series", {
            "name": "OAKMERE SOC 150A", "external_destination_id": 3,
            "external_mode": MODE_DIRECT, "start_time": "09:00",
            "end_time": "10:00", "participants": ["Room A"]})
        self.assertEqual(self.api.calls[-1][2]["external_destination_id"], 3)

    def test_the_one_destination_rule_is_the_servers(self):
        """Both or neither is refused by POST /api/schedule/series (the
        tests above), in one voice for every caller; the adapter keeps no
        copy of the rule and dispatches either body."""
        for extra in ({}, {"vmr_alias": "60001", "external_destination_id": 3},
                      {"vmr_alias": 7001, "external_destination_id": 3}):
            with self.subTest(extra=extra):
                self.server.call_tool("create_series", {
                    "name": "Class", "start_time": "09:00",
                    "end_time": "10:00", "participants": ["Room A"], **extra})
                self.assertEqual(self.api.calls[-1][:2],
                                 ("POST", "/api/schedule/series"))

    def test_a_missing_required_argument_still_reports_first(self):
        """The destination rule must not mask the plainer mistake."""
        with self.assertRaises(APIError) as ctx:
            self.server.call_tool("create_series", {"vmr_alias": "60001"})
        self.assertIn("missing required argument", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
