"""Building and reading Zoom CRC destinations, and telling ours from
someone else's.

The dot-separator rule is the whole reason this module exists: an empty
passcode keeps its separator, so a host key with no passcode is three dots
rather than two. Get it wrong and the codec dials a real address that never
connects, which from the classroom is indistinguishable from a dead codec.
The parser (#291) has to honour the same rule in reverse — reading three
dots as two turns a host into a guest waiting in a lobby nobody opens.
"""

import itertools
import json
import re
import unittest

from fixtures import CONNECTION_TYPES
from sentinel.destinations import (
    connection_type,
    KIND_EXTERNAL,
    KIND_VMR,
    MODE_BRIDGED,
    MODE_DIRECT,
    DestinationError,
    build_zoom_crc,
    classify,
    describe,
    is_zoom_crc_address,
    mask_zoom_host_key,
    parse_zoom_crc,
    resolve_series_destination,
)

MEETING = "12345678901"

# The four documented CRC shapes as literal strings paired with the parts
# they mean, transcribed by hand from the `sentinel/destinations.py` module
# docstring. They are deliberately NOT produced by calling build_zoom_crc,
# and must not be "simplified" into a loop over it (#291).
#
# The reason is that a round trip through our own builder is circular. If the
# builder and the parser ever come to share a wrong idea about the dot
# separators — a host key read as a passcode, say — every round-trip test in
# this file still passes while a class silently dials an address that never
# connects. These literals are the only assertion here that would notice,
# because they are the one input no code of ours generated.
#
# They are transcribed from documentation rather than captured from a live
# OAKMERE invite: no real invite string was available when this landed. A
# genuine one is worth adding as a fifth vector when one turns up.
GOLDEN_CRC_VECTORS = (
    ("12345678901@zoomcrc.com",
     {"meeting_id": "12345678901", "passcode": "", "host_key": "",
      "domain": "zoomcrc.com"}),
    ("12345678901.6789@zoomcrc.com",
     {"meeting_id": "12345678901", "passcode": "6789", "host_key": "",
      "domain": "zoomcrc.com"}),
    ("12345678901...123456@zoomcrc.com",
     {"meeting_id": "12345678901", "passcode": "", "host_key": "123456",
      "domain": "zoomcrc.com"}),
    ("12345678901.6789..123456@zoomcrc.com",
     {"meeting_id": "12345678901", "passcode": "6789", "host_key": "123456",
      "domain": "zoomcrc.com"}),
)


class ZoomStringTests(unittest.TestCase):
    def test_guest_without_a_passcode(self):
        self.assertEqual(build_zoom_crc(MEETING), f"{MEETING}@zoomcrc.com")

    def test_guest_with_a_passcode(self):
        self.assertEqual(build_zoom_crc(MEETING, "6789"),
                         f"{MEETING}.6789@zoomcrc.com")

    def test_host_without_a_passcode_keeps_the_empty_separator(self):
        # Three dots. This is the shape that is easy to get wrong.
        self.assertEqual(build_zoom_crc(MEETING, None, "123456"),
                         f"{MEETING}...123456@zoomcrc.com")

    def test_host_with_a_passcode(self):
        self.assertEqual(build_zoom_crc(MEETING, "6789", "123456"),
                         f"{MEETING}.6789..123456@zoomcrc.com")

    def test_empty_strings_count_as_absent(self):
        self.assertEqual(build_zoom_crc(MEETING, "", ""), f"{MEETING}@zoomcrc.com")


class ZoomInputTests(unittest.TestCase):
    def test_a_pasted_id_with_spaces_is_accepted(self):
        # Zoom displays "123 4567 8901" and that is what people paste.
        self.assertEqual(build_zoom_crc("123 4567 8901"), f"{MEETING}@zoomcrc.com")

    def test_dashes_and_brackets_are_stripped_too(self):
        self.assertEqual(build_zoom_crc("123-4567-8901"), f"{MEETING}@zoomcrc.com")

    def test_an_integer_meeting_id_is_accepted(self):
        self.assertEqual(build_zoom_crc(12345678901), f"{MEETING}@zoomcrc.com")

    def test_the_meeting_id_is_required(self):
        with self.assertRaises(DestinationError) as ctx:
            build_zoom_crc("")
        self.assertIn("required", str(ctx.exception))

    def test_letters_are_rejected(self):
        with self.assertRaises(DestinationError) as ctx:
            build_zoom_crc("12345abc901")
        self.assertIn("digits", str(ctx.exception))

    def test_an_implausibly_short_meeting_id_is_rejected(self):
        with self.assertRaises(DestinationError):
            build_zoom_crc("1234")

    def test_a_host_key_must_be_exactly_six_digits(self):
        with self.assertRaises(DestinationError) as ctx:
            build_zoom_crc(MEETING, None, "12345")
        self.assertIn("exactly 6", str(ctx.exception))

    def test_a_non_numeric_passcode_is_rejected(self):
        # Zoom's CRC only accepts a numeric passcode in the URI.
        with self.assertRaises(DestinationError):
            build_zoom_crc(MEETING, "letmein")

    def test_the_error_names_the_field(self):
        for value, field in (("", "Meeting ID"),):
            with self.assertRaises(DestinationError) as ctx:
                build_zoom_crc(value)
            self.assertIn(field, str(ctx.exception))
        with self.assertRaises(DestinationError) as ctx:
            build_zoom_crc(MEETING, "abc")
        self.assertIn("Passcode", str(ctx.exception))


class GoldenVectorTests(unittest.TestCase):
    """The four shapes pinned in both directions against hand-written
    strings, so a shared misreading of the dots cannot hide behind a round
    trip. See the note on GOLDEN_CRC_VECTORS above before touching these."""

    def test_the_parser_reads_each_documented_shape(self):
        for uri, parts in GOLDEN_CRC_VECTORS:
            with self.subTest(uri=uri):
                self.assertEqual(parse_zoom_crc(uri), parts)

    def test_the_builder_writes_each_documented_shape(self):
        for uri, parts in GOLDEN_CRC_VECTORS:
            with self.subTest(uri=uri):
                self.assertEqual(build_zoom_crc(**parts), uri)


class ZoomParseTests(unittest.TestCase):
    def test_a_bare_meeting_id_parses_as_a_guest(self):
        self.assertEqual(parse_zoom_crc(f"{MEETING}@zoomcrc.com"),
                         {"meeting_id": MEETING, "passcode": "",
                          "host_key": "", "domain": "zoomcrc.com"})

    def test_a_passcode_is_split_off_the_meeting_id(self):
        parts = parse_zoom_crc(f"{MEETING}.6789@zoomcrc.com")
        self.assertEqual(parts["meeting_id"], MEETING)
        self.assertEqual(parts["passcode"], "6789")
        self.assertEqual(parts["host_key"], "")

    def test_host_without_a_passcode_reads_the_empty_separator(self):
        # Three dots. The shape that is easy to get wrong in either
        # direction: read as two, the host key becomes a passcode and the
        # class dials in as a guest to a meeting nobody has started.
        parts = parse_zoom_crc(f"{MEETING}...123456@zoomcrc.com")
        self.assertEqual(parts["passcode"], "")
        self.assertEqual(parts["host_key"], "123456")

    def test_a_passcode_and_a_host_key_both_come_back(self):
        parts = parse_zoom_crc(f"{MEETING}.6789..123456@zoomcrc.com")
        self.assertEqual(parts["passcode"], "6789")
        self.assertEqual(parts["host_key"], "123456")

    def test_absent_fields_are_empty_strings_not_none(self):
        # So the result can be handed straight back to the builder.
        parts = parse_zoom_crc(f"{MEETING}@zoomcrc.com")
        self.assertEqual(parts["passcode"], "")
        self.assertEqual(parts["host_key"], "")
        self.assertEqual(build_zoom_crc(**parts), f"{MEETING}@zoomcrc.com")

    def test_a_sip_scheme_is_tolerated(self):
        parts = parse_zoom_crc(f"sip:{MEETING}.6789@zoomcrc.com")
        self.assertEqual(parts["meeting_id"], MEETING)
        self.assertEqual(parts["domain"], "zoomcrc.com")

    def test_a_port_suffix_is_tolerated(self):
        self.assertEqual(parse_zoom_crc(f"{MEETING}@zoomcrc.com:5060")["domain"],
                         "zoomcrc.com")

    def test_surrounding_whitespace_is_tolerated(self):
        # It comes out of an email, so it arrives with the email attached.
        parts = parse_zoom_crc(f"  {MEETING}...123456@zoomcrc.com \n")
        self.assertEqual(parts["host_key"], "123456")

    def test_the_domain_case_is_normalized(self):
        self.assertEqual(parse_zoom_crc(f"SIP:{MEETING}@ZoomCRC.COM")["domain"],
                         "zoomcrc.com")

    def test_a_regional_subdomain_is_kept(self):
        # classify() already treats eu01.zoomcrc.com as Zoom, and the parsed
        # domain has to survive so the round trip dials the same bridge.
        self.assertEqual(parse_zoom_crc(f"{MEETING}@eu01.zoomcrc.com")["domain"],
                         "eu01.zoomcrc.com")

    def test_an_id_pasted_with_spaces_still_parses(self):
        # Same tolerance the builder has: Zoom shows "123 4567 8901".
        self.assertEqual(parse_zoom_crc("123 4567 8901@zoomcrc.com"),
                         {"meeting_id": MEETING, "passcode": "",
                          "host_key": "", "domain": "zoomcrc.com"})


class ZoomParseErrorTests(unittest.TestCase):
    """Every rejection here is a string that would otherwise become a real,
    dialable address that never connects."""

    def test_an_empty_address_is_rejected(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                with self.assertRaises(DestinationError) as ctx:
                    parse_zoom_crc(value)
                self.assertIn("required", str(ctx.exception))

    def test_garbage_with_no_at_sign_is_rejected(self):
        with self.assertRaises(DestinationError) as ctx:
            parse_zoom_crc("not a meeting")
        self.assertIn("zoomcrc.com", str(ctx.exception))

    def test_a_non_zoom_domain_is_rejected(self):
        # The registry accepts free-text destinations and classify() sorts
        # them out; this parser applies Zoom's rules and so only reads Zoom.
        with self.assertRaises(DestinationError) as ctx:
            parse_zoom_crc(f"{MEETING}@example.org")
        self.assertIn("example.org", str(ctx.exception))

    def test_a_lookalike_domain_is_rejected(self):
        with self.assertRaises(DestinationError):
            parse_zoom_crc(f"{MEETING}@notzoomcrc.com")

    def test_an_implausible_meeting_id_is_rejected(self):
        for user in ("1234", "12345abc901", ""):
            with self.subTest(user=user):
                with self.assertRaises(DestinationError) as ctx:
                    parse_zoom_crc(f"{user}@zoomcrc.com")
                self.assertIn("Meeting ID", str(ctx.exception))

    def test_a_host_key_that_is_not_six_digits_is_rejected(self):
        with self.assertRaises(DestinationError) as ctx:
            parse_zoom_crc(f"{MEETING}...12345@zoomcrc.com")
        self.assertIn("exactly 6", str(ctx.exception))

    def test_too_many_dot_fields_are_rejected(self):
        with self.assertRaises(DestinationError) as ctx:
            parse_zoom_crc(f"{MEETING}.6789..123456.99@zoomcrc.com")
        self.assertIn("host key", str(ctx.exception))

    def test_three_fields_are_rejected(self):
        # Neither the builder nor Zoom emits this; it is a trimmed string,
        # and guessing which field was lost is how a class dials nothing.
        with self.assertRaises(DestinationError):
            parse_zoom_crc(f"{MEETING}.6789.123456@zoomcrc.com")

    def test_a_filled_separator_field_is_rejected(self):
        # The third field is the empty passcode-or-nothing separator; a
        # digit there means the string is not the shape it looks like.
        with self.assertRaises(DestinationError):
            parse_zoom_crc(f"{MEETING}.6789.5.123456@zoomcrc.com")

    def test_a_trailing_empty_field_is_rejected(self):
        for user in (f"{MEETING}.", f"{MEETING}.6789.."):
            with self.subTest(user=user):
                with self.assertRaises(DestinationError):
                    parse_zoom_crc(f"{user}@zoomcrc.com")


class ZoomRoundTripTests(unittest.TestCase):
    """`build_zoom_crc(**parse_zoom_crc(u)) == u` — the property the entry
    flow depends on, since the operator confirms the parsed parts and it is
    the rebuilt string the codec dials."""

    def test_every_shape_survives_the_round_trip(self):
        for uri, _parts in GOLDEN_CRC_VECTORS:
            with self.subTest(uri=uri):
                self.assertEqual(build_zoom_crc(**parse_zoom_crc(uri)), uri)

    def test_a_regional_subdomain_survives_the_round_trip(self):
        uri = f"{MEETING}...123456@eu01.zoomcrc.com"
        self.assertEqual(build_zoom_crc(**parse_zoom_crc(uri)), uri)

    def test_a_messy_paste_round_trips_to_the_canonical_string(self):
        # Scheme, port, case and whitespace are tolerated on the way in and
        # gone on the way out, which is the normalization the confirm step
        # is showing the operator.
        messy = f"  SIP:{MEETING}.6789..123456@ZoomCRC.com:5060  "
        self.assertEqual(build_zoom_crc(**parse_zoom_crc(messy)),
                         f"{MEETING}.6789..123456@zoomcrc.com")


class ZoomAddressRecognitionTests(unittest.TestCase):
    """Whether a refused paste was a Zoom address at all: the external-room
    panel offers to save anything else as pasted, never a Zoom typo. These
    cases were the browser's own regex before it asked the server."""

    def test_zoom_crc_hosts_in_any_spelling(self):
        for text in (f"{MEETING}@zoomcrc.com",
                     f"sip:{MEETING}.4321..987654@zoomcrc.com",
                     f"{MEETING}@zoomcrc.com:5060",
                     f"{MEETING}@eu01.zoomcrc.com",
                     f"{MEETING}@ZoomCRC.com",
                     f"  {MEETING}@zoomcrc.com  ",
                     "12345.678@zoomcrc.com"):
            with self.subTest(text=text):
                self.assertTrue(is_zoom_crc_address(text))

    def test_anything_else(self):
        for text in ("room@teams.example.com",
                     f"{MEETING}@zoomcrc.com.evil.example",
                     "", None, "no at sign"):
            with self.subTest(text=text):
                self.assertFalse(is_zoom_crc_address(text))


class ClassifyTests(unittest.TestCase):
    def test_a_bare_alias_is_ours(self):
        self.assertEqual(classify("12345"), KIND_VMR)

    def test_a_local_sip_uri_is_ours(self):
        self.assertEqual(classify("12345@example.org"), KIND_VMR)

    def test_zoom_is_external(self):
        self.assertEqual(classify(f"{MEETING}@zoomcrc.com"), KIND_EXTERNAL)

    def test_classification_ignores_case_and_ports(self):
        self.assertEqual(classify(f"{MEETING}@ZoomCRC.com:5060"), KIND_EXTERNAL)

    def test_a_zoom_subdomain_is_external(self):
        self.assertEqual(classify(f"{MEETING}@eu01.zoomcrc.com"), KIND_EXTERNAL)

    def test_a_lookalike_domain_is_not_treated_as_zoom(self):
        # Matching on a suffix must not match "notzoomcrc.com".
        self.assertEqual(classify(f"{MEETING}@notzoomcrc.com"), KIND_VMR)

    def test_empty_is_ours(self):
        self.assertEqual(classify(""), KIND_VMR)


class DescribeTests(unittest.TestCase):
    def test_a_vmr_reads_as_a_vmr(self):
        self.assertEqual(describe("12345"), "VMR 12345")

    def test_zoom_labels_show_the_passcode_and_host_key(self):
        """#291 reverses the old truncation. A class that will not connect
        is diagnosed by comparing what was dialled against the invite, and
        the label used to hide the only part of it that is ever wrong."""
        label = describe(f"{MEETING}.4321..987654@zoomcrc.com")
        self.assertEqual(label, f"Zoom meeting {MEETING}.4321..987654")

    def test_a_host_key_with_no_passcode_keeps_its_dots_in_the_label(self):
        # The three-dot shape has to survive on the board too, or the
        # operator reads it back as a guest dial and looks in the wrong place.
        self.assertEqual(describe(f"{MEETING}...123456@zoomcrc.com"),
                         f"Zoom meeting {MEETING}...123456")

    def test_error_masking_covers_regional_and_port_qualified_addresses(self):
        for domain in ("eu01.zoomcrc.com", "ZoomCRC.COM:5060"):
            with self.subTest(domain=domain):
                uri = f"SIP:{MEETING}.4321..987654@{domain}"
                masked = mask_zoom_host_key(uri)
                self.assertNotIn("987654", masked)
                self.assertIn(f"{MEETING}.4321..[hidden]", masked)

    def test_masking_preserves_guest_and_other_bridge_addresses(self):
        for uri in (f"{MEETING}.987654@zoomcrc.com",
                    f"{MEETING}@zoomcrc.com",
                    f"{MEETING}.4321..987654@example.org"):
            with self.subTest(uri=uri):
                self.assertEqual(mask_zoom_host_key(uri), uri)

    def test_a_bare_meeting_id_label_is_unchanged(self):
        self.assertEqual(describe(f"{MEETING}@zoomcrc.com"),
                         f"Zoom meeting {MEETING}")

    def test_a_non_zoom_bridge_reads_as_external(self):
        self.assertEqual(describe("room@example.invalid", KIND_EXTERNAL),
                         "external room@example.invalid")


ZOOM = f"{MEETING}.4321..987654@zoomcrc.com"


def series(**overrides):
    """A series row shaped like ScheduleStore.list_series returns one."""
    row = {"id": 1, "name": "Algebra", "vmr_alias": "60001",
           "destination_kind": KIND_VMR, "external_destination_id": None,
           "external_mode": None}
    row.update(overrides)
    return row


class ResolveSeriesDestinationTests(unittest.TestCase):
    """The one function every consumer reads a series' destination through
    (#291 spec §2), so the materializer, conflicts, readiness, the
    scheduler and the board cannot drift apart about what a class dials."""

    LOOKUP = {7: {"id": 7, "name": "OAKMERE SOC 150A", "destination": ZOOM,
                  "kind": KIND_EXTERNAL}}

    def test_a_vmr_series_resolves_to_its_alias(self):
        self.assertEqual(resolve_series_destination(series(), self.LOOKUP),
                         ("60001", KIND_VMR, True))

    def test_a_series_that_predates_the_columns_reads_as_a_vmr(self):
        # A row from a DB opened before #291 has no destination_kind key at
        # all (and, once migrated, has 'vmr'). Both must behave as today.
        row = {"vmr_alias": "60001", "name": "Algebra"}
        self.assertEqual(resolve_series_destination(row, {}),
                         ("60001", KIND_VMR, True))

    def test_direct_external_dials_the_bridge_and_needs_no_vmr(self):
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, self.LOOKUP),
                         (ZOOM, KIND_EXTERNAL, False))

    def test_an_external_series_with_no_mode_is_direct(self):
        # Direct is the documented default (spec §4) and the mode that
        # provisions nothing, so it is also the safe reading of a NULL.
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=None)
        self.assertEqual(resolve_series_destination(row, self.LOOKUP),
                         (ZOOM, KIND_EXTERNAL, False))

    def test_bridged_external_dials_the_class_vmr(self):
        """Spec §4: in bridged mode the class VMR is provisioned as usual
        and our rooms join it — Pexip dials the bridge out into the
        conference. So what the rooms dial is the alias, and the session is
        an ordinary VMR session."""
        row = series(vmr_alias="60002", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=MODE_BRIDGED)
        self.assertEqual(resolve_series_destination(row, self.LOOKUP),
                         ("60002", KIND_VMR, True))

    def test_a_string_id_still_finds_its_row(self):
        # The column is INTEGER, but the same id arrives from a form field
        # or a JSON body as text; 7 != "7" would fake a missing row.
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id="7", external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, self.LOOKUP),
                         (ZOOM, KIND_EXTERNAL, False))

    def test_a_missing_registry_row_degrades_instead_of_raising(self):
        """The row was deleted out from under the series, or the lookup was
        built from a stale read. This runs inside the 08:59 materialization
        pass over every series in the district, so a KeyError here would
        cost every class its occurrences to report one broken one."""
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=99, external_mode=MODE_DIRECT)
        destination, kind, needs_vmr = resolve_series_destination(
            row, self.LOOKUP)
        # Empty is the loud part: `if not destination` is the check every
        # dial path already makes, and needs_vmr False stops a garbage
        # conference being provisioned in the hole's place.
        self.assertEqual(destination, "")
        self.assertFalse(needs_vmr)
        # Still external, so nothing downstream mistakes it for a VMR class
        # and starts asking Pexip about a conference that was never ours.
        self.assertEqual(kind, KIND_EXTERNAL)

    def test_an_external_series_with_no_id_degrades_the_same_way(self):
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=None, external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, self.LOOKUP),
                         ("", KIND_EXTERNAL, False))

    def test_an_unparseable_id_degrades_rather_than_raising(self):
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id="not-an-id",
                     external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, self.LOOKUP),
                         ("", KIND_EXTERNAL, False))

    def test_an_empty_lookup_degrades_rather_than_raising(self):
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, {}),
                         ("", KIND_EXTERNAL, False))

    def test_a_non_zoom_bridge_resolves_as_external(self):
        # The registry is general — only Zoom gets Zoom's rules (spec §3) —
        # so a partner SIP bridge is dialled as an external destination
        # like any other.
        lookup = {7: {"id": 7, "name": "Partner bridge",
                      "destination": "room@example.invalid",
                      "kind": KIND_EXTERNAL}}
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, lookup),
                         ("room@example.invalid", KIND_EXTERNAL, False))

    def test_a_registry_row_claiming_to_be_a_vmr_is_floored(self):
        """Defence in depth for a row already sitting in a deployed
        database. ScheduleStore.create_external_destination floors the column on
        write, but the resolver trusting it is what would turn one bad row
        into a bad dial: 'vmr' here restores the dial-out fallback,
        participant verification and the teardown disconnect, and points
        all three at a conference that — needs_vmr being False — was never
        provisioned in the first place."""
        lookup = {7: {"id": 7, "name": "Partner bridge",
                      "destination": "room101@bridge.partner.edu",
                      "kind": KIND_VMR}}
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=MODE_DIRECT)
        self.assertEqual(
            resolve_series_destination(row, lookup),
            ("room101@bridge.partner.edu", KIND_EXTERNAL, False))

    def test_a_registry_row_with_a_nonsense_kind_is_floored_too(self):
        # is_external() asks `kind == KIND_EXTERNAL`, so a typo fails it in
        # exactly the same direction 'vmr' does.
        lookup = {7: {"id": 7, "name": "Typo",
                      "destination": "room@example.invalid",
                      "kind": "externl"}}
        row = series(vmr_alias="", destination_kind=KIND_EXTERNAL,
                     external_destination_id=7, external_mode=MODE_DIRECT)
        self.assertEqual(resolve_series_destination(row, lookup),
                         ("room@example.invalid", KIND_EXTERNAL, False))


class ConnectionTypeTests(unittest.TestCase):
    """Which schedule-view checkbox a class falls under (#326)."""

    LOOKUP = {
        1: {"id": 1, "name": "Partner Zoom - ASL",
            "destination": "5212345674@zoomcrc.com"},
        2: {"id": 2, "name": "RIVERVIEW 712345672",
            "destination": "712345672@vc.riverview.example"},
        3: {"id": 3, "name": "OAKMERE SOC 150A",
            "destination": "12345678901.4321@zoomcrc.com"},
        4: {"id": 4, "name": "Somebody's bridge",
            "destination": "room@example.invalid"},
    }

    def _external(self, dest_id, mode="direct"):
        return {"destination_kind": "external", "vmr_alias": "",
                "external_destination_id": dest_id, "external_mode": mode}

    def test_a_class_in_our_own_vmr_is_local(self):
        self.assertEqual(connection_type({"vmr_alias": "60004"}, self.LOOKUP, CONNECTION_TYPES),
                         "local")

    def test_zoom_and_riverview_are_told_apart_by_domain(self):
        self.assertEqual(connection_type(self._external(1, "bridged"),
                                         self.LOOKUP, CONNECTION_TYPES), "zoom")
        self.assertEqual(connection_type(self._external(2), self.LOOKUP, CONNECTION_TYPES),
                         "riverview")

    def test_oakmere_is_a_zoom_room_with_oakmere_in_its_name(self):
        self.assertEqual(connection_type(self._external(3), self.LOOKUP, CONNECTION_TYPES),
                         "oakmere")

    def test_registry_id_may_arrive_as_a_string(self):
        self.assertEqual(connection_type(self._external("2"), self.LOOKUP, CONNECTION_TYPES),
                         "riverview")

    def test_unknown_bridge_or_missing_row_is_other(self):
        self.assertEqual(connection_type(self._external(4), self.LOOKUP, CONNECTION_TYPES),
                         "other")
        self.assertEqual(connection_type(self._external(99), self.LOOKUP, CONNECTION_TYPES),
                         "other")

    def test_external_sites_dialled_into_our_vmr_count_as_a_far_end(self):
        series = {"vmr_alias": "60001", "external_sites": (
            '[{"site": "OAKMERE", "destination": "123@zoomcrc.com", '
            '"kind": "external"}]')}
        self.assertEqual(connection_type(series, self.LOOKUP, CONNECTION_TYPES), "oakmere")
        series["external_sites"] = "not json"
        self.assertEqual(connection_type(series, self.LOOKUP, CONNECTION_TYPES), "local")

    def test_without_configured_types_partners_are_zoom_or_other(self):
        self.assertEqual(connection_type(self._external(2), self.LOOKUP), "other")
        self.assertEqual(connection_type(self._external(3), self.LOOKUP), "zoom")


def _hardcoded(series, lookup):
    """The classification as it was hardcoded before #473, with the two
    partners renamed to the fixture's made-up ones."""
    def far_end(name, destination):
        if re.search(r"\boakmere\b", name or "", re.IGNORECASE):
            return "oakmere"
        domain = (destination or "").rsplit("@", 1)[-1].strip().lower().split(":", 1)[0]
        for known, conn in (("vc.riverview.example", "riverview"), ("zoomcrc.com", "zoom")):
            if domain == known or domain.endswith("." + known):
                return conn
        return "other"
    far_ends = []
    if (series.get("destination_kind") or "vmr") == "external":
        row = lookup.get(int(series["external_destination_id"]))
        if row is None:
            return "other"
        far_ends.append((row["name"], row["destination"]))
    for site in json.loads(series.get("external_sites") or "[]"):
        far_ends.append((site.get("site"), site.get("destination")))
    if not far_ends:
        return "local"
    found = {far_end(n, d) for n, d in far_ends}
    for conn in ("oakmere", "riverview", "zoom"):
        if conn in found:
            return conn
    return "other"


class ConnectionTypeEquivalence(unittest.TestCase):
    """Moving the partners to config moved data, not logic (#473): over
    every mix of far ends, the configured types classify as the hardcoded
    ones did."""

    NAMES = ["Oakmere SOC 150A", "OAKMERE", "Oakmeres Hall", "Riverview 7123",
             "Partner Zoom", "", None]
    DESTS = ["712@vc.riverview.example", "712@a.vc.riverview.example:5061",
             "712@riverview.example", "5212@zoomcrc.com", "1.2@ZoomCRC.com",
             "room@example.invalid", "", None]

    def test_every_far_end_mix_classifies_as_before(self):
        far_ends = list(itertools.product(self.NAMES, self.DESTS))
        lookup = {i: {"id": i, "name": n, "destination": d}
                  for i, (n, d) in enumerate(far_ends, start=1)}
        cases = 0
        for main_id in [None, *lookup]:
            for sites in ([], [far_ends[0]], [far_ends[9], far_ends[30]], far_ends[20:23]):
                series = {"vmr_alias": "60001", "external_sites": json.dumps(
                    [{"site": n, "destination": d} for n, d in sites])}
                if main_id is not None:
                    series.update(destination_kind="external", external_destination_id=main_id)
                with self.subTest(main=main_id, sites=sites):
                    self.assertEqual(connection_type(series, lookup, CONNECTION_TYPES),
                                     _hardcoded(series, lookup))
                cases += 1
        self.assertGreater(cases, 200)


if __name__ == "__main__":
    unittest.main()
