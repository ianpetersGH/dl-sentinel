"""A class on somebody else's bridge, held in a VMR of ours (#291, spec §4).

The mirror of `test_direct_external_class.py`, and deliberately shaped like
it: where those tests pin what a direct class *loses*, these pin that a
bridged one loses nothing.

* **§4, the synthesis.** At the bell a bridged class appends one external
  site, built from its registry row, to whatever `external_sites` the series
  already carries — and otherwise dials exactly as an ordinary VMR class.
  That is the whole feature: spec §4 is emphatic that bridged mode is "not
  new machinery", it is `connect_now(external_sites=...)` (#127) pointed the
  other way.
* **The name.** `call_legs` is unique on (session, name) and
  `_valid_external_sites` raises `duplicate participant` on a clash, which
  the scheduler turns into a failed class. A class must never fail to start
  over a label, so the collisions are enumerated here and every one of them
  degrades.
* **§5's table, every row "yes".** Participant verification, quality flags,
  the Pexip dial-out fallback and the conference teardown all still work,
  because the session is an ordinary `vmr` session. Proven against a Pexip
  that is configured and answering, so a passing test cannot mean "nobody
  was asked".
* **§9 item 5, the VMR is provisioned.** The counterpart to
  `test_external_destinations.BlankAliasSkipTests`: a direct class has a
  blank alias and gets no conference; a bridged one has a real alias and
  must get one, from the same unchanged `wanted` loop.
* **The board can see it.** The synthesised participant exists in the call
  log and in the live session, and in no column — so a board built from the
  series alone renders a bridged class as its rooms and nothing else, with
  the one participant that can fail being the only one invisible. These
  tests are written from the failure: OAKMERE's Zoom refuses the dial-out, and
  the operator must be able to see which leg failed, why, and the Re-dial
  button for it.

Readiness is not re-tested here. `test_direct_external_class.py` already
pins both callers for a bridged class — the T-10 preflight and the board
both say `(external, bridged)`, and both keep the `VMR ... missing on
Pexip` reason a bridged class must keep.
"""

import json
import unittest
from datetime import timedelta
from pathlib import Path

from fixtures import make_config, make_service
from test_class_board import ScriptedCodec
from test_scheduler import TEST_DATE, TEST_DAY, SchedulingTestCase

from sentinel.config import DeviceConfig
from sentinel.constants import STATUS_OK
from sentinel.orchestrator import QUALITY_DEGRADED, QUALITY_SUSTAINED_SAMPLES
from sentinel.db import DB
from sentinel.destinations import (
    KIND_EXTERNAL,
    KIND_VMR,
    MODE_BRIDGED,
    MODE_DIRECT,
    canonical_destination,
)
from sentinel.materialize import Materializer
from sentinel.orchestrator import Orchestrator
from sentinel.teardown import teardown_participants
from sentinel.timeutil import get_zone, now_utc, store_utc
from sentinel.web import create_app

from helpers import (
    FakeAlerter,
    FakePexip,
    FakePexipConfig,
    authenticated_client,
    fast_clock,
)

# The fully-loaded CRC shape, as in the direct-mode tests: the passcode and
# host key are the fields a truncating log line eats and the fields that are
# ever actually wrong.
ZOOM_URI = "12345678901.6789..123456@zoomcrc.com"
ROOM_NAME = "OAKMERE SOC 150A"
# The class' own conference on our node. A bridged class has a real one —
# that is the entire difference from direct mode.
VMR = "12345@example.org"
COLLEGE = {"site": "University of Brightview",
           "destination": "98765432109@zoomcrc.com", "kind": "external"}


class BridgedExternalTestCase(SchedulingTestCase):
    """Rooms and clock from test_scheduler: "Room A"/"Room B", a class at
    09:00 on TEST_DATE, driven by tick() with an injected clock."""

    BELL = TEST_DAY.replace(hour=9, minute=0)

    def register(self, name=ROOM_NAME, destination=ZOOM_URI):
        return self.db.schedule.create_external_destination(name, destination)

    def bridged_series(self, dest_id=None, vmr=VMR, sites=None,
                       participants=("Room A", "Room B"), mode=MODE_BRIDGED):
        """A series bridged through a VMR of ours.

        `vmr` is a real alias, unlike the `''` a direct class stores: spec
        §4 provisions the class VMR as usual and our rooms join it.
        """
        if dest_id is None:
            dest_id = self.register()
        return self.db.schedule.insert_series(
            "OAKMERE SOC 150", vmr, "09:00", "10:00", "3", TEST_DATE, TEST_DATE,
            json.dumps(list(participants)),
            external_sites=json.dumps(sites) if sites else None,
            destination_kind=KIND_EXTERNAL, external_destination_id=dest_id,
            external_mode=mode)

    def ring(self, pexip=True):
        """Ring the bell. Only Pexip dials a bridged far end, so it is
        present unless `pexip` is False."""
        self.orch.pexip = FakePexipConfig() if pexip else None
        sched = self.scheduler()
        self.clock = self.BELL
        sched.tick()
        return sched

    def sites_dialled(self):
        self.assertEqual(len(self.orch.external_sites), 1,
                         self.orch.external_sites)
        return self.orch.external_sites[0]


class BridgedSynthesisTests(BridgedExternalTestCase):
    """The bell (#291, spec §4)."""

    BRIDGE = {"site": ROOM_NAME, "destination": ZOOM_URI,
              "kind": KIND_EXTERNAL}

    def test_the_bridge_is_dialled_into_the_class_vmr(self):
        occ = self.occurrence(self.bridged_series())
        self.ring()

        self.assertEqual(self.sites_dialled(), [self.BRIDGE])
        self.assertEqual(self.status_of(occ), "active")

    def test_the_rooms_join_our_conference_not_the_bridge(self):
        # Bridged mode's whole shape in one assertion: the codecs dial the
        # class VMR, and the far end is a participant Pexip pulls in.
        self.occurrence(self.bridged_series())
        self.ring()
        self.assertEqual(self.orch.connects, [(["Room A", "Room B"], VMR)])

    def test_the_class_is_not_declared_to_be_on_an_external_bridge(self):
        # The mechanical fact the whole mode rests on:
        # `_valid_external_sites` drops *every* external site when the kind
        # is KIND_EXTERNAL, because there is then no conference of ours to
        # dial anyone into. resolve_series_destination answers KIND_VMR for
        # a bridged class precisely so its sites survive that guard, and the
        # scheduler passes None so connect_now classifies the alias as it
        # always did. If this ever asserts KIND_EXTERNAL, the synthesised
        # site above is being built and then silently thrown away.
        self.occurrence(self.bridged_series())
        self.ring()
        self.assertEqual(self.orch.destination_kinds, [None])

    def test_with_no_pexip_the_bridge_is_not_dialled_and_says_why(self):
        # #569: only Pexip dials a bridged far end. Without it the rooms
        # still join, and the alert names the fix rather than a lost site.
        occ = self.occurrence(self.bridged_series())
        self.ring(pexip=False)

        self.assertEqual(self.sites_dialled(), [])
        self.assertEqual(self.orch.connects, [(["Room A", "Room B"], VMR)])
        self.assertEqual(self.status_of(occ), "active")
        self.assertIn("Class Bridge Not Dialled", self.alerter.titles())
        message = next(m for t, m, *_ in self.alerter.alerts
                       if t == "Class Bridge Not Dialled")
        self.assertIn("no Pexip is configured", message)
        self.assertIn(ZOOM_URI, message)
        self.assertIn("direct", message)

    def test_the_passcode_and_host_key_reach_pexip_intact(self):
        self.occurrence(self.bridged_series())
        self.ring()
        self.assertIn(".6789..123456", self.sites_dialled()[0]["destination"])

    def test_the_bridge_is_labelled_external_not_left_to_classify(self):
        # The registry is generic (spec §2): a partner SIP bridge is not
        # zoomcrc.com and classify() would call it one of ours.
        self.occurrence(self.bridged_series(
            self.register(destination="soc150@bridge.oakmere.edu")))
        self.ring()
        self.assertEqual(self.sites_dialled(),
                         [{"site": ROOM_NAME,
                           "destination": "soc150@bridge.oakmere.edu",
                           "kind": KIND_EXTERNAL}])

    # -- alongside the colleges (#122/#127) ----------------------------

    def test_a_junction_college_and_the_bridge_both_dial(self):
        # The two directions in one class, which is the case that must not
        # be broken: the college dials into our VMR, and Pexip dials the
        # OAKMERE bridge out into the same conference.
        self.occurrence(self.bridged_series(sites=[COLLEGE]))
        self.ring()
        self.assertEqual(self.sites_dialled(), [COLLEGE, self.BRIDGE])

    def test_an_unreadable_site_list_still_dials_the_bridge(self):
        series_id = self.bridged_series()
        self.db.conn.execute(
            "UPDATE series SET external_sites = 'not json' WHERE id = ?",
            (series_id,))
        self.occurrence(series_id)
        self.ring()
        self.assertEqual(self.sites_dialled(), [self.BRIDGE])

    def test_the_bridge_is_not_dialled_twice(self):
        # A DL Junction import answers a course's host site with a
        # registered destination and freezes the string onto the series
        # (spec §7), so the same bridge can legitimately arrive from both
        # sources. Dialling one Zoom meeting into one conference twice puts
        # the far end in the room against itself.
        already = {"site": "OAKMERE", "destination": ZOOM_URI,
                   "kind": KIND_EXTERNAL}
        self.occurrence(self.bridged_series(sites=[already]))
        self.ring()

        self.assertEqual(self.sites_dialled(), [already])

    def test_the_bridge_is_not_dialled_twice_in_another_spelling(self):
        """The same meeting, spelled the way the other entry path spells it.

        Junction's site map takes a free-text destination and the registry
        row is its own hand-entered field, so nothing normalizes the two
        against each other — `sip:`, a `:port` and a capitalised domain are
        all reachable through supported UI. A raw `==` calls every one of
        these a different bridge and dials the professor's Zoom into the
        conference beside itself.
        """
        spellings = (
            f"sip:{ZOOM_URI}",
            ZOOM_URI.upper(),
            f"{ZOOM_URI}:5060",
            f"  SIP:{ZOOM_URI}  ",
            # The builder's own tolerance, from the other end: Zoom prints
            # meeting IDs as "123 4567 8901" and people paste them so.
            "123 4567 8901.6789..123456@zoomcrc.com",
        )
        for n, spelling in enumerate(spellings):
            self.occurrence(self.bridged_series(
                dest_id=self.register(name=f"{ROOM_NAME} {n}"),
                vmr=f"1234{n}@example.org",
                sites=[{"site": "OAKMERE", "destination": spelling,
                        "kind": KIND_EXTERNAL}]))
        self.ring()

        self.assertEqual([len(sites) for sites in self.orch.external_sites],
                         [1] * len(spellings), self.orch.external_sites)

    def test_a_different_meeting_on_the_same_bridge_still_dials(self):
        # The control: canonicalising must not collapse two real meetings
        # into one, which would drop a participant silently rather than
        # duplicate one.
        other = {"site": "OAKMERE PSY 210",
                 "destination": "sip:10987654321.6789..123456@zoomcrc.com",
                 "kind": KIND_EXTERNAL}
        self.occurrence(self.bridged_series(sites=[other]))
        self.ring()
        self.assertEqual(len(self.sites_dialled()), 2, self.sites_dialled())

    def test_a_partner_bridge_is_deduplicated_too(self):
        # Not everything in the registry is Zoom (spec §2), and a partner
        # SIP bridge has no field structure to parse — so it gets the plain
        # normalisation: scheme, port and domain case, which is what the
        # two entry paths actually differ by. The user part is left alone
        # on purpose (it is case-sensitive by the RFC), so this deliberately
        # does not vary it.
        partner = "soc150@bridge.oakmere.edu"
        self.occurrence(self.bridged_series(
            self.register(destination=partner),
            sites=[{"site": "OAKMERE",
                    "destination": "sip:soc150@BRIDGE.OAKMERE.EDU:5061",
                    "kind": KIND_EXTERNAL}]))
        self.ring()
        self.assertEqual(len(self.sites_dialled()), 1, self.sites_dialled())

    # -- a column with no schema behind it ------------------------------

    def test_junk_in_the_site_list_does_not_fail_the_class(self):
        # parse_json_list returns any JSON list, and `["Forestview"]` is one.
        # Every site.get() below it then raises AttributeError, which
        # _start_occurrence turns into a failed class — for a series whose
        # rooms and bridge are both perfectly good.
        series_id = self.bridged_series()
        self.db.conn.execute(
            "UPDATE series SET external_sites = ? WHERE id = ?",
            (json.dumps(["Forestview", 7, None]), series_id))
        occ = self.occurrence(series_id)
        self.ring()

        self.assertEqual(self.status_of(occ), "active")
        self.assertEqual(self.sites_dialled(), [self.BRIDGE])

    def test_a_usable_site_beside_the_junk_still_dials(self):
        series_id = self.bridged_series()
        self.db.conn.execute(
            "UPDATE series SET external_sites = ? WHERE id = ?",
            (json.dumps(["Forestview", COLLEGE]), series_id))
        self.occurrence(series_id)
        self.ring()
        self.assertEqual(self.sites_dialled(), [COLLEGE, self.BRIDGE])

    def test_junk_does_not_fail_a_plain_vmr_class_either(self):
        # It did on main — inside _valid_external_sites rather than here,
        # but with the same outcome: a class that never dialled. The filter
        # is in _external_sites precisely so the promise its docstring makes
        # is true for every kind of class that goes through it.
        series_id = self.add_series()
        self.db.conn.execute(
            "UPDATE series SET external_sites = ? WHERE id = ?",
            (json.dumps(["Forestview"]), series_id))
        occ = self.occurrence(series_id)
        self.ring()

        self.assertEqual(self.status_of(occ), "active")
        self.assertEqual(self.orch.connects, [(["Room A", "Room B"], VMR)])
        self.assertEqual(self.sites_dialled(), [])

    # -- the modes that synthesise nothing ------------------------------

    def test_a_direct_class_synthesises_no_site(self):
        # Nothing to dial anyone into, and `_valid_external_sites` would
        # drop the site anyway — building one would only put a phantom
        # participant in the call log.
        self.occurrence(self.bridged_series(vmr="", mode=MODE_DIRECT))
        self.ring()
        self.assertEqual(self.sites_dialled(), [])

    def test_a_direct_class_still_carries_its_junction_sites_untouched(self):
        # They are dropped later, by the orchestrator, with a log line — not
        # here. Changing where that happens would change what the log says.
        self.occurrence(self.bridged_series(vmr="", mode=MODE_DIRECT,
                                            sites=[COLLEGE]))
        self.ring()
        self.assertEqual(self.sites_dialled(), [COLLEGE])

    def test_a_vmr_class_dials_exactly_as_it_did_before(self):
        self.occurrence(self.add_series())
        self.ring()
        self.assertEqual(self.orch.connects, [(["Room A", "Room B"], VMR)])
        self.assertEqual(self.sites_dialled(), [])
        self.assertEqual(self.orch.destination_kinds, [None])

    def test_a_vmr_class_with_junction_sites_is_untouched(self):
        self.occurrence(self.add_series(external_sites=[COLLEGE]))
        self.ring()
        self.assertEqual(self.sites_dialled(), [COLLEGE])

    # -- a registry row that is gone ------------------------------------

    def _orphaned(self):
        """A bridged series naming a registry id that no longer resolves.

        The DB refuses to delete a row an active series references (spec
        §2), so this is a database edited around Sentinel — but the resolver
        is total on purpose, and for a bridged class it never reads the row
        at all: it answers with the VMR alias, which is real and
        provisioned. So unlike a direct class, this one has somewhere to
        dial.
        """
        return self.occurrence(self.bridged_series(dest_id=9999))

    def test_a_missing_registry_row_does_not_take_the_rooms_off_air(self):
        # The deliberate difference from direct mode, where the same hole
        # fails the class: here the conference is real and our rooms joining
        # it is a class that half works — and an operator can finish it by
        # dialling the bridge in by hand. Failing it would throw away the
        # recoverable half.
        occ = self._orphaned()
        self.ring()

        self.assertEqual(self.orch.connects, [(["Room A", "Room B"], VMR)])
        self.assertEqual(self.status_of(occ), "active")
        self.assertEqual(self.sites_dialled(), [])

    def test_a_missing_registry_row_says_nobody_dialled_the_far_end(self):
        occ = self._orphaned()
        self.ring()

        self.assertEqual(self.alerter.titles(), ["Class Bridge Not Dialled"])
        message = self.alerter.alerts[0][1]
        self.assertIn("9999", message)
        self.assertIn("no longer registered", message)
        # The class *is* up, and an alert that reads like a failed start
        # would send the operator to the codecs instead of to Pexip.
        self.assertIn("joining the VMR", message)
        self.assertEqual(self.alerter.raised[0]["occurrence_id"], occ)
        self.assertEqual(self.alerter.raised[0]["severity"], "critical")


class BridgedSiteNameTests(BridgedExternalTestCase):
    """What the synthesised participant is called (#291, spec §4).

    The registry name is the obvious label — it is what the operator picked
    the room by and what the board and call log will show — but it is not
    unique against the rest of the class. `call_legs` is unique on (session,
    name) and `_valid_external_sites` raises `duplicate participant`, which
    `_start_occurrence` turns into a failed class. A class that never dials
    because of a *label* is the outcome none of these may produce.
    """

    def name_dialled(self):
        sites = self.sites_dialled()
        self.assertEqual(len(sites), 1, sites)
        return sites[0]["site"]

    def test_the_registry_name_is_what_the_participant_is_called(self):
        self.occurrence(self.bridged_series())
        self.ring()
        self.assertEqual(self.name_dialled(), ROOM_NAME)

    def test_a_room_of_ours_with_the_same_name_does_not_fail_the_class(self):
        self.occurrence(self.bridged_series(
            participants=("Room A", ROOM_NAME)))
        self.ring()

        self.assertEqual(self.orch.connects,
                         [(["Room A", ROOM_NAME], VMR)])
        self.assertEqual(self.name_dialled(), f"{ROOM_NAME} (2)")

    def test_a_junction_site_with_the_same_name_does_not_fail_the_class(self):
        # A different bridge that happens to share the name — the same
        # destination is skipped entirely, above.
        self.occurrence(self.bridged_series(
            sites=[{"site": ROOM_NAME, "destination": "other@zoomcrc.com",
                    "kind": KIND_EXTERNAL}]))
        self.ring()
        self.assertEqual([s["site"] for s in self.sites_dialled()],
                         [ROOM_NAME, f"{ROOM_NAME} (2)"])

    def test_it_keeps_looking_until_the_name_is_free(self):
        self.occurrence(self.bridged_series(
            participants=("Room A", ROOM_NAME, f"{ROOM_NAME} (2)")))
        self.ring()
        self.assertEqual(self.name_dialled(), f"{ROOM_NAME} (3)")

    def test_a_registry_row_with_no_name_still_dials(self):
        # NOT NULL UNIQUE and the API rejects blanks, so this should not
        # exist — but a nameless participant is refused by
        # `_valid_external_sites` exactly as hard as a duplicate one, and
        # the class would fail for it.
        dest_id = self.register()
        self.db.conn.execute(
            "UPDATE external_destinations SET name = '' WHERE id = ?",
            (dest_id,))
        self.occurrence(self.bridged_series(dest_id))
        self.ring()
        self.assertEqual(self.name_dialled(), f"external room {dest_id}")

    def test_what_the_scheduler_builds_is_what_connect_now_accepts(self):
        """The claim the suffix exists to make, checked against the real
        rule rather than against a restatement of it.

        Everything above asserts the name the scheduler chose. This asserts
        that `_valid_external_sites` — the thing that would actually have
        failed the class — takes the whole list without complaint.
        """
        self.occurrence(self.bridged_series(
            participants=("Room A", ROOM_NAME),
            sites=[{"site": f"{ROOM_NAME} (2)",
                    "destination": "other@zoomcrc.com"}]))
        self.ring()

        db = DB(Path(":memory:"))
        self.addCleanup(db.close)
        orch = Orchestrator(
            make_config(devices=[DeviceConfig(name="Room A",
                                              school="Brookside",
                                              ip="10.0.0.1")]),
            ScriptedCodec(), db, self.log.append, pexip_client=FakePexip(),
            sleep_fn=lambda s: None)
        sid = orch.connect_now(
            ["Room A"], "12345@example.org", background=False,
            external_sites=self.sites_dialled())
        self.assertEqual([leg.device_name for leg in orch.session(sid).legs
                          if leg.is_external_leg],
                         [f"{ROOM_NAME} (2)", f"{ROOM_NAME} (3)"])


class CanonicalDestinationTests(unittest.TestCase):
    """The rule the duplicate check above depends on (#291).

    Kept beside the check it exists for, because on its own
    `canonical_destination` reads like tidying and is not: every pair below
    is one professor's meeting reached by two entry paths, and calling them
    two bridges dials the far end into the conference beside itself.
    """

    def same(self, a, b):
        self.assertEqual(canonical_destination(a), canonical_destination(b),
                         f"{a!r} and {b!r} are the same far end")

    def test_a_sip_scheme_is_not_a_different_bridge(self):
        self.same(f"sip:{ZOOM_URI}", ZOOM_URI)
        self.same(f"SIP:{ZOOM_URI}", ZOOM_URI)

    def test_the_domain_is_case_insensitive_as_dns_is(self):
        self.same("12345678901@ZOOMCRC.COM", "12345678901@zoomcrc.com")
        self.same("SOC150@BRIDGE.OAKMERE.EDU", "SOC150@bridge.oakmere.edu")

    def test_a_port_is_not_a_different_bridge(self):
        self.same(f"{ZOOM_URI}:5060", ZOOM_URI)
        self.same("soc150@bridge.oakmere.edu:5061", "soc150@bridge.oakmere.edu")

    def test_surrounding_whitespace_is_not_a_different_bridge(self):
        self.same(f"  {ZOOM_URI}\n", ZOOM_URI)

    def test_a_pasted_meeting_id_matches_a_typed_one(self):
        self.same("123 4567 8901.6789..123456@zoomcrc.com", ZOOM_URI)

    def test_the_host_key_form_is_preserved_not_flattened(self):
        # Three dots, not two — the shape the module exists to protect. A
        # canonical form that lost the host key would make a host address
        # equal to a guest one and skip the dial that matters.
        self.assertNotEqual(
            canonical_destination("12345678901...123456@zoomcrc.com"),
            canonical_destination("12345678901@zoomcrc.com"))

    def test_two_different_meetings_stay_different(self):
        self.assertNotEqual(canonical_destination(ZOOM_URI),
                            canonical_destination(
                                "10987654321.6789..123456@zoomcrc.com"))

    def test_a_case_different_user_part_is_left_alone(self):
        # A SIP user part is case-sensitive by the RFC. Deciding two
        # addresses are one is the failure this function exists to prevent,
        # so it does not commit that failure itself in the name of tidiness.
        self.assertNotEqual(canonical_destination("SOC150@bridge.oakmere.edu"),
                            canonical_destination("soc150@bridge.oakmere.edu"))

    def test_a_bare_vmr_alias_is_left_alone(self):
        # destination_keys compares aliases by exact string on purpose; a
        # normalizer that disagreed with it about what "the same VMR" means
        # would be worse than none.
        self.assertEqual(canonical_destination("12345@example.org"),
                         "12345@example.org")
        self.assertEqual(canonical_destination("60001"), "60001")

    def test_nothing_in_never_raises(self):
        for junk in (None, "", "   ", 7, [], "not an address at all"):
            with self.subTest(junk=junk):
                self.assertIsInstance(canonical_destination(junk), str)


class LossyPexip(FakePexip):
    """FakePexip that also answers the media-stat calls quality sampling
    makes, so a bridged class can be shown keeping the flags a direct one
    gives up (spec §5)."""

    def __init__(self, loss):
        super().__init__()
        self.loss = loss

    def packet_loss_pct(self, obj):
        return self.loss

    def participant_media_streams(self, participant_id):
        return []


class BridgedSessionBehaviourTests(unittest.TestCase):
    """Spec §5's table for a bridged class: every row "yes".

    A real Orchestrator over a real DB with Pexip configured *and*
    answering — the point being that the Pexip-flavoured behaviours a direct
    class loses are all still reached here, on a session that is an ordinary
    `vmr` one.
    """

    BRIDGE = {"site": ROOM_NAME, "destination": ZOOM_URI,
              "kind": KIND_EXTERNAL}

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.config = make_config(dial_direction="codec", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=True),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org", auto_answer=True),
        ])
        self.codec = ScriptedCodec()
        self.alerter = FakeAlerter()
        self.pexip = FakePexip()
        self.addCleanup(self.db.close)

    def orchestrator(self, pexip=None):
        self.pexip = pexip or self.pexip
        # fast_clock, not a frozen one: the dial-out fallback and the
        # external-site verify both poll Pexip against a monotonic
        # deadline, so a clock that never moves is a test that never ends.
        sleep_fn, monotonic_fn = fast_clock()
        return Orchestrator(self.config, self.codec, self.db, lambda m: None,
                            alerter=self.alerter, pexip_client=self.pexip,
                            sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    def bridged_class(self, orch=None, rooms=("Room A", "Room B")):
        """The session the scheduler now builds for a bridged class: our
        VMR, our rooms, and the registered bridge as one external site."""
        orch = orch or self.orchestrator()
        for room in rooms:
            self.codec.set_in_call(room, room not in self.codec.dial_fails)
        return orch, orch.connect_now(list(rooms), VMR, occurrence_id=1,
                                      background=False,
                                      external_sites=[dict(self.BRIDGE)])

    def legs(self, sid):
        return {leg["device_name"]: leg for leg in self.db.calls.session_legs(sid)}

    # -- the session and its legs --------------------------------------

    def test_the_session_is_an_ordinary_vmr_session(self):
        # Everything else in this class follows from this one row: the
        # Pexip-flavoured behaviours are all guarded on the session kind.
        _orch, sid = self.bridged_class()
        row = next(s for s in self.db.calls.load_open_sessions() if s["id"] == sid)
        self.assertEqual(row["destination"], VMR)
        self.assertEqual(row["destination_kind"], KIND_VMR)

    def test_the_rooms_dial_the_vmr_and_the_bridge_is_not_theirs_to_dial(self):
        self.bridged_class()
        self.assertEqual(sorted(self.codec.dialed),
                         [("Room A", VMR), ("Room B", VMR)])

    def test_pexip_dials_the_bridge_into_the_conference(self):
        _orch, sid = self.bridged_class()
        self.assertEqual(self.pexip.dialouts, [("12345", ZOOM_URI)])
        self.assertEqual(self.legs(sid)[ROOM_NAME]["external_destination"],
                         ZOOM_URI)

    def test_the_rooms_stay_ordinary_codec_legs(self):
        _orch, sid = self.bridged_class()
        legs = self.legs(sid)
        self.assertIsNone(legs["Room A"]["external_destination"])
        self.assertIsNone(legs["Room B"]["external_destination"])

    # -- §5: participant verification ----------------------------------

    def test_pexip_verifies_the_rooms(self):
        # The direct-mode counterpart asserts 0 here. A bridged class is in
        # a conference of ours, so the node can and does confirm each room.
        _orch, sid = self.bridged_class()
        legs = self.legs(sid)
        self.assertEqual(legs["Room A"]["pexip_verified"], 1)
        self.assertEqual(legs["Room B"]["pexip_verified"], 1)

    # -- §5: quality flags ---------------------------------------------

    def test_a_bridged_class_still_reports_degraded_media(self):
        orch, sid = self.bridged_class(self.orchestrator(LossyPexip(9.0)))
        for _ in range(QUALITY_SUSTAINED_SAMPLES):
            degraded = orch.sample_quality(sid)
        self.assertEqual(sorted(degraded), ["Room A", "Room B"])
        self.assertEqual(self.legs(sid)["Room A"]["quality_flag"],
                         QUALITY_DEGRADED)

    def test_a_direct_class_reports_none(self):
        # The control, and the row §5 marks "no": nothing on our node ever
        # handed out a participant id for these legs, so there is nothing to
        # ask about.
        orch = self.orchestrator(LossyPexip(9.0))
        for room in ("Room A", "Room B"):
            self.codec.set_in_call(room, True)
        sid = orch.connect_now(["Room A", "Room B"], ZOOM_URI,
                               occurrence_id=2, background=False,
                               destination_kind=KIND_EXTERNAL)
        for _ in range(QUALITY_SUSTAINED_SAMPLES):
            self.assertEqual(orch.sample_quality(sid), [])

    # -- §5: the Pexip dial-out fallback -------------------------------

    def test_a_room_that_cannot_dial_is_pulled_in_by_pexip(self):
        # The row a direct class loses outright: nothing else can pull a
        # room into somebody else's meeting. Here the conference is ours.
        self.codec.dial_fails.add("Room A")
        _orch, sid = self.bridged_class()

        self.assertIn(("12345", "18101@example.org"), self.pexip.dialouts)

    # -- §5: teardown ---------------------------------------------------

    def test_teardown_hangs_up_the_rooms_and_ends_the_conference(self):
        orch, _sid = self.bridged_class()
        self.assertEqual(orch.teardown(_sid), [])
        self.assertEqual(sorted(n for n, _ in self.codec.disconnected),
                         ["Room A", "Room B"])
        self.assertEqual(self.pexip.conference_disconnects, ["12345"])

    def test_the_bridge_is_not_in_the_codec_hangup_list(self):
        # teardown.py filters external-site legs out per leg: there is no
        # codec at OAKMERE to command, and ending the conference is what ends
        # their call. The rooms must survive that filter.
        _orch, sid = self.bridged_class()
        self.assertEqual(
            sorted(teardown_participants(self.db, sid, fallback=[])),
            ["Room A", "Room B"])


class BridgedClassBoardTests(unittest.TestCase):
    """The synthesised participant, on the wall display (#291).

    The board builds its non-codec rows from the series' `external_sites`
    column. A bridged class' far end is synthesised at the bell and written
    to no column, so it lives only in the call log — and the failure that
    matters is precise: OAKMERE's Zoom refuses the dial-out, the session goes
    partial, the occurrence goes degraded, the alerter says "some rooms did
    not connect", and the board shows two green rooms and nothing else. The
    one participant that failed would be the only one the operator cannot
    see, cannot read an error for, and has no Re-dial button for.
    """

    TOKEN = "sekrit"
    BRIDGE = {"site": ROOM_NAME, "destination": ZOOM_URI,
              "kind": KIND_EXTERNAL}

    def setUp(self):
        self.config = make_config(timezone="America/New_York", devices=[
            DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1",
                         sip_uri="18101@example.org", auto_answer=True),
            DeviceConfig(name="Room B", school="Cedarwood", ip="10.0.0.2",
                         sip_uri="18102@example.org", auto_answer=True),
        ])
        self.service = make_service(self.config)
        self.codec = ScriptedCodec()
        self.pexip = FakePexip()
        self.service.orchestrator = self.orch = self._orchestrator()
        self.service._latest = {
            "Room A": {"status": STATUS_OK, "call_info": None},
            "Room B": {"status": STATUS_OK, "call_info": None},
        }
        self.client = authenticated_client(create_app(self.service),
                                           self.TOKEN)
        self.addCleanup(self.service.db.close)

    def _orchestrator(self):
        sleep_fn, monotonic_fn = fast_clock()
        return Orchestrator(self.config, self.codec, self.service.db,
                            lambda m: None, pexip_client=self.pexip,
                            sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    def schedule(self, sites=None, **series_kwargs):
        db = self.service.db
        start = now_utc() - timedelta(minutes=5)
        end = start + timedelta(hours=1)
        series_kwargs.setdefault("vmr_alias", VMR)
        series_id = db.schedule.insert_series(
            "OAKMERE SOC 150", series_kwargs.pop("vmr_alias"), "09:00", "10:00",
            "0,1,2,3,4,5,6", "2026-01-01", "2030-01-01",
            json.dumps(["Room A", "Room B"]),
            external_sites=json.dumps(sites) if sites else None,
            **series_kwargs)
        date = start.astimezone(
            get_zone(self.config.timezone)).strftime("%Y-%m-%d")
        db.schedule.add_occurrence(series_id, date, store_utc(start), store_utc(end))
        return db.schedule.get_occurrences(date, date)[0]["occurrence_id"]

    def bridged(self, sites=None):
        dest_id = self.service.db.schedule.create_external_destination(ROOM_NAME,
                                                                       ZOOM_URI)
        return self.schedule(sites=sites, destination_kind=KIND_EXTERNAL,
                             external_destination_id=dest_id,
                             external_mode=MODE_BRIDGED)

    def dial(self, occ_id, external_sites):
        """The bell, as the scheduler runs it: our rooms into our VMR, and
        the synthesised bridge as one external site."""
        for room in ("Room A", "Room B"):
            self.codec.set_in_call(room, True)
        sid = self.orch.connect_now(["Room A", "Room B"], VMR,
                                    occurrence_id=occ_id, background=False,
                                    external_sites=external_sites)
        self.service.db.schedule.update_occurrence_status(occ_id, "active",
                                                          session_id=sid)
        return sid

    def forget_the_live_session(self):
        """A fresh orchestrator over the same DB and deliberately no
        restore_sessions() — the board's view after a restart, where the
        call log is all there is."""
        self.service.orchestrator = self.orch = self._orchestrator()

    def legs(self):
        board = self.client.get("/api/board").get_json()
        self.assertEqual(len(board["classes"]), 1, board)
        return board["classes"][0]["legs"]

    def leg_named(self, name):
        return next((leg for leg in self.legs()
                     if leg["device_name"] == name), None)

    # -- the bridge that would not join --------------------------------

    def test_a_bridge_that_never_joined_is_visible_with_its_error(self):
        self.pexip.external_present = False     # OAKMERE's Zoom refuses us
        self.dial(self.bridged(), [dict(self.BRIDGE)])

        leg = self.leg_named(ROOM_NAME)
        self.assertIsNotNone(leg, self.legs())
        self.assertTrue(leg["external"])
        self.assertEqual(leg["leg_state"], "failed")
        self.assertIn("never joined", leg["error"] or "")

    def test_the_operator_is_offered_the_re_dial_that_would_fix_it(self):
        # redial_leg has always handled this leg; nothing rendered the
        # control.
        self.pexip.external_present = False
        self.dial(self.bridged(), [dict(self.BRIDGE)])

        action = self.leg_named(ROOM_NAME)["suggested_action"]
        self.assertEqual(action["action"], "redial")
        self.assertIn("Pexip call the site again", action["label"])

    def test_the_board_says_which_meeting_it_could_not_reach(self):
        # In full, passcode and host key included (#291): the field that is
        # wrong is always one of those two.
        self.dial(self.bridged(), [dict(self.BRIDGE)])
        self.assertEqual(self.leg_named(ROOM_NAME)["destination_label"],
                         "Zoom meeting 12345678901.6789..123456")

    def test_the_rooms_are_on_the_board_beside_it(self):
        self.dial(self.bridged(), [dict(self.BRIDGE)])
        self.assertEqual([leg["device_name"] for leg in self.legs()],
                         ["Room A", "Room B", ROOM_NAME])

    def test_it_survives_the_session_being_gone(self):
        # The restart path, and the one that has to work: the class is
        # still on air, the session object is not, and the call log is the
        # only record that the bridge was ever dialled.
        self.pexip.external_present = False
        self.dial(self.bridged(), [dict(self.BRIDGE)])
        self.forget_the_live_session()

        leg = self.leg_named(ROOM_NAME)
        self.assertIsNotNone(leg, self.legs())
        self.assertTrue(leg["external"])
        self.assertEqual(leg["leg_state"], "failed")
        self.assertEqual(leg["destination_label"],
                         "Zoom meeting 12345678901.6789..123456")

    def test_a_class_that_has_not_started_still_renders(self):
        # Before the bell there is no session and nothing has been dialled,
        # so there is no synthesised participant to show — and the board
        # must render the rooms rather than fall over looking for one.
        self.bridged()
        self.assertEqual([leg["device_name"] for leg in self.legs()],
                         ["Room A", "Room B"])

    # -- the colleges, unchanged (#127) --------------------------------

    def test_a_college_still_renders_from_the_column_before_the_bell(self):
        self.schedule(sites=[COLLEGE])
        leg = self.leg_named(COLLEGE["site"])
        self.assertIsNotNone(leg, self.legs())
        self.assertTrue(leg["external"])
        self.assertIsNone(leg["leg_state"])
        self.assertEqual(leg["destination_label"], "Zoom meeting 98765432109")

    def test_a_college_is_not_rendered_twice_once_it_has_been_dialled(self):
        # It is in the column *and* in the call log. The column wins, so
        # the row reads exactly as it did before #291.
        occ = self.schedule(sites=[COLLEGE])
        self.dial(occ, [dict(COLLEGE)])

        rows = [leg for leg in self.legs()
                if leg["device_name"] == COLLEGE["site"]]
        self.assertEqual(len(rows), 1, self.legs())
        self.assertEqual(rows[0]["destination_label"],
                         "Zoom meeting 98765432109")
        self.assertEqual(rows[0]["leg_state"], "connected")

    def test_a_column_entry_missing_its_destination_does_not_take_the_board_down(self):
        # /api/board renders every class on the wall display in one
        # response, so anything that raises inside one entry blanks the
        # whole display — for a column no schema enforces.
        self.schedule(sites=[{"site": "University of Brightview"},
                             {"destination": "1234@zoomcrc.com"}])

        leg = self.leg_named("University of Brightview")
        self.assertIsNotNone(leg, self.legs())
        self.assertIsNone(leg["destination_label"])
        # The nameless one is skipped, exactly as it always was: there is
        # no leg to key it on and nothing to call it.
        self.assertEqual(len(self.legs()), 3, self.legs())

    def test_a_college_and_a_bridge_both_render(self):
        occ = self.bridged(sites=[COLLEGE])
        self.dial(occ, [dict(COLLEGE), dict(self.BRIDGE)])
        self.assertEqual([leg["device_name"] for leg in self.legs()],
                         ["Room A", "Room B", COLLEGE["site"], ROOM_NAME])

    def test_a_plain_vmr_class_renders_exactly_as_it_did(self):
        occ = self.schedule(sites=[COLLEGE])
        self.dial(occ, [dict(COLLEGE)])
        self.assertEqual([(leg["device_name"], leg["external"])
                          for leg in self.legs()],
                         [("Room A", False), ("Room B", False),
                          (COLLEGE["site"], True)])


class BridgedVmrProvisioningTests(unittest.TestCase):
    """Spec §9 item 5, the provisioning half — and the mirror of
    `test_external_destinations.BlankAliasSkipTests`.

    `materialize`'s `wanted` loop provisions a conference for any truthy
    `vmr_alias` and consults neither `destination_kind` nor `external_mode`,
    so a bridged class is already provisioned exactly as a VMR class is and
    the loop needed no change at all for #291. That is easy to say and easy
    to break: the blank-alias skip a direct class depends on is one edit
    away from becoming a kind check, which would stop provisioning the
    conference a bridged class' rooms actually join — leaving two rooms
    dialling an alias Pexip has never heard of, at the bell, with the
    readiness check having said nothing.
    """

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.log = []
        self.addCleanup(self.db.close)

    def _series(self, name, alias, mode, dest_id):
        return self.db.schedule.insert_series(
            name, alias, "09:00", "10:00", "0", "2026-01-01", "2026-06-01",
            json.dumps(["Room A"]), destination_kind=KIND_EXTERNAL,
            external_destination_id=dest_id, external_mode=mode)

    def _sync(self):
        pexip = FakePexipConfig()
        Materializer(self.db, log_fn=self.log.append).sync_vmrs(pexip)
        return pexip

    def test_a_bridged_class_provisions_its_vmr(self):
        dest_id = self.db.schedule.create_external_destination(ROOM_NAME, ZOOM_URI)
        self._series("SOC 150A", "60001", MODE_BRIDGED, dest_id)
        self.assertEqual(self._sync().created, [("SOC 150A", ["60001"])])

    def test_the_bridge_itself_is_never_provisioned_as_a_conference(self):
        # The registry destination is somebody else's address. Asking our
        # node to create a conference aliased to a Zoom CRC URI is the
        # nonsense a "provision the destination" reading would produce.
        dest_id = self.db.schedule.create_external_destination(ROOM_NAME, ZOOM_URI)
        self._series("SOC 150A", "60001", MODE_BRIDGED, dest_id)
        created = self._sync().created
        self.assertNotIn(ZOOM_URI, [a for _n, aliases in created
                                    for a in aliases])

    def test_a_direct_class_beside_it_still_provisions_nothing(self):
        dest_id = self.db.schedule.create_external_destination(ROOM_NAME, ZOOM_URI)
        self._series("SOC 150A", "60001", MODE_BRIDGED, dest_id)
        self._series("SOC 202B", "", MODE_DIRECT, dest_id)
        self.assertEqual(self._sync().created, [("SOC 150A", ["60001"])])


if __name__ == "__main__":
    unittest.main()
