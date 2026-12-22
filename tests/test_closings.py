"""The school-closings watcher (#535), shadow only: parsing, the exact-name
map, sighting lifecycle, verdicts and impact, alerts, the safety rules, the
API and the MCP tools. No test reaches the network: every watcher here has
a fake transport, and tests/helpers.py refuses any other.

Every district, school and place name here and in fixtures/closings is made
up (#473). The production name map and source list stay in
sentinel/closings until #474 moves them, so this module swaps in its own map
(FAKE_*) for its whole run."""

import io
import json
import socket
import ssl
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

from fixtures import add_occurrence, make_config, make_service, room
from helpers import TEST_API_TOKEN, TEST_CSRF_TOKEN, authenticated_client
from sentinel import closures, http
from sentinel.closings import names, parse
from sentinel.closings.decide import fold, impact, schedule_rows
from sentinel.closings.sources import (BY_ID, TV_LISTING_EXPECTED, KIND_CONFIRM,
                                       PARENTSQUARE, SOURCES, Source)
from sentinel.closings.watcher import (MAX_RESPONSE_BYTES, ClosingsWatcher,
                                       error_class)
from sentinel.config import ClosingsConfig, load_config
from sentinel.db import DB
from sentinel.mcp_adapter import TOOL_SPECS, MCPServer
from sentinel.web import create_app

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "closings"
TZ = ZoneInfo("America/New_York")
THURSDAY = date(2026, 11, 12)
FRIDAY = date(2026, 11, 13)

NEWS_NORTH = BY_ID["news_north"].url
TV_WEST_COUNTY = BY_ID["tv_west_county"].url
TV_CENTRAL_COUNTY = BY_ID["tv_central_county"].url

# The made-up map: Sentinel district -> exact source names.
FAKE_DISTRICT_NAMES = {
    "Applegate": ["Applegate CSD"],
    "Brookhaven": ["Brookhaven CSD"],
    "Centerville Valley": ["Centerville Valley CSD"],
    "Eastlake": ["Eastlake CSD"],
    "Glenhaven": ["Glenhaven CSD"],
    "Hilltop": ["Hilltop-Lakeshore CSD"],
    "Mapleview": ["Mapleview CSD"],
    "Northview": ["Northview CSD"],
    "Oakview": ["Oakview CSD"],
    "Pinewood": ["Pinewood CSD"],
    "Riverside": ["Riverside CSD"],
    "South Pinehurst": ["South Pinehurst CSD"],
    "Southwood": ["Southwood CSD"],
    "Westwood": ["Westwood CSD"],
    "Zephyr Valley": ["Zephyr Valley CSD"],
    "Tech North": ["Woodland Tech Center North"],
    "Tech South": ["Woodland Tech Center South",
                   "Tech South - Woodland BOCES"],
}
FAKE_MULTI_DISTRICT_NAMES = {"Woodland BOCES": ["Tech North", "Tech South"]}
FAKE_UNCOVERED = ("Hillside", "Lakemont", "Northgate", "Pinecrest", "Summit")
# Keyed by the example county a tv_*_county source checks.
FAKE_TV_LISTING_EXPECTED = {
    "North County": ["Applegate CSD",
                     "Brookhaven CSD",
                     "Centerville Valley CSD",
                     "Woodland BOCES",
                     "Woodland Tech Center North"],
    "South County": ["Eastlake CSD",
                     "Oakview CSD",
                     "Tech South - Woodland BOCES",
                     "Woodland Tech Center South"],
    "East County": ["Glenhaven CSD",
                    "Mapleview CSD",
                    "Pinewood CSD",
                    "Westwood CSD"],
    "West County": ["Hilltop-Lakeshore CSD",
                    "Northview CSD",
                    "South Pinehurst CSD",
                    "Southwood CSD"],
    "Central County": ["Riverside CSD", "Zephyr Valley CSD"],
}
FAKE_PARENTSQUARE = Source(
    "ps_hilltop", "https://www.hilltop.example/api/popup-alerts",
    "parentsquare", cadence=PARENTSQUARE, kind=KIND_CONFIRM,
    label="Hilltop ParentSquare", district="Hilltop")

# The example map as shipped, for the one test that checks it is
# consistent with itself.
EXAMPLE_MAP = (dict(names.DISTRICT_NAMES), dict(names.MULTI_DISTRICT_NAMES),
                  dict(TV_LISTING_EXPECTED))
_PATCHES = []


def setUpModule():
    _PATCHES[:] = [
        mock.patch.dict(names.DISTRICT_NAMES, FAKE_DISTRICT_NAMES, clear=True),
        mock.patch.dict(names.MULTI_DISTRICT_NAMES, FAKE_MULTI_DISTRICT_NAMES,
                        clear=True),
        mock.patch.object(names, "UNCOVERED", FAKE_UNCOVERED),
        mock.patch.dict(TV_LISTING_EXPECTED, FAKE_TV_LISTING_EXPECTED, clear=True),
        mock.patch.dict(BY_ID, {FAKE_PARENTSQUARE.id: FAKE_PARENTSQUARE}),
    ]
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in reversed(_PATCHES):
        p.stop()


def fixture(name):
    return (FIXTURES / name).read_bytes()


def at(day, hhmm):
    """An aware UTC instant for local `hhmm` on `day`."""
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m,
                    tzinfo=TZ).astimezone(timezone.utc)


def news_feed(*entries, expires="11/13/2026"):
    """A Valley News feed body listing (name, status) pairs."""
    if not entries:
        return b"[\n    \n]"
    return json.dumps([{"orgType": "Public School/District", "closings": [
        {"status": s, "accountName": n, "expires": expires}
        for n, s in entries]}]).encode()


class FakeTransport:
    """Answers by URL: bytes, an exception to raise, or a callable. Any URL
    without an answer gets a healthy empty body for its source's shape."""

    def __init__(self):
        self.answers = {}
        self.calls = []

    def __call__(self, method, url, *, headers=None, timeout=None,
                 verify=True, data=None, max_bytes=None):
        self.calls.append((method, url, headers, verify))
        answer = self.answers.get(url)
        if answer is None:
            if "tv.example.org" in url:
                answer = fixture("tv_west_county_quiet.html")
            elif url == BY_ID["nws"].url:
                answer = b'{"type": "FeatureCollection", "features": []}'
            elif "popup-alerts" in url:
                answer = b'{"alerts": [], "districtUrl": null}'
            else:
                answer = b"[]"
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            answer = answer()
        return 200, {"Age": "12", "X-Cache": "HIT", "Set-Cookie": "x"}, answer


class FakeAlerter:
    def __init__(self):
        self.alerts = []

    def notify(self, title, message, severity=None, **_):
        self.alerts.append((title, message, severity))


# Fictional Friday schedule for the closure scenarios.
ROOMS = [
    room("Hilltop-Lakeshore DL Room", "10.1.0.1", "Hilltop"),
    room("Applegate DL Room", "10.1.0.2", "Applegate"),
    room("Southwood CSD Cart 1", "10.1.0.3", "Southwood"),
    room("South Pinehurst DL Room 1", "10.1.0.4", "South Pinehurst"),
    room("Hillside DL Room 2", "10.1.0.5", "Hillside"),
    room("Southwood DL Room 1", "10.1.0.6", "Southwood"),
    room("Northgate DL Room", "10.1.0.7", "Northgate"),
]


def seed_friday(db):
    """French 3, Applied Math, French 7, Digital Arts
    and French 1 and 2, materialized on Friday 11-13. Returns
    {name: occurrence id}."""
    s = db.schedule
    zoom3 = s.create_external_destination("French 3 Zoom", "1@zoomcrc.com")
    zoom7 = s.create_external_destination("French 7 Zoom", "2@zoomcrc.com")
    rows = [
        ("French 3", "60009", "08:00", "08:45",
         ["Hilltop-Lakeshore DL Room"], zoom3),
        ("Applied Math", "60006", "08:03", "08:49",
         ["Southwood CSD Cart 1", "South Pinehurst DL Room 1"], None),
        ("French 7", "60010", "10:10", "10:55",
         ["Hilltop-Lakeshore DL Room"], zoom7),
        ("Digital Arts", "60019", "10:18", "11:00",
         ["Hillside DL Room 2", "Southwood DL Room 1"], None),
        ("French 1 and 2", "60007", "13:05", "14:28",
         ["Applegate DL Room", "Hilltop-Lakeshore DL Room"], None),
    ]
    ids = {}
    for name, alias, start, end, rooms, dest in rows:
        extra = ({"destination_kind": "external",
                  "external_destination_id": dest,
                  "external_mode": "bridged"} if dest else {})
        sid = s.insert_series(name, alias, start, end, "0,1,2,3,4",
                              "2026-09-01", "2027-06-30", json.dumps(rooms),
                              **extra)
        add_occurrence(db, sid, FRIDAY.isoformat())
    for o in s.get_occurrences(FRIDAY.isoformat(), FRIDAY.isoformat()):
        ids[o["name"]] = o["occurrence_id"]
    return ids


def shadow_config(**closings):
    cfg = make_config(devices=[r for r in ROOMS])
    cfg.closings = ClosingsConfig(mode="shadow", **closings)
    return cfg


class WatcherCase(unittest.TestCase):
    """A watcher on an in-memory DB with a fake transport, clock and
    alerter; Friday's classes seeded."""

    def setUp(self):
        self.db = DB(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.config = shadow_config()
        self.occ = seed_friday(self.db)
        self.transport = FakeTransport()
        self.alerter = FakeAlerter()
        self.now = at(THURSDAY, "19:00")
        self.log = []
        self.watcher = self.make_watcher()

    def make_watcher(self):
        from sentinel.closings import ClosingsStore
        store = ClosingsStore(self.db)
        return ClosingsWatcher(store, self.config, self.alerter,
                               self.log.append, self.db,
                               transport=self.transport, sleep=lambda s: None,
                               clock=lambda: self.now)

    @property
    def store(self):
        return self.watcher.store

    def run_north(self, body, minutes=5):
        """One pass of Valley News North alone, `minutes` after the last."""
        self.transport.answers[NEWS_NORTH] = body
        self.watcher.run_pass([BY_ID["news_north"]])
        self.now += timedelta(minutes=minutes)

    def sightings(self):
        return self.store._rows("SELECT * FROM closing_sightings ORDER BY id")


# -- parsing ---------------------------------------------------------------

class StatusParsingTests(unittest.TestCase):
    def check(self, text, **want):
        got = parse.parse_status(text)
        for key, value in want.items():
            self.assertEqual(got[key], value, f"{text!r}: {key}")
        return got

    def test_closed_forms(self):
        self.check("Closed", status="closed", scope="district", weekday=None)
        self.check("Closed on Thursday", status="closed", weekday=3,
                   scope="district")
        self.check("Closed Monday", status="closed", weekday=0)

    def test_remote_learning_reads_as_remote(self):
        self.check("Closed, Remote Learning", status="remote",
                   scope="district")

    def test_delay_forms(self):
        self.check("Delayed 2 Hrs", status="delayed", delay_hours=2.0)
        self.check("2 Hour Delay", status="delayed", delay_hours=2.0)
        self.check("Delayed 4-1/2 Hrs", status="delayed", delay_hours=4.5)
        self.check("Delayed Until 10a", status="delayed", at_time="10:00")
        self.check("Delayed until 10:00", status="delayed", at_time="10:00")
        self.check("Delayed, Will open at 10:00 a.m.", status="delayed",
                   at_time="10:00", scope="district")

    def test_early_dismissal_forms(self):
        self.check("Closing Early 1:30p", status="early_dismissal",
                   at_time="13:30")
        self.check("Early Dismissal 1:30", status="early_dismissal",
                   at_time="13:30")

    def test_a_building_only_closing_is_closed_but_partial(self):
        body = fixture("news_west_2026-11-12.json")
        _, entries = parse.parse_news_feed(body)
        self.assertEqual(entries[0]["status"],
                         "Closed on Thursday, Southlake Middle School only")
        got = self.check(entries[0]["status"], status="closed",
                         scope="partial", weekday=3)
        verdict, _ = parse.verdict_for(got, True, THURSDAY, THURSDAY,
                                       entries[0]["expires"])
        self.assertEqual(verdict, parse.REVIEW)

    def test_every_qualifier_is_review_unless_configured_harmless(self):
        got = self.check("Delayed 2 Hrs, No AM BOCES", scope="partial")
        self.assertEqual(parse.verdict_for(got, True, FRIDAY, THURSDAY)[0],
                         parse.REVIEW)
        relaxed = parse.parse_status("Delayed 2 Hrs, No AM BOCES",
                                     harmless=["No AM BOCES"])
        self.assertEqual(relaxed["scope"], "district")

    def test_provisional_wording_is_review(self):
        for text in ("Delayed 2 Hrs, Final decision by 7:00 a.m.",
                     "Possible Delay", "Closed, Update by 6am",
                     "Monitoring conditions"):
            got = parse.parse_status(text)
            verdict, _ = parse.verdict_for(got, True, FRIDAY, THURSDAY)
            self.assertEqual(verdict, parse.REVIEW, text)

    def test_unknown_wording_is_other_and_review(self):
        got = self.check("No Transportation", status="other")
        self.assertEqual(parse.verdict_for(got, True, FRIDAY, THURSDAY)[0],
                         parse.REVIEW)

    def test_a_day_named_in_a_note_does_not_move_the_closing(self):
        got = self.check("Delayed 2 Hrs, Concert moved to Thursday",
                         weekday=None, scope="partial")
        self.assertEqual(got["delay_hours"], 2.0)

    def test_double_escaped_ampersands_are_decoded(self):
        _, entries = parse.parse_news_feed(fixture("news_east_2026-11-12.json"))
        self.assertIn("Maplehurst & Seaview", entries[0]["status"])


class AppliesDateTests(unittest.TestCase):
    def school(self, closed=()):
        return lambda d: d.weekday() < 5 and d.isoformat() not in closed

    def local(self, day, hhmm):
        return at(day, hhmm).astimezone(TZ)

    def test_a_named_day_is_the_next_such_date_on_or_after(self):
        self.assertEqual(parse.applies_date(3, self.local(THURSDAY, "09:00"),
                                            self.school()),
                         (THURSDAY, "named_day"))
        self.assertEqual(parse.applies_date(0, self.local(THURSDAY, "20:00"),
                                            self.school()),
                         (date(2026, 11, 16), "named_day"))

    def test_after_noon_is_the_next_school_day_across_a_weekend(self):
        self.assertEqual(parse.applies_date(None, self.local(FRIDAY, "18:00"),
                                            self.school()),
                         (date(2026, 11, 16), "after_noon_next_school_day"))

    def test_after_noon_skips_an_exception_day(self):
        self.assertEqual(
            parse.applies_date(None, self.local(date(2026, 11, 10), "19:00"),
                               self.school(closed={"2026-11-11"})),
            (THURSDAY, "after_noon_next_school_day"))

    def test_an_early_dismissal_posted_after_noon_is_for_that_afternoon(self):
        self.assertEqual(parse.applies_date(None, self.local(FRIDAY, "12:15"),
                                            self.school(), early_at="13:30"),
                         (FRIDAY, "early_dismissal_today"))
        # Already past its time, or posted on a day off: the next school day.
        self.assertEqual(parse.applies_date(None, self.local(FRIDAY, "14:00"),
                                            self.school(), early_at="13:30"),
                         (date(2026, 11, 16), "after_noon_next_school_day"))
        self.assertEqual(
            parse.applies_date(None, self.local(date(2026, 11, 14), "12:00"),
                               self.school(), early_at="13:30"),
            (date(2026, 11, 16), "after_noon_next_school_day"))

    def test_before_noon_is_today(self):
        self.assertEqual(parse.applies_date(None, self.local(FRIDAY, "05:30"),
                                            self.school()),
                         (FRIDAY, "today"))

    def test_expires_the_day_after_is_not_a_conflict(self):
        # The 2026-02-23 storm's entries all expired 02/24.
        got = parse.parse_status("Closed")
        self.assertEqual(parse.verdict_for(got, True, FRIDAY, THURSDAY,
                                           "11/14/2026")[0], parse.WOULD_CLOSE)
        self.assertEqual(parse.verdict_for(got, True, FRIDAY, THURSDAY,
                                           "11/13/2026")[0], parse.WOULD_CLOSE)

    def test_an_expires_further_off_is_a_conflict(self):
        got = parse.parse_status("Closed")
        verdict, reason = parse.verdict_for(got, True, FRIDAY, THURSDAY,
                                            "11/20/2026")
        self.assertEqual(verdict, parse.REVIEW)
        self.assertIn("date conflict", reason)

    def test_an_expired_or_past_entry_is_ignored(self):
        got = parse.parse_status("Closed")
        self.assertEqual(parse.verdict_for(got, True, FRIDAY, FRIDAY,
                                           "11/12/2026")[0], parse.IGNORE)
        self.assertEqual(parse.verdict_for(got, True, THURSDAY, FRIDAY)[0],
                         parse.IGNORE)


class NameMatchTests(unittest.TestCase):
    DISTRICTS = ["Applegate", "Lakemont", "Northgate", "Pinecrest", "Pinewood",
                 "Summit", "Zephyr Valley", "Westwood", "Hilltop"]

    def test_exact_names_match_their_district(self):
        lookup = names.build_lookup()
        self.assertEqual(names.match("Hilltop-Lakeshore CSD", lookup),
                         (["Hilltop"], "exact"))
        self.assertEqual(names.match("  Tech South -  Woodland BOCES ", lookup),
                         (["Tech South"], "exact"))
        self.assertEqual(names.match("Woodland BOCES",
                                     lookup), (["Tech North", "Tech South"], "exact"))

    def test_case_and_substrings_never_match(self):
        lookup = names.build_lookup()
        self.assertEqual(names.match("hilltop-lakeshore csd", lookup)[1] ==
                         "exact", False)
        self.assertNotEqual(names.match("Hilltop-Lakeshore CSD Offices",
                                        lookup)[1], "exact")

    def test_known_traps_never_match(self):
        lookup = names.build_lookup()
        for trap in ("Northgate Regional SD", "Lakemont County Technical SD",
                     "Southgate-Zephyr CSD", "Quarryview-Kingsview",
                     "Pinecrest-Skyline BOCES", "Westwood Central/Southeast SU",
                     "BOCES Summit-West Rockview", "North Summit"):
            districts, kind = names.match(trap, lookup, self.DISTRICTS)
            self.assertEqual(districts, [], trap)
            self.assertNotEqual(kind, "exact", trap)

    def test_config_names_override_a_district(self):
        lookup = names.build_lookup({"Pinecrest": ["Pinecrest CSD"]})
        self.assertEqual(names.match("Pinecrest CSD", lookup),
                         (["Pinecrest"], "exact"))

    def test_the_example_map_covers_its_own_directory_check(self):
        districts, multi, expected = EXAMPLE_MAP
        with mock.patch.dict(names.DISTRICT_NAMES, districts, clear=True), \
                mock.patch.dict(names.MULTI_DISTRICT_NAMES, multi,
                                clear=True):
            lookup = names.build_lookup()
        self.assertTrue(expected)
        for county, listed in expected.items():
            for name in listed:
                self.assertIn(names.normalize(name), lookup, county)
        for found in multi.values():
            self.assertTrue(set(found) <= set(districts))

    def test_every_tv_listing_directory_lists_our_names(self):
        for county in ("north_county", "south_county", "east_county", "west_county",
                       "central_county"):
            state, _, directory = parse.parse_tv_listing(
                fixture(f"tv_{county}_quiet.html"))
            self.assertEqual(state, parse.OK_EMPTY)
            self.assertEqual(ClosingsWatcher.directory_missing(
                BY_ID[f"tv_{county}"], directory), [], county)


class FeedParsingTests(unittest.TestCase):
    def test_an_empty_news_feed_is_a_healthy_empty(self):
        self.assertEqual(parse.parse_news_feed(b"[]"), (parse.OK_EMPTY, []))
        self.assertEqual(parse.parse_news_feed(
            fixture("news_north_2026-11-12.json"))[0], parse.OK_EMPTY)

    def test_malformed_news_feed_is_a_parse_error(self):
        for body in (b"<html>", b'{"a": 1}', b'[{"closings": [{"x": 1}]}]'):
            with self.assertRaises(parse.ParseError):
                parse.parse_news_feed(body)

    def test_the_february_storm_feed_reads_our_districts(self):
        state, entries = parse.parse_news_feed(
            fixture("news_north_active_20260223061037.json"))
        self.assertEqual(state, parse.OK_ENTRIES)
        lookup = names.build_lookup()
        matched = {names.match(e["name"], lookup)[0][0]: e["status"]
                   for e in entries if names.match(e["name"], lookup)[0]}
        self.assertEqual(matched["Hilltop"], "Closed")
        self.assertEqual(matched["Centerville Valley"], "Delayed 2 Hrs")
        self.assertNotIn("Northgate", matched)
        self.assertNotIn("Lakemont", matched)

    def test_tv_listing_quiet_page(self):
        state, entries, directory = parse.parse_tv_listing(
            fixture("tv_north_county_quiet.html"))
        self.assertEqual((state, entries), (parse.OK_EMPTY, []))
        self.assertIn("Applegate CSD", directory)
        self.assertIn("Woodland Tech Center North", directory)

    def test_tv_listing_storm_day_quiet_county(self):
        # A storm day: this county had nothing while other counties had
        # closings. Different sentence, no directory rows.
        state, entries, directory = parse.parse_tv_listing(
            fixture("tv_central_county_quiet_storm_20261113.html"))
        self.assertEqual((state, entries, directory),
                         (parse.OK_EMPTY, [], None))

    def test_tv_listing_quiet_sentence_any_case_either_wording(self):
        page = "<table><tr><td>{}</td></tr><tr><td>Applegate CSD</td></tr></table>"
        for sentence in (
                "There are currently no active closings or delays.",
                "There are no active closings or delays in Harborview County "
                "to report at this time.",
                "THERE ARE NO ACTIVE CLOSINGS OR DELAYS"):
            state, entries, directory = parse.parse_tv_listing(page.format(sentence))
            self.assertEqual((state, entries), (parse.OK_EMPTY, []), sentence)
            self.assertEqual(directory, ["Applegate CSD"], sentence)

    def test_tv_listing_without_the_quiet_sentence_and_nothing_parsed(self):
        body = fixture("tv_north_county_quiet.html").replace(
            b"There are currently no active closings or delays.", b"")
        self.assertEqual(parse.parse_tv_listing(body)[0], parse.UNPARSED_ACTIVE)

    def test_tv_listing_active_pages(self):
        state, entries, directory = parse.parse_tv_listing(
            fixture("tv_listing_active_1.html"))
        self.assertEqual(state, parse.OK_ENTRIES)
        self.assertEqual(entries, [{"name": "Riverside CSD",
                                    "status": "Delayed 2 Hrs",
                                    "expires": None}])
        self.assertIsNone(directory)
        state, entries, _ = parse.parse_tv_listing(
            fixture("tv_listing_active_2.html"))
        self.assertEqual(len(entries), 6)
        ridgemont = next(e for e in entries if e["name"] == "Mount Ridgemont CSD")
        self.assertTrue(ridgemont["status"].startswith(
            "Delayed 2 Hrs, No After School Events, Elementary Concert"))

    def test_nws_and_parentsquare(self):
        state, entries = parse.parse_nws(fixture("nws_active_2026-11-12.json"))
        self.assertEqual(state, parse.OK_ENTRIES)
        self.assertEqual(entries[0]["name"], "Winter Weather Advisory")
        self.assertEqual(parse.parse_parentsquare(
            b'{"alerts":[],"districtUrl":null}'), (parse.OK_EMPTY, []))
        state, entries = parse.parse_parentsquare(json.dumps({"alerts": [
            {"id": 1, "title": "School Closed Today",
             "message": "<p>Due to snow</p>", "link": "", "linkText": None,
             "timeSince": "1 hour ago", "forceDistrictRedirect": False}]}))
        self.assertEqual(entries[0]["name"], "School Closed Today")
        self.assertEqual(entries[0]["status"], "Due to snow")


class ErrorClassTests(unittest.TestCase):
    def test_each_failure_is_named(self):
        self.assertEqual(error_class(HTTPError("u", 503, "x", {}, None)),
                         "http_503")
        self.assertEqual(error_class(URLError(socket.gaierror(8, "x"))), "dns")
        self.assertEqual(error_class(URLError(ssl.SSLError(1, "x"))), "tls")
        self.assertEqual(error_class(URLError(socket.timeout("t"))),
                         "timeout")
        self.assertEqual(error_class(TimeoutError()), "timeout")
        self.assertEqual(error_class(URLError(ConnectionRefusedError())),
                         "connect")
        self.assertEqual(error_class(ValueError("x")), "other")


# -- the watcher --------------------------------------------------------------

class SightingLifecycleTests(WatcherCase):
    def test_appear_repeat_survive_a_failure_then_disappear(self):
        hilltop = news_feed(("Hilltop-Lakeshore CSD", "Closed"))
        self.run_north(hilltop)
        self.run_north(hilltop)
        [s] = self.sightings()
        self.assertEqual((s["seen_count"], s["gone_at_utc"]), (2, None))
        self.assertEqual((s["district"], s["match_kind"], s["verdict"],
                          s["applies_date"], s["date_basis"]),
                         ("Hilltop", "exact", "would_close", "2026-11-13",
                          "after_noon_next_school_day"))
        self.run_north(URLError(socket.timeout("slow")))
        self.assertIsNone(self.sightings()[0]["gone_at_utc"])
        self.run_north(b"not json")
        self.assertIsNone(self.sightings()[0]["gone_at_utc"])
        self.run_north(news_feed())
        self.assertIsNotNone(self.sightings()[0]["gone_at_utc"])

    def test_a_status_change_opens_a_new_sighting(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Delayed 2 Hrs")))
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        rows = self.sightings()
        self.assertEqual([r["raw_status"] for r in rows],
                         ["Delayed 2 Hrs", "Closed"])
        self.assertIsNotNone(rows[0]["gone_at_utc"])
        self.assertIsNone(rows[1]["gone_at_utc"])

    def test_fetches_record_errors_bodies_and_kept_headers(self):
        self.run_north(news_feed())
        self.run_north(news_feed())
        self.run_north(URLError(socket.gaierror(8, "nodename")))
        rows = self.store.recent_fetches("news_north")
        self.assertEqual([r["parse_state"] for r in rows],
                         ["fetch_error", "ok_empty", "ok_empty"])
        self.assertEqual(rows[0]["error_class"], "dns")
        self.assertEqual([r["changed"] for r in rows[1:]], [0, 1])
        headers = json.loads(rows[1]["headers_json"])
        self.assertEqual(headers, {"age": "12", "x-cache": "HIT"})
        bodies = self.store._rows("SELECT COUNT(*) AS n FROM closing_bodies")
        self.assertEqual(bodies[0]["n"], 1)

    def test_oversized_fetch_is_cut_off_and_recorded_without_a_body(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        before = self.sightings()
        self.watcher.transport = http.call
        # Neither a missing length nor chunked delivery can bypass the cap.
        for headers in ({}, {"Transfer-Encoding": "chunked"}):
            with self.subTest(headers=headers):
                response = io.BytesIO(b"[]" + b" " * MAX_RESPONSE_BYTES)
                response.status = 200
                response.headers = headers
                response.read = mock.Mock(wraps=response.read)
                with mock.patch.object(http, "urlopen", return_value=response):
                    result = self.watcher.run_pass([BY_ID["news_north"]])
                response.read.assert_called_once_with(MAX_RESPONSE_BYTES + 1)
                self.assertTrue(response.closed)
                self.assertEqual((result["ok"], result["failed"]), (0, 1))
                row = self.store.recent_fetches("news_north")[0]
                self.assertEqual(row["parse_state"], "fetch_error")
                self.assertEqual(row["error_class"], "too_large")
                self.assertIn(f"{MAX_RESPONSE_BYTES} byte limit", row["error"])
                self.assertIsNone(row["body_sha256"])
                self.assertEqual(row["entry_count"], 0)
                self.assertEqual(self.sightings(), before)
                bodies = self.store._rows("SELECT COUNT(*) AS n FROM closing_bodies")
                self.assertEqual(bodies[0]["n"], 1)

    def test_fetch_at_the_byte_limit_is_parsed_and_stored(self):
        body = b"[]" + b" " * (MAX_RESPONSE_BYTES - 2)
        response = io.BytesIO(body)
        response.status = 200
        response.headers = {}
        self.watcher.transport = http.call
        with mock.patch.object(http, "urlopen", return_value=response):
            result = self.watcher.run_pass([BY_ID["news_north"]])
        self.assertEqual((result["ok"], result["failed"]), (1, 0))
        [row] = self.store.recent_fetches("news_north")
        self.assertEqual(row["parse_state"], "ok_empty")
        self.assertIsNotNone(row["body_sha256"])
        bodies = self.store._rows("SELECT COUNT(*) AS n FROM closing_bodies")
        self.assertEqual(bodies[0]["n"], 1)

    def test_requests_carry_a_generic_user_agent_and_verify_tls(self):
        self.watcher.run_pass(list(SOURCES))
        self.assertEqual(len(self.transport.calls), len(SOURCES))
        for _, _, headers, verify in self.transport.calls:
            self.assertTrue(verify)
            self.assertTrue(headers["User-Agent"].startswith(
                "DLSentinel-closings/"))
            self.assertNotIn("@", headers["User-Agent"])

    def test_one_host_is_spaced_and_a_pass_covers_every_source(self):
        slept = []
        self.watcher._sleep = slept.append
        self.watcher.run_pass(list(SOURCES))
        # Four Valley News and five Metro TV requests share two hosts.
        self.assertGreaterEqual(len(slept), 7)


class DecisionAndImpactTests(WatcherCase):
    def decisions(self):
        return self.store._rows("SELECT * FROM closing_decisions ORDER BY id")

    def test_an_hilltop_closure_cancels_spanish_3_7_and_1_and_2(self):
        # French 1 and 2 is Applegate + Hilltop with no far end: Applegate alone is
        # one site, so the two-sites rule cancels it (it is not trimmed).
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        [d] = self.decisions()
        self.assertEqual((d["district"], d["date"], d["verdict"],
                          d["before_deadline"]),
                         ("Hilltop", "2026-11-13", "would_close", 1))
        imp = json.loads(d["impact_json"])
        self.assertEqual([(e["name"], e["occurrence_id"])
                          for e in imp["cancelled"]],
                         [("French 3", self.occ["French 3"]),
                          ("French 7", self.occ["French 7"]),
                          ("French 1 and 2", self.occ["French 1 and 2"])])
        self.assertEqual(imp["trimmed"], [])

    def test_a_southwood_closure_trims_a_class_with_another_school(self):
        self.run_north(news_feed(("Southwood CSD", "Closed")))
        [d] = self.decisions()
        imp = json.loads(d["impact_json"])
        self.assertEqual([e["name"] for e in imp["cancelled"]],
                         ["Applied Math", "Digital Arts"])

    def test_southwood_or_south_pinehurst_cancels_pre_calc(self):
        self.run_north(news_feed(("South Pinehurst CSD", "Closed")))
        [d] = self.decisions()
        imp = json.loads(d["impact_json"])
        self.assertEqual([(e["name"], e["occurrence_id"])
                          for e in imp["cancelled"]],
                         [("Applied Math", self.occ["Applied Math"])])

    def test_a_two_hour_delay_lists_only_classes_before_ten(self):
        self.run_north(news_feed(("Southwood CSD", "Delayed 2 Hrs")))
        [d] = self.decisions()
        self.assertEqual((d["verdict"], d["until_time"]),
                         ("would_delay", "10:00"))
        imp = json.loads(d["impact_json"])
        self.assertEqual([e["name"] for e in imp["cancelled"]],
                         ["Applied Math"])
        self.assertEqual(imp["trimmed"], [])

    def test_a_midday_early_dismissal_is_read_as_that_day(self):
        self.now = at(FRIDAY, "12:15")
        self.run_north(news_feed(("Applegate CSD", "Closing Early 1:30p")))
        [d] = self.decisions()
        self.assertEqual((d["date"], d["verdict"], d["until_time"]),
                         ("2026-11-13", "would_dismiss_early", "13:30"))

    def test_an_early_dismissal_lists_classes_ending_after_it(self):
        self.run_north(news_feed(("Applegate CSD", "Closing Early 1:30p")))
        [d] = self.decisions()
        imp = json.loads(d["impact_json"])
        self.assertEqual([e["name"] for e in imp["listed"]],
                         ["French 1 and 2"])

    def test_a_change_supersedes_and_a_disappearance_withdraws(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Delayed 2 Hrs")))
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.run_north(news_feed())
        rows = self.decisions()
        self.assertEqual([r["verdict"] for r in rows],
                         ["would_delay", "would_close", "withdrawn"])
        self.assertEqual([r["superseded_at_utc"] is None for r in rows],
                         [False, False, True])

    def test_an_unchanged_verdict_writes_no_new_row(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.assertEqual(len(self.decisions()), 1)

    def test_whole_boces_closes_both_tech_centers(self):
        self.run_north(news_feed(("Woodland BOCES",
                                   "Closed")))
        self.assertEqual(sorted(d["district"] for d in self.decisions()),
                         ["Tech North", "Tech South"])

    def test_conflicting_sources_fold_to_review(self):
        rows = [{"id": 1, "verdict": "would_close", "district": "Hilltop",
                 "applies_date": "2026-11-13"},
                {"id": 2, "verdict": "would_delay", "delay_hours": 2,
                 "district": "Hilltop", "applies_date": "2026-11-13"}]
        self.assertEqual(fold(rows, "08:00")[("Hilltop", "2026-11-13")][
            "verdict"], "review")

    def test_a_decision_after_the_deadline_is_labelled(self):
        self.now = at(FRIDAY, "07:50")
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        [d] = self.decisions()
        self.assertEqual((d["date"], d["before_deadline"]),
                         ("2026-11-13", 0))

    def test_impact_reads_unmaterialized_days_from_the_series(self):
        rows = schedule_rows(self.db, "2026-11-16")
        imp = impact(rows, "Hilltop", "would_close", None,
                     {r.name: r.school for r in ROOMS})
        self.assertEqual([e["name"] for e in imp["cancelled"]],
                         ["French 3", "French 7", "French 1 and 2"])
        self.assertIsNone(imp["cancelled"][0]["occurrence_id"])


class AlertTests(WatcherCase):
    def decisions(self):
        return self.store._rows("SELECT * FROM closing_decisions ORDER BY id")

    def titles(self):
        return [t for t, _, _ in self.alerter.alerts]

    def test_a_new_decision_alerts_once_as_info_with_the_impact(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.assertEqual(self.titles(),
                         ["Closings (shadow): Hilltop would close Fri 11/13"])
        _, message, severity = self.alerter.alerts[0]
        self.assertEqual(severity, "info")
        self.assertIn(f"occ {self.occ['French 3']}", message)
        self.assertIn("Nothing was changed.", message)
        self.assertIn("Before the 07:45 deadline", message)
        self.assertIn("To act, add a no-school day for Hilltop on 2026-11-13 "
                      "(all day).", message)

    def test_a_delay_alert_names_the_until_to_enter(self):
        self.run_north(news_feed(("Southwood CSD", "Delayed 2 Hrs")))
        _, message, _ = self.alerter.alerts[0]
        self.assertIn("To act, add a no-school day for Southwood on "
                      "2026-11-13 with until 10:00", message)

    def test_a_delay_until_a_named_time_suggests_that_time(self):
        self.run_north(news_feed(("Southwood CSD", "Delayed Until 10:30a")))
        [d] = self.decisions()
        self.assertEqual(d["until_time"], "10:30")
        _, message, _ = self.alerter.alerts[0]
        self.assertIn("with until 10:30", message)

    def test_a_shadow_delay_matches_what_entering_it_would_do(self):
        # The impact the alert lists is exactly what entering the
        # suggested no-school day would cancel or trim.
        self.run_north(news_feed(("Southwood CSD", "Delayed 2 Hrs")))
        [d] = self.decisions()
        imp = json.loads(d["impact_json"])
        real = closures.preview_day(self.db, ROOMS, "2026-11-13", "Southwood",
                                    "Delayed 2 Hrs", d["until_time"])
        self.assertEqual([e["name"] for e in imp["cancelled"]],
                         [e["name"] for e in real["cancelled"]])
        self.assertEqual([e["name"] for e in imp["trimmed"]],
                         [e["name"] for e in real["trimmed"]])

    def test_dedup_holds_across_a_new_watcher_on_the_same_db(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.watcher = self.make_watcher()
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.assertEqual(len(self.alerter.alerts), 1)

    def test_a_review_notice_alerts(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD",
                                   "Closed, Elementary only")))
        self.assertEqual(self.titles(),
                         ["Closings (shadow): Hilltop needs review Fri 11/13"])

    def test_a_removed_notice_alerts(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed")))
        self.run_north(news_feed())
        self.assertIn("Closings (shadow): Hilltop withdrawn Fri 11/13",
                      self.titles())
        self.assertIn("Closings (shadow): Hilltop notice removed from "
                      "Valley News North", self.titles())

    def test_unmatched_and_context_entries_raise_nothing(self):
        self.run_north(news_feed(("Northgate Regional SD", "Closed")))
        self.transport.answers[BY_ID["nws"].url] = fixture(
            "nws_active_2026-11-12.json")
        self.watcher.run_pass([BY_ID["nws"]])
        self.assertEqual(self.alerter.alerts, [])
        kinds = {r["match_kind"] for r in self.sightings()}
        self.assertEqual(kinds, {"near_miss", "none"})

    def test_an_unreadable_tv_listing_page_alerts_once_a_day(self):
        body = fixture("tv_west_county_quiet.html").replace(
            b"There are currently no active closings or delays.", b"")
        self.transport.answers[TV_WEST_COUNTY] = body
        self.watcher.run_pass([BY_ID["tv_west_county"]])
        self.watcher.run_pass([BY_ID["tv_west_county"]])
        self.assertEqual(self.titles(), [
            "Closings (shadow): Metro TV West County is showing closings Sentinel "
            "could not read"])

    def test_a_storm_day_quiet_page_is_healthy_and_raises_nothing(self):
        # No directory on this wording: not "every name missing".
        self.transport.answers[TV_CENTRAL_COUNTY] = fixture(
            "tv_central_county_quiet_storm_20261113.html")
        self.watcher.run_pass([BY_ID["tv_central_county"]])
        [r] = self.store.recent_fetches("tv_central_county")
        self.assertEqual(r["parse_state"], parse.OK_EMPTY)
        self.assertEqual(self.alerter.alerts, [])

    def test_a_directory_missing_a_name_alerts(self):
        body = fixture("tv_west_county_quiet.html").replace(
            b"Hilltop-Lakeshore CSD", b"Hilltop Lakeshore Central")
        self.transport.answers[TV_WEST_COUNTY] = body
        self.watcher.run_pass([BY_ID["tv_west_county"]])
        self.assertEqual(len(self.alerter.alerts), 1)
        self.assertIn("Hilltop-Lakeshore CSD", self.alerter.alerts[0][1])

    def test_repeated_failures_alert_only_in_the_morning_window(self):
        self.transport.answers[NEWS_NORTH] = URLError(
            ssl.SSLError(1, "blocked"))
        for _ in range(3):
            self.watcher.run_pass([BY_ID["news_north"]])
        self.assertEqual(self.alerter.alerts, [])
        self.now = at(FRIDAY, "06:00")
        self.watcher.run_pass([BY_ID["news_north"]])
        self.watcher.run_pass([BY_ID["news_north"]])
        self.assertEqual(self.titles(),
                         ["Closings (shadow): Valley News North failing"])
        self.assertIn("tls", self.alerter.alerts[0][1])

    def test_a_parentsquare_popup_mentioning_a_closing_alerts(self):
        url = BY_ID["ps_hilltop"].url
        self.transport.answers[url] = json.dumps({"alerts": [
            {"id": 9, "title": "School Closed Friday", "message": "Snow.",
             "link": "", "linkText": None, "timeSince": "now",
             "forceDistrictRedirect": False}]}).encode()
        self.watcher.run_pass([BY_ID["ps_hilltop"]])
        self.assertEqual(self.titles(),
                         ["Closings (shadow): Hilltop site popup Fri 11/13"])
        # Confirmation only: no decision.
        self.assertEqual(self.store.current_decisions(), [])


SCHEDULE_TABLES = ("district_closures", "exception_days", "cancellations",
                   "occurrences", "series")


def schedule_snapshot(db):
    """Every row of every table the scheduler and orchestrator read."""
    out = {}
    with db.locked() as conn:
        for t in SCHEDULE_TABLES:
            out[t] = conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
    return out


class SafetyTests(WatcherCase):
    def snapshot(self):
        return schedule_snapshot(self.db)

    def test_a_full_pass_with_a_closure_changes_no_schedule_table(self):
        self.db.schedule.add_exception_day("2026-12-25", "Holiday")
        before = self.snapshot()
        self.transport.answers[NEWS_NORTH] = news_feed(
            ("Hilltop-Lakeshore CSD", "Closed"),
            ("Southwood CSD", "Delayed 2 Hrs"))
        self.watcher.run_pass(list(SOURCES))
        self.assertEqual(len(self.store.current_decisions()), 2)
        self.assertEqual(self.snapshot(), before)

    def test_mode_off_makes_no_request(self):
        self.config.closings.mode = "off"
        self.watcher.tick()
        self.assertIsNone(self.watcher.fetch_now())
        self.assertEqual(self.transport.calls, [])

    def test_tick_fetches_only_due_sources(self):
        self.watcher.tick()
        first = len(self.transport.calls)
        self.assertEqual(first, len(SOURCES))
        self.now += timedelta(seconds=30)
        self.watcher.tick()
        self.assertEqual(len(self.transport.calls), first)
        self.now += timedelta(seconds=300)
        self.watcher.tick()
        # Valley News, Metro TV and NWS again; ParentSquare waits 15 minutes.
        self.assertEqual(len(self.transport.calls) - first,
                         len([s for s in SOURCES
                              if s.cadence == "normal"]))

    def test_the_morning_window_polls_faster(self):
        self.now = at(FRIDAY, "06:00")
        self.watcher.tick()
        n = len(self.transport.calls)
        self.now += timedelta(seconds=125)
        self.watcher.tick()
        self.assertEqual(len(self.transport.calls) - n, 9)

    def test_a_failing_pass_does_not_kill_the_thread(self):
        calls = []

        def boom(_sources):
            calls.append(1)
            raise RuntimeError("bad pass")
        self.watcher.run_pass = boom
        self.watcher.interval = 0.01
        self.watcher.start()
        try:
            deadline = time.monotonic() + 3
            while len(calls) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(len(calls), 3)
            self.assertTrue(self.watcher.is_alive())
        finally:
            self.watcher.stop()
        self.assertTrue(any("loop error: bad pass" in m for m in self.log))


class ConfigTests(unittest.TestCase):
    def load(self, closings, omit=False):
        cfg = json.loads((Path(__file__).resolve().parent.parent
                          / "sentinel_config.example.json").read_text())
        cfg.pop("closings", None)
        if not omit:
            cfg["closings"] = closings
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text(json.dumps(cfg))
            return load_config(path)

    def test_no_block_runs_off(self):
        self.assertEqual(self.load(None, omit=True).closings.mode, "off")

    def test_auto_and_other_modes_run_off_with_a_warning(self):
        for mode in ("auto", "AUTO", "on", 1):
            cfg = self.load({"mode": mode})
            self.assertEqual(cfg.closings.mode, "off", mode)
            self.assertTrue(any("closings.mode" in w for w in cfg.warnings))

    def test_a_malformed_block_warns_and_never_raises(self):
        cfg = self.load({"poll_interval_sec": 5, "morning_interval_sec": "x",
                         "decision_deadline": "late", "names": [1],
                         "harmless_qualifiers": "No BOCES", "typo": 1})
        c = cfg.closings
        self.assertEqual((c.mode, c.poll_interval_sec, c.morning_interval_sec,
                          c.decision_deadline, c.names,
                          c.harmless_qualifiers),
                         ("off", 300, 120, "07:45", {}, []))
        self.assertGreaterEqual(len(cfg.warnings), 5)
        self.assertEqual(self.load("nonsense").closings.mode, "off")

    def test_good_values_load(self):
        c = self.load({"mode": "shadow", "poll_interval_sec": 600,
                       "names": {"Pinecrest": "Pinecrest CSD"},
                       "harmless_qualifiers": ["No AM BOCES"],
                       "delay_base_time": "08:10"}).closings
        self.assertEqual((c.poll_interval_sec, c.names, c.harmless_qualifiers,
                          c.delay_base_time),
                         (600, {"Pinecrest": ["Pinecrest CSD"]}, ["No AM BOCES"],
                          "08:10"))

    def test_built_in_code_the_watcher_is_off(self):
        self.assertEqual(make_config().closings.mode, "off")


class ServiceWiringTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "sentinel_config.json"
        cfg = json.loads((Path(__file__).resolve().parent.parent
                          / "sentinel_config.example.json").read_text())
        cfg["closings"] = {"mode": "off"}
        cfg["scheduling_enabled"] = False
        self.raw = cfg
        self.path.write_text(json.dumps(cfg))
        from sentinel.service import SentinelService
        self.service = SentinelService(config=load_config(self.path),
                                       db=DB(Path(":memory:")))
        self.addCleanup(self.service.db.close)
        self.service.closings_watcher.transport = FakeTransport()
        self.service.poller.start = lambda: None
        self.service.poller.stop = lambda: None

    def test_a_reload_of_mode_starts_and_stops_the_thread(self):
        from sentinel.config_reload import reload_config
        self.service.start()
        self.addCleanup(self.service.stop)
        self.assertFalse(self.service.closings_watcher.is_alive())
        self.raw["closings"] = {"mode": "shadow"}
        self.path.write_text(json.dumps(self.raw))
        summary = reload_config(self.service, self.path)
        self.assertIn("closings", summary["settings_changed"])
        self.assertTrue(self.service.closings_watcher.is_alive())
        self.raw["closings"] = {"mode": "auto"}
        self.path.write_text(json.dumps(self.raw))
        reload_config(self.service, self.path)
        self.assertFalse(self.service.closings_watcher.is_alive())


class RouteTests(WatcherCase):
    def setUp(self):
        super().setUp()
        self.service = make_service(self.config, db=self.db)
        self.service.closings_watcher = self.watcher
        self.service.closings_store = self.watcher.store
        self.app = create_app(self.service)
        self.bearer = self.app.test_client()
        self.headers = {"Authorization": f"Bearer {TEST_API_TOKEN}"}

    def get(self, path):
        r = self.bearer.get(path, headers=self.headers)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def test_fetch_now_then_health(self):
        self.transport.answers[NEWS_NORTH] = URLError(
            socket.gaierror(8, "x"))
        r = self.bearer.post("/api/closings/fetch-now", json={},
                             headers=self.headers)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["pass"]["sources"], len(SOURCES))
        self.assertEqual(body["sources_ok"], len(SOURCES) - 1)
        capital = next(s for s in body["sources"]
                       if s["source"] == "news_north")
        self.assertEqual(capital["last_error_class"], "dns")
        west_county = next(s for s in body["sources"]
                         if s["source"] == "tv_west_county")
        self.assertEqual(west_county["directory_missing"], [])

    def test_health_says_a_storm_day_quiet_page_shows_no_directory(self):
        self.transport.answers[TV_CENTRAL_COUNTY] = fixture(
            "tv_central_county_quiet_storm_20261113.html")
        r = self.bearer.post("/api/closings/fetch-now", json={},
                             headers=self.headers)
        central_county = next(s for s in r.get_json()["sources"]
                        if s["source"] == "tv_central_county")
        self.assertEqual(central_county["last_parse_state"], parse.OK_EMPTY)
        self.assertIsNone(central_county["directory_missing"])
        self.assertIn("storm-day wording", central_county["directory_note"])

    def test_fetch_now_refuses_when_off(self):
        self.config.closings.mode = "off"
        r = self.bearer.post("/api/closings/fetch-now", json={},
                             headers=self.headers)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.transport.calls, [])

    def test_sightings_decisions_timeline_and_fetch(self):
        self.run_north(news_feed(("Hilltop-Lakeshore CSD", "Closed"),
                                  ("Northgate Regional SD", "Closed")))
        rows = self.get("/api/closings/sightings?date=2026-11-13")["sightings"]
        self.assertEqual([r["raw_name"] for r in rows],
                         ["Hilltop-Lakeshore CSD"])
        rows = self.get("/api/closings/sightings?include_unmatched=1"
                        "&district=Hilltop")["sightings"]
        self.assertEqual(len(rows), 1)
        # The route lists today onward; pin the date so this does not
        # expire once the real clock passes the fixture day.
        decisions = self.get(
            "/api/closings/decisions?from=2026-11-13")["decisions"]
        self.assertEqual(decisions[0]["verdict_words"], "would close")
        timeline = self.get("/api/closings/timeline?date=2026-11-13")
        hilltop = next(d for d in timeline["districts"]
                        if d["district"] == "Hilltop")
        self.assertEqual(list(hilltop["first_seen_by_source"]),
                         ["news_north"])
        self.assertEqual(hilltop["decisions"][0]["verdict"], "would_close")
        self.assertEqual([n["raw_name"] for n in timeline["near_misses"]],
                         ["Northgate Regional SD"])
        fetch_id = self.store.recent_fetches("news_north")[0]["id"]
        fetch = self.get(f"/api/closings/fetches/{fetch_id}")
        self.assertIn("Hilltop-Lakeshore CSD", fetch["body"])
        self.assertEqual(self.bearer.get("/api/closings/fetches/999",
                                         headers=self.headers).status_code,
                         404)

    def test_truth_is_validated_and_writes_only_its_row(self):
        post = lambda body: self.bearer.post(  # noqa: E731
            "/api/closings/truth", json=body, headers=self.headers)
        self.assertEqual(post({"date": "2026-11-13", "district": "Nowhere",
                               "decision": "closed"}).status_code, 400)
        self.assertEqual(post({"date": "2026-11-13", "district": "Hilltop",
                               "decision": "snowed"}).status_code, 400)
        self.assertEqual(post({"date": "13/11", "district": "Hilltop",
                               "decision": "closed"}).status_code, 400)
        before = schedule_snapshot(self.db)
        r = post({"date": "2026-11-13", "district": "Hilltop",
                  "decision": "closed", "heard_at": "05:40",
                  "heard_from": "district robocall"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(schedule_snapshot(self.db), before)
        truth = self.get("/api/closings/truth?date=2026-11-13")["truth"]
        self.assertEqual(truth[0]["heard_from"], "district robocall")
        timeline = self.get("/api/closings/timeline?date=2026-11-13")
        self.assertEqual(timeline["districts"][0]["truth"][0]["decision"],
                         "closed")

    def test_a_session_user_reads_too(self):
        client = authenticated_client(self.app, TEST_CSRF_TOKEN)
        self.assertEqual(client.get("/api/closings/health").status_code, 200)


class McpToolTests(unittest.TestCase):
    class FakeAPI:
        def __init__(self):
            self.calls = []

        def request(self, method, path, body=None, query=None, **kw):
            self.calls.append((method, path, body, query, kw))
            return {}

    def test_closings_tools_dispatch(self):
        api = self.FakeAPI()
        server = MCPServer(api)
        server.call_tool("get_closings_health", {})
        server.call_tool("closings_fetch_now", {})
        server.call_tool("list_closing_sightings",
                         {"date": "2026-11-13", "include_unmatched": True})
        server.call_tool("list_closing_decisions", {})
        server.call_tool("get_closings_timeline", {"date": "2026-11-13"})
        server.call_tool("get_closings_fetch", {"fetch_id": 4})
        server.call_tool("record_closing_truth",
                         {"date": "2026-11-13", "district": "Hilltop",
                          "decision": "open"})
        self.assertEqual([(m, p) for m, p, *_ in api.calls], [
            ("GET", "/api/closings/health"),
            ("POST", "/api/closings/fetch-now"),
            ("GET", "/api/closings/sightings"),
            ("GET", "/api/closings/decisions"),
            ("GET", "/api/closings/timeline"),
            ("GET", "/api/closings/fetches/4"),
            ("POST", "/api/closings/truth")])
        self.assertEqual(api.calls[2][3]["include_unmatched"], "1")
        self.assertGreater(api.calls[1][4]["timeout"], 60)
        self.assertEqual(TOOL_SPECS["record_closing_truth"]["required"],
                         ["date", "district", "decision"])

    def test_the_truth_enum_matches_the_store(self):
        from sentinel.closings.store import TRUTH_DECISIONS
        self.assertEqual(TOOL_SPECS["record_closing_truth"]["properties"][
            "decision"]["enum"], list(TRUTH_DECISIONS))


if __name__ == "__main__":
    unittest.main()
