"""PexipClient request building and response handling with stubbed transport."""

import io
import socket
import threading
import unittest
from urllib.error import HTTPError, URLError

import sentinel.http as http_module
from sentinel.config import PexipConfig
from sentinel.constants import PEXIP_LAYOUT_FALLBACK
from sentinel.pexip import ALIAS_REFRESH_MIN_SEC, PexipClient, PexipError


class StubPexip(PexipClient):
    def __init__(self, responses, **pexip_kwargs):
        super().__init__(PexipConfig(address="https://pexip.example",
                                     username="u", password="p",
                                     **pexip_kwargs))
        self.responses = list(responses)
        self.calls = []

    def _request_with_headers(self, method, path, params=None, body=None,
                              retry=True):
        self.calls.append((method, path, params, body))
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        # A (payload, headers) tuple stands for a response with headers.
        if isinstance(resp, tuple):
            return resp
        return resp, {}


class StatusTests(unittest.TestCase):
    def test_live_conference_found_and_missing(self):
        client = StubPexip([
            {"objects": []},   # alias resolution's config listing (no match)
            {"meta": {}, "objects": [{"id": 9, "name": "dl-test"}]},
            {"meta": {}, "objects": []},
        ])
        conf = client.live_conference("dl-test")
        self.assertEqual(conf["id"], 9)
        self.assertIsNone(client.live_conference("nothing"))
        method, path, params, _ = client.calls[1]
        self.assertEqual((method, path), ("GET", "/api/admin/status/v1/conference/"))
        self.assertEqual(params, {"name": "dl-test"})

    def test_get_participant_asks_for_that_participant(self):
        client = StubPexip([{"id": "abc-123", "service_type": "conference"}])
        p = client.get_participant("abc-123")
        self.assertEqual(p["id"], "abc-123")
        self.assertEqual(client.calls[0][:2],
                         ("GET", "/api/admin/status/v1/participant/abc-123/"))

    def test_get_participant_reads_404_as_gone_not_as_an_error(self):
        # The leg having left is a real answer; only a genuinely broken call
        # should raise, so callers can tell "gone" from "cannot ask".
        client = StubPexip([PexipError("GET … -> HTTP 404 not found")])
        self.assertIsNone(client.get_participant("abc-123"))

    def test_get_participant_still_raises_on_a_real_failure(self):
        client = StubPexip([PexipError("GET … -> HTTP 503 unavailable")])
        with self.assertRaises(PexipError):
            client.get_participant("abc-123")

    def test_get_participant_without_an_id_makes_no_request(self):
        client = StubPexip([])
        self.assertIsNone(client.get_participant(None))
        self.assertEqual(client.calls, [])

    def test_find_participant_selects_exact_numeric_alias_over_prefix_collision(self):
        participants = {"objects": [
            {"id": "wrong", "destination_alias": "sip:145010@example.org"},
            {"id": "right", "destination_alias": "sip:90019@example.org"},
        ]}
        client = StubPexip([{"objects": []}, participants])
        hit = client.find_participant("dl-test", ["90019"])
        self.assertEqual(hit["id"], "right")

    def test_numeric_alias_never_matches_a_longer_identifier(self):
        participants = {"objects": [
            {"id": "wrong", "destination_alias": "sip:145010@example.org"},
        ]}
        client = StubPexip([{"objects": []}, participants])
        self.assertIsNone(client.find_participant("dl-test", ["90019"]))

    def test_find_participant_matches_hints(self):
        participants = {"objects": [
            {"id": "p1", "source_alias": "sip:18101@example.org", "display_name": "Northview"},
            {"id": "p2", "source_alias": "sip:guest@example.com", "display_name": "Guest"},
        ]}
        client = StubPexip([{"objects": []}, participants, participants])
        hit = client.find_participant("dl-test", ["18101@example.org", "198.51.100.104"])
        self.assertEqual(hit["id"], "p1")
        self.assertIsNone(client.find_participant("dl-test", ["99999@nowhere"]))

    def test_full_sip_uri_is_case_insensitive_and_outranks_bare_user_match(self):
        participants = {"objects": [
            {"id": "bare-only", "source_alias": "guest"},
            {"id": "same-user-wrong-domain",
             "source_alias": "sip:guest@elsewhere.example"},
            {"id": "exact", "source_alias": "SIP:Guest@Example.COM"},
        ]}
        client = StubPexip([{"objects": []}, participants])
        hit = client.find_participant("dl-test", ["guest@example.com", "guest"])
        self.assertEqual(hit["id"], "exact")

    def test_bare_alias_matches_a_sip_uri(self):
        participants = {"objects": [
            {"id": "p1", "participant_alias": "SIPS:Room-A@Example.COM"},
        ]}
        client = StubPexip([{"objects": []}, participants])
        hit = client.find_participant("dl-test", ["room-a"])
        self.assertEqual(hit["id"], "p1")

    def test_ip_hint_matches_remote_address_with_port(self):
        participants = {"objects": [
            {"id": "p1", "remote_address": "198.51.100.104:5060"},
        ]}
        client = StubPexip([{"objects": []}, participants])
        hit = client.find_participant("dl-test", ["198.51.100.104"])
        self.assertEqual(hit["id"], "p1")


class PaginationTests(unittest.TestCase):
    @staticmethod
    def _page(objects, next_page=None, offset=0, limit=20):
        return {"meta": {"limit": limit, "offset": offset,
                         "next": next_page},
                "objects": objects}

    def test_conference_participants_returns_every_page_in_order(self):
        first = [{"id": f"p{i}"} for i in range(20)]
        client = StubPexip([
            {"objects": []},  # alias-to-name resolution
            self._page(first, "?conference=wrong&offset=20", offset=0),
            self._page([{"id": "p20"}], offset=20),
        ])

        participants = client.participants("Class A")

        self.assertEqual([p["id"] for p in participants],
                         [f"p{i}" for i in range(21)])
        # A minimal next link must not erase the conference filter.
        self.assertEqual(client.calls[2][2],
                         {"conference": "Class A", "offset": "20"})

    def test_get_conferences_follows_an_absolute_next_link(self):
        client = StubPexip([
            self._page([{"id": 1}],
                       "https://pexip.example/api/admin/configuration/v1/"
                       "conference/?limit=20&offset=20"),
            self._page([{"id": 2}], offset=20),
        ])

        self.assertEqual([c["id"] for c in client.get_conferences()], [1, 2])
        self.assertEqual(client.calls[1][1],
                         "/api/admin/configuration/v1/conference/")
        self.assertEqual(client.calls[1][2], {"limit": "20", "offset": "20"})

    def test_configuration_inventory_methods_all_page(self):
        cases = (
            ("get_system_locations",
             "/api/admin/configuration/v1/system_location/"),
            ("get_routing_rules",
             "/api/admin/configuration/v1/gateway_routing_rule/"),
            ("get_sip_proxies",
             "/api/admin/configuration/v1/sip_proxy/"),
        )
        for method_name, path in cases:
            with self.subTest(method=method_name):
                client = StubPexip([
                    self._page([{"id": 1, "priority": 10}], "?offset=20"),
                    self._page([{"id": 2, "priority": 20}], offset=20),
                ])
                result = getattr(client, method_name)()
                self.assertEqual([item["id"] for item in result], [1, 2])
                self.assertEqual([call[1] for call in client.calls], [path, path])

    def test_every_participant_on_a_busy_node_is_listed(self):
        # #392 reads "is this room live anywhere else" off this listing, so
        # its limit must be a page size and never a cap.
        first = [{"id": f"p{i}"} for i in range(100)]
        client = StubPexip([
            self._page(first, "?limit=100&offset=100", limit=100),
            self._page([{"id": "p100"}], offset=100, limit=100),
        ])
        self.assertEqual(len(client.participants_all()), 101)

    def test_bounded_history_does_not_exceed_the_requested_count(self):
        first = [{"id": f"p{i}"} for i in range(10)]
        client = StubPexip([
            self._page(first, "?limit=10&offset=10", limit=10),
            self._page([{"id": "p10"}], offset=10, limit=10),
        ])
        result = client.participant_history(limit=10)
        self.assertEqual(len(result), 10)
        self.assertEqual(len(client.calls), 1)


class CommandTests(unittest.TestCase):
    def test_dial_out_returns_participant_id(self):
        client = StubPexip([{"status": "success",
                             "data": {"participant_id": "abc-123"}}])
        pid = client.dial_out("dl-test", "18101@example.org")
        self.assertEqual(pid, "abc-123")
        method, path, _, body = client.calls[0]
        self.assertEqual((method, path),
                         ("POST", "/api/admin/command/v1/participant/dial/"))
        self.assertEqual(body["conference_alias"], "dl-test")
        self.assertEqual(body["destination"], "18101@example.org")

    def test_dial_out_states_its_routing_mode(self):
        """Never left to the API's default, which this Infinity version does
        not document (#30)."""
        client = StubPexip([{"data": {"participant_id": "p1"}}])
        client.dial_out("dl-test", "18101@example.org")
        self.assertEqual(client.calls[0][3]["routing"], "routing_rule")

    def test_rule_mode_omits_protocol_because_the_rule_owns_it(self):
        client = StubPexip([{"data": {"participant_id": "p1"}}],
                           system_location="Central")
        client.dial_out("dl-test", "18101@example.org")
        body = client.calls[0][3]
        self.assertNotIn("protocol", body)
        # Still sent: in rule mode it is the notional source location a
        # rule's match_source_location is tested against.
        self.assertEqual(body["system_location"], "Central")

    def test_an_unset_location_is_omitted_rather_than_sent_empty(self):
        # An empty system_location reaches the node as HTTP 400 "A node or
        # system location must be specified." either way, but sending "" also
        # makes the request body lie about what was configured.
        client = StubPexip([{"data": {"participant_id": "p1"}}],
                           system_location="")
        client.dial_out("dl-test", "18101@example.org")
        self.assertNotIn("system_location", client.calls[0][3])

    def test_dial_out_without_participant_id_raises(self):
        client = StubPexip([{"status": "success", "data": {}}])
        with self.assertRaises(PexipError):
            client.dial_out("dl-test", "x@y")

    def test_disconnect_conference_looks_up_id(self):
        client = StubPexip([
            {"objects": []},   # alias resolution's config listing (no match)
            {"objects": [{"id": 31, "name": "dl-test"}]},
            {"status": "success"},
        ])
        self.assertTrue(client.disconnect_conference("dl-test"))
        method, path, _, body = client.calls[2]
        self.assertEqual(path, "/api/admin/command/v1/conference/disconnect/")
        self.assertEqual(body, {"conference_id": 31})

    def test_disconnect_of_a_conference_that_just_ended_is_not_a_failure(self):
        # Production 2026-10-21/22: teardown hung up the last room, the
        # conference ended by itself, and the command that followed got
        # 404 or 400 "Failed to find conference." — a false teardown alert.
        for refusal in (
                PexipError("POST /api/admin/command/v1/conference/disconnect/ "
                           "-> HTTP 404"),
                PexipError("POST /api/admin/command/v1/conference/disconnect/ "
                           "-> HTTP 400 {\"disconnect\": {\"conference_id\": "
                           "[\"Failed to find conference.\"]}}")):
            with self.subTest(refusal=str(refusal)):
                client = StubPexip([
                    {"objects": []},   # alias resolution (no match)
                    {"objects": [{"id": 31, "name": "dl-test"}]},
                    refusal,
                    {"objects": []},   # re-check: gone
                ])
                self.assertFalse(client.disconnect_conference("dl-test"))
                self.assertEqual(client.calls[-1][1],
                                 "/api/admin/status/v1/conference/")

    def test_disconnect_refused_while_the_conference_is_still_up_raises(self):
        client = StubPexip([
            {"objects": []},
            {"objects": [{"id": 31, "name": "dl-test"}]},
            PexipError("POST /api/admin/command/v1/conference/disconnect/ "
                       "-> HTTP 403 forbidden"),
            {"objects": [{"id": 31, "name": "dl-test"}]},   # still live
        ])
        with self.assertRaisesRegex(PexipError, "HTTP 403"):
            client.disconnect_conference("dl-test")

    def test_disconnect_refused_and_unreadable_reports_the_refusal(self):
        # A re-check that cannot answer is not proof the conference ended;
        # the alert should name the command that failed, not the listing.
        client = StubPexip([
            {"objects": []},
            {"objects": [{"id": 31, "name": "dl-test"}]},
            PexipError("POST /api/admin/command/v1/conference/disconnect/ "
                       "-> HTTP 404"),
            PexipError("GET /api/admin/status/v1/conference/ -> timed out"),
        ])
        with self.assertRaisesRegex(PexipError, "disconnect/ -> HTTP 404"):
            client.disconnect_conference("dl-test")

    def test_disconnect_conference_not_live_is_false(self):
        client = StubPexip([{"objects": []}, {"objects": []}])
        self.assertFalse(client.disconnect_conference("dl-test"))
        self.assertEqual(len(client.calls), 2)

    def test_add_conference_aliases_carries_existing_ones(self):
        # PATCH replaces the alias list wholesale, so dropping the existing
        # aliases here would break the very alias the codecs already dial.
        client = StubPexip([{}])
        conf = {"id": 7, "name": "Repro",
                "aliases": [{"alias": "60001", "description": "kept"}]}
        client.add_conference_aliases(conf, ["60001@example.org"])
        method, path, _, body = client.calls[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(path, "/api/admin/configuration/v1/conference/7/")
        self.assertEqual(body, {"aliases": [{"alias": "60001"},
                                            {"alias": "60001@example.org"}]})

    def test_add_conference_aliases_without_id_raises(self):
        client = StubPexip([])
        with self.assertRaises(PexipError):
            client.add_conference_aliases({"name": "x", "aliases": []}, ["a"])

    def test_update_conference_sends_only_what_changed(self):
        client = StubPexip([{}])
        client.update_conference(7, name="Spanish III")
        method, path, _, body = client.calls[0]
        self.assertEqual((method, path),
                         ("PATCH", "/api/admin/configuration/v1/conference/7/"))
        self.assertEqual(body, {"name": "Spanish III"})

    def test_update_conference_can_clear_a_pin(self):
        # None means "clear it"; not passing the field at all means "leave
        # it alone". Collapsing the two would make a PIN unremovable. The
        # clear is sent as "": the schema declares pin non-nullable (30.1
        # onward), so a null PATCH was refused and the PIN stayed.
        client = StubPexip([{}])
        client.update_conference(7, pin=None)
        self.assertEqual(client.calls[0][3], {"pin": ""})

    def test_update_conference_with_nothing_to_change_makes_no_request(self):
        client = StubPexip([])
        client.update_conference(7)
        self.assertEqual(client.calls, [])

    def test_delete_conference(self):
        client = StubPexip([{}])
        client.delete_conference(7)
        self.assertEqual(client.calls[0][:2],
                         ("DELETE",
                          "/api/admin/configuration/v1/conference/7/"))


CONF_LIST = {"objects": [{"id": 7, "name": "Repro — WMN",
                          "aliases": [{"alias": "60001"},
                                      {"alias": "60001@example.org"}]}]}


class AliasResolutionTests(unittest.TestCase):
    """Status endpoints key on the configured conference *name*; callers hold
    the alias they dialed. For auto-provisioned VMRs the name is the series
    name, so querying by alias matched nothing: verification always read
    unverified and the end-of-class conference disconnect was a no-op."""

    def test_participants_resolves_alias_to_configured_name(self):
        client = StubPexip([CONF_LIST, {"objects": [{"display_name": "M"}]}])
        objs = client.participants("60001")
        self.assertEqual(objs, [{"display_name": "M"}])
        self.assertEqual(client.calls[0][1],
                         "/api/admin/configuration/v1/conference/")
        _, _, params, _ = client.calls[1]
        self.assertEqual(params, {"conference": "Repro — WMN"})

    def test_resolution_is_cached_across_calls(self):
        client = StubPexip([CONF_LIST, {"objects": []}, {"objects": []}])
        client.participants("60001")
        client.participants("60001@example.org")   # same conference, cached
        # One config listing, two participant queries — no relisting.
        paths = [c[1] for c in client.calls]
        self.assertEqual(paths.count("/api/admin/configuration/v1/conference/"), 1)

    def test_unresolvable_alias_falls_back_to_the_raw_string(self):
        client = StubPexip([{"objects": []}, {"objects": []}])
        client.participants("99999")
        _, _, params, _ = client.calls[1]
        self.assertEqual(params, {"conference": "99999"})

    def test_live_conference_resolves_too(self):
        client = StubPexip([CONF_LIST, {"objects": [{"id": 31, "name": "Repro — WMN"}]}])
        conf = client.live_conference("60001")
        self.assertEqual(conf["id"], 31)
        _, _, params, _ = client.calls[1]
        self.assertEqual(params, {"name": "Repro — WMN"})

    def test_a_real_name_passes_through_unchanged(self):
        client = StubPexip([CONF_LIST, {"objects": []}])
        client.participants("Repro — WMN")
        _, _, params, _ = client.calls[1]
        self.assertEqual(params, {"conference": "Repro — WMN"})


class SlowListingPexip(PexipClient):
    """A configuration listing that blocks until released, so a test can
    hold one thread inside the refresh while another resolves (#390)."""

    def __init__(self, conferences=None, error=None):
        super().__init__(PexipConfig(address="https://pexip.example",
                                     username="u", password="p"))
        self.conferences = conferences if conferences is not None else []
        self.error = error
        self.listing_started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.listings = 0
        self.status_params = []

    def get_conferences(self):
        self.listings += 1
        self.listing_started.set()
        self.release.wait(5)
        if self.error:
            raise self.error
        return self.conferences["objects"] if self.conferences else []

    def _request_with_headers(self, method, path, params=None, body=None,
                              retry=True):
        self.status_params.append(params)
        return {"objects": []}, {}


class AliasResolutionConcurrencyTests(unittest.TestCase):
    """French 3, 2026-09-28 (#390): on a cold cache the monitor thread and
    the tick thread resolved 60009 at once. The throttle was stamped before
    the listing came back, so the second caller got the raw alias, the
    participant query matched nothing, and a live Zoom leg was dialled into
    the VMR a second time."""

    def test_a_caller_during_a_refresh_waits_for_its_answer(self):
        client = SlowListingPexip(CONF_LIST)
        client.release.clear()
        results = {}

        def resolve(key):
            results[key] = client.participants("60001")

        first = threading.Thread(target=resolve, args=("first",))
        first.start()
        self.assertTrue(client.listing_started.wait(5))
        second = threading.Thread(target=resolve, args=("second",))
        second.start()
        # Give the second caller the chance to answer early, as it did.
        second.join(0.2)
        client.release.set()
        first.join(5)
        second.join(5)

        self.assertEqual(set(results), {"first", "second"})
        self.assertEqual(client.listings, 1)
        self.assertEqual(client.status_params,
                         [{"conference": "Repro — WMN"}] * 2)

    def test_an_unknown_string_is_still_throttled_after_a_refresh(self):
        client = SlowListingPexip(CONF_LIST)
        client.participants("Repro — WMN")
        client.participants("Repro — WMN")
        client.participants("99999")
        self.assertEqual(client.listings, 1)

    def test_a_failed_refresh_raises_and_is_throttled(self):
        # Not the raw alias (#398): a status query by it lists nothing once
        # the node answers, and "cannot tell" would read as "not there".
        client = SlowListingPexip(CONF_LIST, error=PexipError("HTTP 503"))
        with self.assertRaises(PexipError):
            client.participants("60001")
        self.assertEqual(client.status_params, [])

        # An outage costs one listing per throttle window, not one per call:
        # the scheduler's tick thread resolves names too. The node is back,
        # but inside the window the answer is still "cannot tell".
        client.error = None
        with self.assertRaises(PexipError):
            client.participants("60001")
        self.assertEqual(client.listings, 1)
        self.assertEqual(client.status_params, [])

        # The window passes: the next caller re-lists and resolves.
        client._alias_refresh_at -= ALIAS_REFRESH_MIN_SEC + 1
        client.participants("60001")
        self.assertEqual(client.status_params[-1],
                         {"conference": "Repro — WMN"})
        self.assertEqual(client.listings, 2)


class AliasCacheInvalidationTests(unittest.TestCase):
    """#397: the alias -> name cache lived as long as the client. After a VMR
    was renamed under a running service, every status query for its alias
    asked for the old name and listed nothing, so teardown ended nothing."""

    RENAMED = {"objects": [{"id": 7, "name": "Spanish III",
                            "aliases": [{"alias": "60001"}]}]}

    def test_a_change_we_make_is_seen_by_the_next_lookup(self):
        changes = {
            "update": lambda c: c.update_conference(7, name="Spanish III"),
            "create": lambda c: c.create_conference("Spanish III", ["60001"]),
            "add aliases": lambda c: c.add_conference_aliases({"id": 7},
                                                              ["60001"]),
            "delete": lambda c: c.delete_conference(7),
        }
        for label, change in changes.items():
            with self.subTest(label):
                client = SlowListingPexip(CONF_LIST)
                client.participants("60001")     # warm: "Repro — WMN"
                client.conferences = self.RENAMED
                change(client)
                client.participants("60001")
                self.assertEqual(client.status_params[-1],
                                 {"conference": "Spanish III"})
                self.assertEqual(client.listings, 2)


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TransportRetryTests(unittest.TestCase):
    """F22: _request used to turn any failure — a 4xx config bug or a
    transient timeout alike — into the same PexipError with no retry.
    Exercises the real _request against a stubbed urlopen, not StubPexip
    (which bypasses _request entirely)."""

    def setUp(self):
        self.client = PexipClient(
            PexipConfig(address="https://pexip.example", username="u", password="p"),
            sleep_fn=lambda s: None)
        self.calls = 0

    def _patch_urlopen(self, side_effects):
        original = http_module.urlopen

        def fake_urlopen(req, data=None, timeout=None, context=None):
            self.calls += 1
            effect = side_effects[self.calls - 1]
            if isinstance(effect, Exception):
                raise effect
            return effect

        http_module.urlopen = fake_urlopen
        self.addCleanup(setattr, http_module, "urlopen", original)

    @staticmethod
    def _http_error(code):
        return HTTPError("https://pexip.example/x", code, "error", {},
                         io.BytesIO(b"bad request"))

    def test_a_4xx_raises_immediately_without_retry(self):
        self._patch_urlopen([self._http_error(404)])
        with self.assertRaises(PexipError):
            self.client._request("GET", "/api/admin/status/v1/conference/")
        self.assertEqual(self.calls, 1)

    def test_a_persistent_timeout_retries_twice_then_raises(self):
        self._patch_urlopen([URLError("timed out")] * 3)
        with self.assertRaises(PexipError):
            self.client._request("GET", "/api/admin/status/v1/conference/")
        self.assertEqual(self.calls, 3)   # 1 initial + 2 retries

    def test_a_timeout_that_recovers_on_retry_succeeds(self):
        self._patch_urlopen([URLError("timed out"),
                            FakeResponse(b'{"ok": true}')])
        result = self.client._request("GET", "/x")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(self.calls, 2)

    def test_a_5xx_is_retried_like_a_transport_failure(self):
        self._patch_urlopen([self._http_error(503), FakeResponse(b'{"ok": true}')])
        result = self.client._request("GET", "/x")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(self.calls, 2)

    def test_a_dial_whose_response_times_out_is_not_sent_again(self):
        # The node may have placed the call before the response was lost;
        # a second POST places a second one (#399).
        self._patch_urlopen([socket.timeout("The read operation timed out")] * 3)
        with self.assertRaises(PexipError):
            self.client.dial_out("60009", "12345678901@zoomcrc.com")
        self.assertEqual(self.calls, 1)

    def test_a_create_conference_that_times_out_is_not_sent_again(self):
        # A replay 4xxes on the name the first POST already took (#399).
        self._patch_urlopen([socket.timeout("The read operation timed out")] * 3)
        with self.assertRaises(PexipError):
            self.client.create_conference("French 3", ["60009"])
        self.assertEqual(self.calls, 1)

    def test_a_participant_hangup_is_still_retried(self):
        # A replayed hangup finds the participant gone, which
        # disconnect_participant already reads as done.
        self._patch_urlopen([socket.timeout("The read operation timed out"),
                             FakeResponse(b'{"status": "success"}')])
        self.assertTrue(self.client.disconnect_participant("pex-1"))
        self.assertEqual(self.calls, 2)


class ConferenceConfigTests(unittest.TestCase):
    def test_create_conference_sends_the_provenance_tag(self):
        client = StubPexip([{"id": 1}])
        client.create_conference("Algebra", ["12345"], tag="dl-sentinel:7")
        self.assertEqual(client.calls[0][3]["tag"], "dl-sentinel:7")

    def test_create_conference_omits_the_tag_when_unset(self):
        # An absent tag must not be sent as "", which would overwrite a
        # value someone set by hand on a room we did not create.
        client = StubPexip([{"id": 1}])
        client.create_conference("Algebra", ["12345"])
        self.assertNotIn("tag", client.calls[0][3])

    def test_update_conference_can_set_and_clear_the_tag(self):
        client = StubPexip([{}, {}])
        client.update_conference(7, tag="dl-sentinel")
        self.assertEqual(client.calls[0][3], {"tag": "dl-sentinel"})
        # Cleared to "" and never null: the schema declares tag
        # non-nullable, so a null PATCH is refused.
        client.update_conference(7, tag=None)
        self.assertEqual(client.calls[1][3], {"tag": ""})

    def test_clearing_a_pin_sends_empty_string_not_null(self):
        # Pexip 30.1's conference schema: pin nullable=False, blank=True,
        # default "". A null PATCH is refused (HTTP 400) and only logged, so
        # a PIN removed in Sentinel stayed on the room. Cleared like tag.
        client = StubPexip([{}])
        client.update_conference(7, pin=None)
        self.assertEqual(client.calls[0][3], {"pin": ""})
        client = StubPexip([{}])
        client.update_conference(7, pin="")
        self.assertEqual(client.calls[0][3], {"pin": ""})

    def test_update_conference_leaves_an_untouched_tag_alone(self):
        client = StubPexip([{}])
        client.update_conference(7, name="Spanish III")
        self.assertNotIn("tag", client.calls[0][3])

    def test_create_conference_omits_layout_fields_when_unset(self):
        client = StubPexip([{"id": 1}])
        client.create_conference("Algebra", ["12345"])
        _, _, _, body = client.calls[0]
        self.assertNotIn("host_view", body)
        self.assertNotIn("guest_view", body)

    def test_create_conference_sends_the_layout_it_is_given(self):
        client = StubPexip([{"id": 1}])
        client.create_conference("Algebra", ["12345"],
                                 host_view="four_mains_zero_pips")
        _, _, _, body = client.calls[0]
        self.assertEqual(body["host_view"], "four_mains_zero_pips")
        # Still absent, which is Pexip's "guests see the host view".
        self.assertNotIn("guest_view", body)

    def test_layout_options_come_from_the_live_schema(self):
        client = StubPexip([{"fields": {"host_view": {"choices": [
            {"value": "four_mains_zero_pips", "display_name": "2x2"},
            {"value": "brand_new_layout"},
        ]}}}])
        options = client.get_layout_options()
        self.assertEqual(options[0], ("four_mains_zero_pips", "2x2"))
        # A layout this build has never heard of still reaches the dropdown.
        self.assertEqual(options[1], ("brand_new_layout", "brand_new_layout"))
        self.assertEqual(client.calls[0][1],
                         "/api/admin/configuration/v1/conference/schema/")

    def test_layout_options_are_read_once_and_a_failure_is_not_kept(self):
        schema = {"fields": {"host_view": {"choices": [
            {"value": "four_mains_zero_pips", "display_name": "2x2"}]}}}
        client = StubPexip([PexipError("mgmt node unreachable"), schema])
        self.assertEqual(client.get_layout_options(),
                         list(PEXIP_LAYOUT_FALLBACK))
        first = client.get_layout_options()
        self.assertEqual(first, [("four_mains_zero_pips", "2x2")])
        self.assertEqual(client.get_layout_options(), first)
        self.assertEqual(len(client.calls), 2)

    def test_layout_options_fall_back_when_the_schema_cannot_be_read(self):
        client = StubPexip([PexipError("mgmt node unreachable")])
        options = client.get_layout_options()
        self.assertIn(("four_mains_zero_pips", "Quad split (2x2)"), options)

    def test_layout_options_fall_back_on_a_schema_without_choices(self):
        client = StubPexip([{"fields": {}}])
        self.assertTrue(client.get_layout_options())


class RoutingInventoryTests(unittest.TestCase):
    """The read-only reads behind #30's routing report and preflight."""

    def test_each_inventory_read_hits_its_endpoint(self):
        empty = {"objects": []}
        client = StubPexip([empty] * 5)
        client.get_system_locations()
        client.get_routing_rules()
        client.get_sip_proxies()
        client.get_registrations()
        client.get_devices()
        paths = [call[1] for call in client.calls]
        self.assertEqual(paths, [
            "/api/admin/configuration/v1/system_location/",
            "/api/admin/configuration/v1/gateway_routing_rule/",
            "/api/admin/configuration/v1/sip_proxy/",
            "/api/admin/status/v1/registration_alias/",
            "/api/admin/configuration/v1/device/",
        ])
        self.assertTrue(all(call[0] == "GET" for call in client.calls))

    def test_routing_rules_come_back_in_pexip_match_order(self):
        # Ascending priority, first match wins — a caller reasoning about
        # which rule catches a destination must see them in that order.
        client = StubPexip([{"objects": [
            {"name": "outside", "priority": 200},
            {"name": "to local", "priority": 50},
            {"name": "no priority"},
        ]}])
        names = [r["name"] for r in client.get_routing_rules()]
        self.assertEqual(names, ["no priority", "to local", "outside"])

    def test_participant_history_asks_for_newest_first(self):
        client = StubPexip([{"objects": [{"id": "a"}]}])
        client.participant_history(limit=10, call_direction="out")
        _, path, params, _ = client.calls[0]
        self.assertEqual(path, "/api/admin/history/v1/participant/")
        self.assertEqual(params, {"limit": 10, "order_by": "-start_time",
                                  "call_direction": "out"})


if __name__ == "__main__":
    unittest.main()
