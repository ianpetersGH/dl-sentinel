"""Incomplete Pexip collections must fail before ownership can be trusted."""

import unittest
from unittest.mock import patch

from sentinel.dialout_probe import DialoutProbe
from sentinel.pexip import PEXIP_MAX_LIST_PAGES, PexipError
from sentinel.pexip_actions import apply_participant_hangup, prepare_participant_hangup
from test_pexip import StubPexip


class PaginationBoundsTests(unittest.TestCase):
    PATH = "/api/admin/status/v1/participant/"
    @staticmethod
    def page(objects, next_page=None, offset=0, limit=20):
        return {"objects": objects, "meta": {"next": next_page, "offset": offset, "limit": limit}}

    def test_constant_next_refuses_before_requesting_the_same_page_again(self):
        client = StubPexip([self.page([{"id": "same"}], self.PATH + "?limit=100&offset=0")])
        with self.assertRaisesRegex(PexipError, "did not advance"):
            client.participants_all()
        self.assertEqual(len(client.calls), 1)

    def test_two_page_cycle_refuses_without_returning_partial_records(self):
        client = StubPexip([
            self.page([{"id": "one"}], "?offset=20"),
            self.page([{"id": "two"}], "?limit=20&offset=00", offset=20),
        ])
        with self.assertRaisesRegex(PexipError, "did not advance"):
            client.participants_all()
        self.assertEqual(len(client.calls), 2)

    def test_advancing_link_with_repeated_content_is_not_progress(self):
        client = StubPexip([
            self.page([{"id": "one", "conference": "class"}], "?offset=20"),
            self.page([{"conference": "class", "id": "one"}], "?offset=40", offset=20),
        ])
        with self.assertRaisesRegex(PexipError, "repeated pagination page"):
            client.participants_all()
        self.assertEqual(len(client.calls), 2)

    def test_empty_continuation_never_reports_an_idle_node(self):
        client = StubPexip([self.page([], "?offset=100", limit=100)])
        with self.assertRaisesRegex(PexipError, "empty continuation page"):
            DialoutProbe(client).node_is_idle()
        self.assertEqual(len(client.calls), 1)

    def test_page_budget_refuses_continuation_but_accepts_a_final_page(self):
        for finished in (False, True):
            with self.subTest(finished=finished):
                pages = [self.page([{"id": index}], f"?offset={index + 1}", offset=index, limit=1)
                         for index in range(PEXIP_MAX_LIST_PAGES)]
                if finished:
                    pages[-1]["meta"]["next"] = None
                client = StubPexip(pages)
                if finished:
                    self.assertEqual(len(client.participants_all(limit=1)), PEXIP_MAX_LIST_PAGES)
                else:
                    with self.assertRaisesRegex(PexipError, "exceeded .* pages; listing incomplete"):
                        client.participants_all(limit=1)
                self.assertEqual(len(client.calls), PEXIP_MAX_LIST_PAGES)

    def test_malformed_pages_cannot_become_empty_success(self):
        bad_pages = [[], {}, {"objects": {}}, {"objects": [None]},
                     {"objects": [], "meta": None}, {"objects": [], "meta": []}]
        for payload in bad_pages:
            with self.subTest(payload=payload):
                client = StubPexip([payload])
                with self.assertRaisesRegex(PexipError, "invalid"):
                    client.participants_all()
                self.assertEqual(len(client.calls), 1)

    def test_malformed_continuation_is_refused(self):
        bad_links = [True, False, 1, {}, " ", "https://[", "?offset=bad", "?offset=-1",
                     "?offset=1.2", "?offset=", "?limit=0&offset=2", "?limit=-1&offset=2",
                     "?offset=1&offset=2", "?limit=1&limit=2&offset=2", "/other/?offset=1"]
        for link in bad_links:
            with self.subTest(link=link):
                client = StubPexip([self.page([{"id": 1}], link)])
                with self.assertRaises(PexipError):
                    client.participants_all()
                self.assertEqual(len(client.calls), 1)

    def test_invalid_fallback_numbers_refuse_instead_of_guessing_progress(self):
        for fields in ({"offset": None}, {"offset": -1}, {"offset": True},
                       {"limit": "no"}, {"limit": 0}, {"limit": 1.5}):
            with self.subTest(fields=fields):
                payload = self.page([{"id": 1}], "?conference=ignored")
                payload["meta"].update(fields)
                client = StubPexip([payload])
                with self.assertRaisesRegex(PexipError, "invalid pagination"):
                    client.participants_all()
                self.assertEqual(len(client.calls), 1)

    def test_minimal_link_advances_an_explicit_start_offset_and_preserves_filters(self):
        client = StubPexip([
            self.page([{"id": 10}], "https://other.invalid" + self.PATH + "?limit=2&conference=wrong",
                      offset=10, limit=2),
            self.page([{"id": 12}], offset=12),
        ])
        result = client._list(self.PATH, {"offset": 10, "conference": "Class A", "limit": 2})
        self.assertEqual([row["id"] for row in result], [10, 12])
        self.assertEqual(client.calls[1][1:3],
                         (self.PATH, {"conference": "Class A", "limit": "2", "offset": 12}))

    def test_history_cap_is_intentional_but_unfilled_cap_still_refuses_a_loop(self):
        for limit in (1, 2):
            with self.subTest(limit=limit):
                client = StubPexip([self.page([{"id": 1}], "?offset=0")])
                if limit == 1:
                    self.assertEqual(client.participant_history(limit=limit), [{"id": 1}])
                else:
                    with self.assertRaisesRegex(PexipError, "did not advance"):
                        client.participant_history(limit=limit)
                self.assertEqual(len(client.calls), 1)

    def test_partial_listing_never_authorizes_an_exact_participant_hangup(self):
        participant = {"id": "owned", "conference": "class"}
        plan = prepare_participant_hangup(StubPexip([{"objects": [participant]}]), "owned")
        client = StubPexip([self.page([participant], "?offset=0")])
        with patch.object(client, "disconnect_participant") as disconnect:
            with self.assertRaisesRegex(PexipError, "listing incomplete"):
                apply_participant_hangup(client, plan)
        disconnect.assert_not_called()

    def test_failed_alias_listing_does_not_publish_partial_cache_or_return_absent(self):
        client = StubPexip([self.page([{"name": "Class A", "aliases": [{"alias": "60001"}]}],
                                      "?offset=0")])
        for _attempt in range(2):
            with self.assertRaisesRegex(PexipError, "conference listing failed"):
                client.find_participant("60001", ["room@example.org"])
        self.assertEqual(client._alias_names, {})
        self.assertEqual(len(client.calls), 1)
