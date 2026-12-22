"""What the HttpFeedback repair (codec_fixes.plan_for) will do to a codec,
decided without one.

`plan_for` is pure precisely so this is testable: it is the function that
decides which registrations get deleted off live classroom codecs. Two
failures matter. Deleting a slot that still posts to a live server ends
telemetry nobody notices is gone. Keeping a slot that posts to a retired
server (the 2022 node, and Cisco TMS since 2026-12-03) leaves a codec
warning forever about a server that will never answer.
"""

import functools
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from sentinel.codec_fixes import deregister, plan_for, register
from sentinel.config import HttpFeedbackConfig, RetiredFeedbackServer

# Made-up retired servers in the shape of config.http_feedback (#473).
DECOMMISSIONED_NODE = "192.0.2.226"
_PORTAL = "portal.legacy.example.org"
TMS_HOST, TMS_IP, TMS_PUBLIC_IP = "tms.example.org", "192.0.2.228", "198.51.100.207"
HTTP_FEEDBACK = HttpFeedbackConfig(retired_servers=(
    RetiredFeedbackServer(hosts=(DECOMMISSIONED_NODE, _PORTAL),
                          reason=f"points at {DECOMMISSIONED_NODE}, decommissioned 2022-08-26"),
    RetiredFeedbackServer(hosts=(TMS_HOST, TMS_IP, TMS_PUBLIC_IP),
                          reason="points at Cisco TMS, retired 2026-12-03"),
))
RETIRED = HTTP_FEEDBACK.retired_hosts()
plan = functools.partial(plan_for, retired=RETIRED)

TMS = f"https://{TMS_HOST}/tms/public/feedback/code.aspx"
TMS_BY_IP = f"https://{TMS_IP}/tms/public/feedback/code.aspx"
TMS_BY_PUBLIC_IP = f"https://{TMS_PUBLIC_IP}/tms/public/feedback/code.aspx"
# Upper-cased: the retired-host match ignores case.
STALE = f"https://{_PORTAL.upper()}/tms/event/9z76ssr/abc123/"
# A feedback server that still exists.
LIVE = "https://monitor.example.org/feedback"
LIVE_2 = "https://other.example.org/feedback"


def slot(n, url, status, expressions=()):
    return (str(n), url, status, list(expressions))


def removed(slots):
    return sorted(r[0] for r in plan(slots)[0])


class NoRetiredServersConfigured(unittest.TestCase):
    """Without an http_feedback block the repair retires nothing (#473)."""

    def test_a_slot_to_a_retired_host_is_left_alone(self):
        for retired in (None, {}, HttpFeedbackConfig().retired_hosts()):
            self.assertEqual(plan_for([slot(1, TMS, "OK"), slot(2, STALE, "OK")],
                                      retired), ([], []))

    def test_failed_slot_repair_still_works(self):
        removals, repairs = plan_for([slot(1, LIVE, "Failed"), slot(2, LIVE, "Failed")])
        self.assertEqual([r[0] for r in removals], ["2"])
        self.assertEqual([r[0] for r in repairs], ["1"])


class RetiredServers(unittest.TestCase):
    def test_every_tms_address_is_removed_whatever_its_status(self):
        # OK only means the codec has not posted since TMS went away.
        for url in (TMS, TMS_BY_IP, TMS_BY_PUBLIC_IP):
            for status in ("OK", "Failed"):
                with self.subTest(url=url, status=status):
                    removals, repairs = plan([slot(1, url, status)])
                    self.assertEqual([r[0] for r in removals], ["1"])
                    self.assertIn("TMS", removals[0][3])
                    self.assertEqual(repairs, [])

    def test_the_decommissioned_node_is_removed_even_when_OK(self):
        removals, _repairs = plan([slot(4, STALE, "OK")])
        self.assertEqual([r[0] for r in removals], ["4"])
        self.assertIn("2022", removals[0][3])

    def test_a_room_with_only_retired_slots_ends_with_none(self):
        """Sentinel polls; it consumes no feedback. A room left with no
        slot loses nothing, where a kept retired slot warns forever."""
        self.assertEqual(removed([slot(1, TMS, "OK"), slot(2, TMS, "OK"),
                                  slot(3, STALE, "Failed")]),
                         ["1", "2", "3"])

    def test_a_retired_slot_is_never_re_registered(self):
        _removals, repairs = plan([slot(1, TMS, "Failed")])
        self.assertEqual(repairs, [])

    def test_a_live_slot_beside_retired_ones_is_left_alone(self):
        removals, repairs = plan([slot(1, TMS, "OK"),
                                      slot(2, LIVE, "OK"),
                                      slot(3, STALE, "Failed")])
        self.assertEqual(sorted(r[0] for r in removals), ["1", "3"])
        self.assertEqual(repairs, [])


class LiveServers(unittest.TestCase):
    def test_a_room_with_nothing_retired_or_failing_is_left_alone(self):
        self.assertEqual(plan([slot(1, LIVE, "OK"), slot(2, LIVE, "OK")]),
                         ([], []))

    def test_a_duplicate_live_url_is_removed_only_when_something_fails(self):
        self.assertEqual(removed([slot(1, LIVE, "OK"), slot(2, LIVE, "OK")]),
                         [])
        self.assertEqual(removed([slot(1, LIVE, "OK"), slot(2, LIVE, "OK"),
                                  slot(3, LIVE_2, "Failed")]), ["2"])

    def test_a_rooms_only_live_route_is_re_registered_never_deleted(self):
        removals, repairs = plan([slot(1, LIVE, "Failed", ["/Event"]),
                                      slot(2, TMS, "OK")])
        self.assertEqual([r[0] for r in removals], ["2"])
        self.assertEqual([(p[0], p[4], p[3]) for p in repairs],
                         [("1", LIVE, ["/Event"])])

    def test_a_failed_live_slot_next_to_a_working_one_is_not_touched(self):
        self.assertEqual(plan([slot(1, LIVE, "OK"),
                                   slot(2, LIVE_2, "Failed")]), ([], []))

    def test_a_live_route_always_survives(self):
        for slots in ([slot(1, LIVE, "Failed")],
                      [slot(1, LIVE, "Failed"), slot(2, LIVE, "Failed")],
                      [slot(1, LIVE, "Failed"), slot(2, STALE, "Failed"),
                       slot(3, TMS, "Failed")]):
            with self.subTest(slots=[s[1] for s in slots]):
                removals, repairs = plan(slots)
                kept = {s[0] for s in slots if s[1] == LIVE} \
                    - {r[0] for r in removals}
                self.assertTrue(kept, "a live URL keeps at least one slot")


class FeedbackXmlTests(unittest.TestCase):
    def test_register_preserves_xml_characters_as_values(self):
        codec = mock.Mock()
        codec.post_command.return_value = b'<Command><Result status="OK"/></Command>'
        device = object()
        url = 'https://monitor.example.org/feedback?a=1&b=<value>"\''
        slot = '1<&>"\''
        expressions = ['/Status/Call[Name="A&B"]', '</Expression><Injected/>']
        register(codec, device, slot, url, expressions)
        codec.post_command.assert_called_once()
        self.assertIs(codec.post_command.call_args.args[0], device)
        root = ET.fromstring(codec.post_command.call_args.args[1])
        command = root.find("./HttpFeedback/Register")
        self.assertEqual(command.findtext("ServerUrl"), url)
        self.assertEqual(command.findtext("FeedbackSlot"), slot)
        self.assertEqual(command.findtext("Format"), "XML")
        self.assertEqual([e.text for e in command.findall("Expression")], expressions)
        self.assertEqual([e.get("item") for e in command.findall("Expression")],
                         ["1", "2"])
        self.assertEqual([e.tag for e in command],
                         ["ServerUrl", "Format", "FeedbackSlot", "Expression", "Expression"])
        self.assertIsNone(root.find(".//Injected"))

    def test_deregister_preserves_xml_characters_in_the_slot(self):
        codec = mock.Mock()
        codec.post_command.return_value = b'<Command><Result status="OK"/></Command>'
        slot = '1<&>"\''
        deregister(codec, object(), slot)
        root = ET.fromstring(codec.post_command.call_args.args[1])
        command = root.find("./HttpFeedback/Deregister")
        self.assertEqual(command.findtext("FeedbackSlot"), slot)
        self.assertEqual([e.tag for e in command], ["FeedbackSlot"])


if __name__ == "__main__":
    unittest.main()
