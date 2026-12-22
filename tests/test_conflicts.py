"""Conflicts over *destination keys* rather than a VMR alias (#291, spec
§6 and §8 traps 1-3).

A class can now be held on somebody else's bridge, and `series.vmr_alias`
stayed NOT NULL — so a direct-external series stores `''` there. Comparing
that raw column broke in both directions at once, which is why the two
functions get their own class below:

* `find_conflict` had **no** blank guard, so `'' == ''` made every
  direct-external series collide with every other one (trap 1).
* `find_occurrence_conflict` had one, so a direct-external class collided
  with nothing and two OAKMERE classes could each extend over the other
  (trap 2).

A booking claims a *set* of keys because a bridged class holds a conference
of ours and the far end's bridge at once, and §6 blocks two classes sharing
either. `BridgedDestinationTests` is the class that pins both halves.

The last class covers what makes any of it possible: the occurrence
projection selects the destination columns, so an occurrence row still
knows what its series is held on (trap 3).

Back-compatibility is load-bearing throughout. web.py, CSV import and DL
Junction import call these functions with a bare `vmr_alias` and were not
touched by this change, so every VMR series must produce the identical
verdict and the identical wording it did before.
"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sentinel.conflicts import find_conflict, find_occurrence_conflict
from sentinel.db import DB
from sentinel.destinations import (
    KIND_EXTERNAL,
    KIND_VMR,
    MODE_BRIDGED,
    MODE_DIRECT,
    destination_keys,
)

ZOOM = "12345678901.4321..987654@zoomcrc.com"
DATE = "2026-09-14"


class DestinationKeysTests(unittest.TestCase):
    """The tokens the whole comparison turns on: what a series *occupies*."""

    def test_a_vmr_series_keys_on_its_alias(self):
        self.assertEqual(destination_keys({"vmr_alias": "7001"}),
                         {"vmr:7001"})

    def test_a_row_that_predates_the_columns_reads_as_a_vmr_class(self):
        # Not hypothetical: CSV import builds dicts like this for rows
        # earlier in the same file, and every series in a deployed database
        # was written before these columns existed.
        self.assertEqual(
            destination_keys({"vmr_alias": "7001", "name": "Algebra 2"}),
            {"vmr:7001"})

    def test_a_direct_external_series_keys_on_the_registry_row_only(self):
        """No conference of ours is provisioned, so there is nothing on
        Pexip for it to claim."""
        self.assertEqual(destination_keys({
            "vmr_alias": "", "destination_kind": KIND_EXTERNAL,
            "external_destination_id": 5, "external_mode": MODE_DIRECT,
        }), {"ext:5"})

    def test_a_blank_alias_claims_nothing(self):
        """The heart of trap 1. `''` must not produce `'vmr:'`, which would
        compare equal to itself exactly as `''` did."""
        self.assertEqual(destination_keys({"vmr_alias": ""}), set())
        self.assertEqual(destination_keys({"vmr_alias": None}), set())
        self.assertEqual(destination_keys({}), set())

    def test_an_empty_key_set_is_falsy(self):
        """Every call site's guard rests on this."""
        self.assertFalse(destination_keys({"vmr_alias": ""}))

    def test_an_external_series_with_no_registry_row_claims_nothing(self):
        # The row was deleted out from under it, or was never set. The class
        # dials nothing, so it cannot double-book anything — and refusing
        # some *other* class over it would spread one broken row outwards.
        self.assertEqual(destination_keys({
            "vmr_alias": "", "destination_kind": KIND_EXTERNAL,
            "external_destination_id": None,
        }), set())

    def test_a_string_id_keys_the_same_as_an_integer_one(self):
        # sqlite hands back 7; a form field, a JSON body and a CSV cell all
        # hand back "7". Keys that told them apart would let the same room
        # be booked twice.
        self.assertEqual(
            destination_keys({"destination_kind": KIND_EXTERNAL,
                              "external_destination_id": "7"}),
            destination_keys({"destination_kind": KIND_EXTERNAL,
                              "external_destination_id": 7}))

    def test_an_id_that_is_not_a_number_is_still_a_key(self):
        # Nothing writes one, but a hand-edited row or a malformed body
        # could. Keying it verbatim keeps it comparable to itself, where
        # dropping it would silently exempt the class from the check.
        self.assertEqual(
            destination_keys({"destination_kind": KIND_EXTERNAL,
                              "external_destination_id": "OAKMERE"}),
            {"ext:OAKMERE"})

    def test_the_two_namespaces_cannot_meet(self):
        """An operator with VMR alias 7001 and registry row 7001 has two
        bookings of two different things."""
        self.assertEqual(
            destination_keys({"vmr_alias": "7001"})
            & destination_keys({"destination_kind": KIND_EXTERNAL,
                                "external_destination_id": 7001}),
            set())

    def test_a_bridged_series_claims_its_conference_and_its_bridge(self):
        """Bridged mode provisions a real VMR our rooms join *and* has
        Pexip dial the far end out into it (spec §4). Both are exclusive,
        so both are claimed — a single key would have to give one up."""
        self.assertEqual(destination_keys({
            "vmr_alias": "7001", "destination_kind": KIND_EXTERNAL,
            "external_destination_id": 5, "external_mode": MODE_BRIDGED,
        }), {"vmr:7001", "ext:5"})

    def test_a_bridged_series_missing_one_half_still_claims_the_other(self):
        self.assertEqual(destination_keys({
            "vmr_alias": "", "destination_kind": KIND_EXTERNAL,
            "external_destination_id": 5, "external_mode": MODE_BRIDGED,
        }), {"ext:5"})

    def test_a_direct_class_with_a_stale_alias_still_claims_it(self):
        """Agreement with `materialize`, not a shape anything writes.

        `materialize.py:172` provisions a conference for any truthy
        `vmr_alias` and never consults the kind or the mode, so a
        direct-external row carrying a non-blank alias really does get a
        conference on Pexip. Gating this on the mode instead of the alias
        would say that class occupies only its bridge, and an ordinary VMR
        class could then be booked into the same conference at the same
        time — allowed here, refused on `origin/main`. Spec §2 says a
        direct class stores `''` and nothing writes this row; the rule is
        correct either way regardless.
        """
        self.assertEqual(destination_keys({
            "vmr_alias": "7001", "destination_kind": KIND_EXTERNAL,
            "external_destination_id": 5, "external_mode": MODE_DIRECT,
        }), {"vmr:7001", "ext:5"})

    def test_an_alias_is_not_trimmed(self):
        # Today's check is `vmr_alias == s["vmr_alias"]` exactly. Stripping
        # here would make '7001 ' newly collide with '7001' — a behaviour
        # change smuggled in under a bug fix.
        self.assertEqual(
            destination_keys({"vmr_alias": "7001 "})
            & destination_keys({"vmr_alias": "7001"}),
            set())


def _series(series_id, name, vmr_alias="", participants=("Room A",),
            start="09:00", end="10:00", **destination):
    """One row shaped as find_conflict reads them."""
    row = {
        "id": series_id, "name": name, "vmr_alias": vmr_alias,
        "start_time": start, "end_time": end, "days_of_week": "0,1,2,3,4",
        "start_date": "2026-09-01", "end_date": "2026-12-20",
        "participants": json.dumps(list(participants)),
    }
    row.update(destination)
    return row


def _external(series_id, name, dest_id, **kwargs):
    return _series(series_id, name, vmr_alias="",
                   destination_kind=KIND_EXTERNAL,
                   external_destination_id=dest_id,
                   external_mode=MODE_DIRECT, **kwargs)


def _bridged(series_id, name, dest_id, vmr_alias="7001", **kwargs):
    return _series(series_id, name, vmr_alias=vmr_alias,
                   destination_kind=KIND_EXTERNAL,
                   external_destination_id=dest_id,
                   external_mode=MODE_BRIDGED, **kwargs)


def _check(existing, vmr_alias="", participants=("Room Z",),
           start="09:00", end="10:00", destination_keys=None):
    """find_conflict for one 09:00-10:00 class over the same weeks."""
    return find_conflict(
        existing, None, vmr_alias, start, end, "0,1,2,3,4", "2026-09-01",
        "2026-12-20", list(participants), destination_keys=destination_keys)


class FindConflictTests(unittest.TestCase):
    """Trap 1: over-reporting. Every direct-external series collided with
    every other one, on a column none of them use."""

    def test_two_zoom_classes_on_different_rooms_do_not_conflict(self):
        self.assertIsNone(_check([_external(1, "OAKMERE SOC 150A", dest_id=5)],
                                 destination_keys={"ext:6": None}))

    def test_two_zoom_classes_on_different_rooms_do_not_conflict_via_alias(self):
        """The same case reached the way an un-updated caller reaches it:
        with a bare blank `vmr_alias` and no keys at all. This is the live
        bug — before the fix, `'' == ''` refused the class outright."""
        self.assertIsNone(_check([_external(1, "OAKMERE SOC 150A", dest_id=5)],
                                 vmr_alias=""))

    def test_two_classes_on_one_zoom_room_conflict(self):
        conflict = _check(
            [_external(1, "OAKMERE SOC 150A", dest_id=5)],
            destination_keys={"ext:5": "External room OAKMERE SOC 150A"})
        self.assertEqual(
            conflict,
            "Conflict: External room OAKMERE SOC 150A is already used by "
            "series 'OAKMERE SOC 150A' at this time.")

    def test_a_zoom_conflict_never_says_vmr(self):
        """An operator told "VMR alias is already used" for a Zoom class
        goes looking on Pexip for a conference that does not exist."""
        conflict = _check([_external(1, "OAKMERE SOC 150A", dest_id=5)],
                          destination_keys={"ext:5": None})
        self.assertNotIn("VMR", conflict)
        self.assertIn("External room 5", conflict)

    def test_zoom_classes_sharing_a_room_still_report_the_room(self):
        """Trap 1 masked this: the bogus destination collision returned
        first, so the real reason — the codec is booked — was never
        reported."""
        conflict = _check([_external(1, "OAKMERE SOC 150A", dest_id=5,
                                     participants=("Room A",))],
                          destination_keys={"ext:6": None},
                          participants=["Room A"])
        self.assertEqual(
            conflict,
            "Conflict: Rooms Room A are already scheduled in series "
            "'OAKMERE SOC 150A' at this time.")

    def test_a_vmr_class_and_a_zoom_class_do_not_collide(self):
        self.assertIsNone(_check([_external(1, "OAKMERE SOC 150A",
                                            dest_id=7001)],
                                 vmr_alias="7001"))

    def test_a_stale_alias_on_a_zoom_class_still_blocks_a_vmr_class(self):
        """The consequence of keying the alias rather than the mode: a
        malformed row keeps the guard instead of silently dropping it. See
        DestinationKeysTests for why `materialize` makes this the right
        answer even though nothing writes such a row.
        """
        conflict = _check(
            [_series(1, "Misconfigured OAKMERE", vmr_alias="7001",
                     destination_kind=KIND_EXTERNAL,
                     external_destination_id=5,
                     external_mode=MODE_DIRECT)],
            vmr_alias="7001")
        self.assertEqual(
            conflict,
            "Conflict: VMR alias 7001 is already used by series "
            "'Misconfigured OAKMERE' at this time.")

    def test_a_bare_key_set_is_accepted_and_named_from_the_key(self):
        """A caller with keys but no better name for them than this module
        can derive."""
        conflict = _check([_external(1, "OAKMERE SOC 150A", dest_id=5)],
                          destination_keys={"ext:5"})
        self.assertEqual(
            conflict,
            "Conflict: External room 5 is already used by series "
            "'OAKMERE SOC 150A' at this time.")


class BridgedDestinationTests(unittest.TestCase):
    """A bridged class occupies two exclusive things at once, and spec §6
    blocks a second class on either of them.

    A singular key forced a choice between two holes: name only the alias
    and two bridged classes share one OAKMERE meeting, name only the bridge
    and a bridged class shares a conference with an ordinary VMR class.
    The set closes both, and these are the tests that say so.
    """

    def bridged_subject(self, dest_id=5, alias="7001"):
        return {f"vmr:{alias}": f"VMR alias {alias}",
                f"ext:{dest_id}": "External room OAKMERE SOC 150A"}

    def test_two_bridged_classes_on_one_bridge_conflict(self):
        """Otherwise Pexip dials the same professor's Zoom out into two
        conferences, with the district's rooms split across them."""
        conflict = _check([_bridged(1, "OAKMERE SOC 150B", dest_id=5,
                                    vmr_alias="7002")],
                          destination_keys=self.bridged_subject())
        self.assertEqual(
            conflict,
            "Conflict: External room OAKMERE SOC 150A is already used by "
            "series 'OAKMERE SOC 150B' at this time.")

    def test_a_bridged_class_and_a_vmr_class_conflict_on_the_alias(self):
        """The hole the other single-key choice would have opened: two
        classes landing in one conference."""
        conflict = _check([_series(1, "Algebra 2", vmr_alias="7001")],
                          destination_keys=self.bridged_subject())
        self.assertEqual(
            conflict,
            "Conflict: VMR alias 7001 is already used by series "
            "'Algebra 2' at this time.")

    def test_a_bridged_class_and_a_direct_class_conflict_on_the_bridge(self):
        """One class dials OAKMERE from each codec, the other has Pexip dial
        it. The room at the far end is equally in use either way."""
        conflict = _check([_external(1, "OAKMERE SOC 150B", dest_id=5)],
                          destination_keys=self.bridged_subject())
        self.assertEqual(
            conflict,
            "Conflict: External room OAKMERE SOC 150A is already used by "
            "series 'OAKMERE SOC 150B' at this time.")

    def test_a_vmr_subject_still_collides_with_a_bridged_class(self):
        """The same collision reached from the other side, through the
        default a caller that never heard of #291 supplies."""
        conflict = _check([_bridged(1, "Bridged OAKMERE", dest_id=5,
                                    vmr_alias="7001")],
                          vmr_alias="7001")
        self.assertEqual(
            conflict,
            "Conflict: VMR alias 7001 is already used by series "
            "'Bridged OAKMERE' at this time.")

    def test_a_bridged_class_sharing_neither_is_no_obstacle(self):
        self.assertIsNone(_check([_bridged(1, "Other OAKMERE", dest_id=6,
                                           vmr_alias="7002")],
                                 destination_keys=self.bridged_subject()))

    def test_a_collision_on_both_names_the_same_one_every_time(self):
        """Two bridged classes on one conference *and* one bridge. Sorted
        and first, so the message does not vary run to run — and `ext:`
        sorts first, which is the more surprising half to be told about."""
        others = [_bridged(1, "OAKMERE SOC 150B", dest_id=5, vmr_alias="7001")]
        messages = {_check(others,
                           destination_keys=self.bridged_subject())
                    for _ in range(8)}
        self.assertEqual(
            messages,
            {"Conflict: External room OAKMERE SOC 150A is already used by "
             "series 'OAKMERE SOC 150B' at this time."})


class FindConflictBackCompatTests(unittest.TestCase):
    """web.py, CSV import and DL Junction import were not edited by #291.
    Their verdicts and their wording must be exactly what they were."""

    def test_a_shared_alias_still_conflicts_with_the_same_words(self):
        conflict = _check([_series(1, "Algebra 2", vmr_alias="7001")],
                          vmr_alias="7001")
        self.assertEqual(
            conflict,
            "Conflict: VMR alias 7001 is already used by series "
            "'Algebra 2' at this time.")

    def test_distinct_aliases_still_do_not_conflict(self):
        self.assertIsNone(_check([_series(1, "Algebra 2", vmr_alias="7001")],
                                 vmr_alias="7002"))

    def test_a_shared_room_still_conflicts_with_the_same_words(self):
        conflict = _check([_series(1, "Algebra 2", vmr_alias="7001",
                                   participants=("Room A", "Room B"))],
                          vmr_alias="7002", participants=["Room B"])
        self.assertEqual(
            conflict,
            "Conflict: Rooms Room B are already scheduled in series "
            "'Algebra 2' at this time.")

    def test_a_non_overlapping_time_is_still_no_conflict(self):
        self.assertIsNone(
            _check([_series(1, "Algebra 2", vmr_alias="7001",
                            start="10:00", end="11:00")],
                   vmr_alias="7001"))


def _occ(occurrence_id, name, vmr_alias="", start="09:00",
         participants=("Room A",), **destination):
    row = {
        "occurrence_id": occurrence_id, "name": name, "vmr_alias": vmr_alias,
        "start_time": start, "ended_at": None,
        "participants": json.dumps(list(participants)),
    }
    row.update(destination)
    return row


class FindOccurrenceConflictTests(unittest.TestCase):
    """Trap 2: the same cause, the opposite failure. This function already
    guarded on a truthy alias, so a direct-external class conflicted with
    *nothing* — two OAKMERE classes could each be extended over the other."""

    def setUp(self):
        base = datetime(2026, 9, 14, 13, 0, tzinfo=timezone.utc)
        self.windows = {
            1: (base, base + timedelta(hours=1)),
            2: (base, base + timedelta(hours=1)),
        }
        self.from_utc = base + timedelta(minutes=30)
        self.to_utc = base + timedelta(minutes=45)

    def find(self, occurrences, vmr_alias="", participants=("Room Z",),
             destination_keys=None):
        return find_occurrence_conflict(
            occurrences, occurrence_id=99, vmr_alias=vmr_alias,
            participants=list(participants), from_utc=self.from_utc,
            to_utc=self.to_utc,
            window_fn=lambda row: self.windows[row["occurrence_id"]],
            destination_keys=destination_keys)

    def test_two_classes_on_one_zoom_room_now_conflict(self):
        """The behaviour the fix creates, not one it restores: before #291
        this returned None and both extensions were allowed."""
        conflict = self.find(
            [_occ(1, "OAKMERE SOC 150A", destination_kind=KIND_EXTERNAL,
                  external_destination_id=5, external_mode=MODE_DIRECT)],
            destination_keys={"ext:5": "External room OAKMERE SOC 150A"})
        self.assertEqual(
            conflict,
            "External room OAKMERE SOC 150A is already booked by "
            "'OAKMERE SOC 150A' at 09:00")

    def test_two_classes_on_different_zoom_rooms_do_not_conflict(self):
        self.assertIsNone(self.find(
            [_occ(1, "OAKMERE SOC 150A", destination_kind=KIND_EXTERNAL,
                  external_destination_id=5, external_mode=MODE_DIRECT)],
            destination_keys={"ext:6": None}))

    def test_a_bridged_neighbour_blocks_on_its_bridge(self):
        conflict = self.find(
            [_occ(1, "Bridged OAKMERE", vmr_alias="7002",
                  destination_kind=KIND_EXTERNAL,
                  external_destination_id=5, external_mode=MODE_BRIDGED)],
            destination_keys={"ext:5": "External room OAKMERE SOC 150A"})
        self.assertEqual(
            conflict,
            "External room OAKMERE SOC 150A is already booked by "
            "'Bridged OAKMERE' at 09:00")

    def test_a_bridged_neighbour_blocks_on_its_conference(self):
        conflict = self.find(
            [_occ(1, "Bridged OAKMERE", vmr_alias="7001",
                  destination_kind=KIND_EXTERNAL,
                  external_destination_id=5, external_mode=MODE_BRIDGED)],
            vmr_alias="7001")
        self.assertEqual(
            conflict,
            "VMR alias 7001 is already booked by 'Bridged OAKMERE' at 09:00")

    def test_a_blank_alias_still_claims_nothing(self):
        """The guard that was right for the wrong reason stays right: an
        occurrence with no destination at all is not in the way."""
        self.assertIsNone(self.find([_occ(1, "Mystery class")]))

    def test_a_shared_alias_still_conflicts_with_the_same_words(self):
        conflict = self.find([_occ(1, "Algebra 2", vmr_alias="7001")],
                             vmr_alias="7001")
        self.assertEqual(
            conflict,
            "VMR alias 7001 is already booked by 'Algebra 2' at 09:00")

    def test_a_shared_room_still_conflicts_with_the_same_words(self):
        conflict = self.find([_occ(1, "Algebra 2", vmr_alias="7001",
                                   participants=("Room Z",))],
                             vmr_alias="7002")
        self.assertEqual(
            conflict, "Room Z is booked for 'Algebra 2' at 09:00")

    def test_a_finished_class_is_still_not_in_the_way(self):
        self.assertIsNone(self.find(
            [_occ(1, "OAKMERE SOC 150A", ended_at="2026-09-14T13:50:00Z",
                  destination_kind=KIND_EXTERNAL,
                  external_destination_id=5, external_mode=MODE_DIRECT)],
            destination_keys={"ext:5": None}))


class OccurrenceProjectionTests(unittest.TestCase):
    """Trap 3: `OCC_SELECT` must carry the destination columns, or every
    reader downstream — the scheduler at the bell, the board, the extend
    check — silently sees an ordinary VMR class."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.dest_id = self.db.schedule.create_external_destination("OAKMERE SOC 150A",
                                                                    ZOOM)

    def occurrence(self, **destination):
        series_id = self.db.schedule.insert_series(
            "SOC 150A", destination.pop("vmr_alias", ""), "09:00", "10:00",
            "0,1,2,3,4,5,6", DATE, DATE, json.dumps(["Room A"]),
            **destination)
        self.db.schedule.add_occurrence(series_id, DATE)
        return next(r for r in self.db.schedule.get_occurrences(DATE, DATE)
                    if r["series_id"] == series_id)

    def test_an_occurrence_carries_its_series_destination(self):
        row = self.occurrence(destination_kind=KIND_EXTERNAL,
                              external_destination_id=self.dest_id,
                              external_mode=MODE_DIRECT)
        self.assertEqual(row["destination_kind"], KIND_EXTERNAL)
        self.assertEqual(row["external_destination_id"], self.dest_id)
        self.assertEqual(row["external_mode"], MODE_DIRECT)

    def test_the_keys_of_an_occurrence_name_the_bridge(self):
        row = self.occurrence(destination_kind=KIND_EXTERNAL,
                              external_destination_id=self.dest_id,
                              external_mode=MODE_DIRECT)
        self.assertEqual(destination_keys(row), {f"ext:{self.dest_id}"})

    def test_a_bridged_occurrence_carries_both_halves(self):
        row = self.occurrence(vmr_alias="7001",
                              destination_kind=KIND_EXTERNAL,
                              external_destination_id=self.dest_id,
                              external_mode=MODE_BRIDGED)
        self.assertEqual(destination_keys(row),
                         {"vmr:7001", f"ext:{self.dest_id}"})

    def test_a_vmr_occurrence_still_reads_as_a_vmr_class(self):
        row = self.occurrence(vmr_alias="7001")
        self.assertEqual(row["destination_kind"], KIND_VMR)
        self.assertIsNone(row["external_destination_id"])
        self.assertIsNone(row["external_mode"])
        self.assertEqual(destination_keys(row), {"vmr:7001"})

    def test_every_occurrence_read_carries_the_columns(self):
        """All four projections come off the one constant, so this is a
        guard on it staying the one constant."""
        row = self.occurrence(destination_kind=KIND_EXTERNAL,
                              external_destination_id=self.dest_id,
                              external_mode=MODE_DIRECT)
        occ_id = row["occurrence_id"]
        self.db.schedule.update_occurrence_status(occ_id, "active")
        reads = [
            self.db.calls.occurrence_detail(occ_id),
            next(r for r in self.db.schedule.get_pending_occurrences_for_day(DATE)
                 if r["occurrence_id"] == occ_id),
            next(r for r in self.db.schedule.get_stale_occurrences("2099-01-01")
                 if r["occurrence_id"] == occ_id),
        ]
        for read in reads:
            self.assertEqual(destination_keys(read),
                             {f"ext:{self.dest_id}"})


if __name__ == "__main__":
    unittest.main()
