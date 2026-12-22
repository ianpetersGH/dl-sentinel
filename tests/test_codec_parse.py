"""CodecClient.parse_status against representative TC and CE /Status XML."""

import unittest

from sentinel.codec import CodecClient

CE_IDLE_REGISTERED = b"""<?xml version="1.0"?>
<Status product="Cisco Codec">
  <SystemUnit>
    <ProductId>Cisco Webex Room Kit Plus</ProductId>
    <Software><Version>ce9.15.3</Version></Software>
    <Uptime>123456</Uptime>
  </SystemUnit>
  <SIP>
    <Proxy item="1"><Status>Active</Status></Proxy>
    <Registration item="1">
      <Status>Registered</Status>
      <URI>18100@example.org</URI>
    </Registration>
  </SIP>
</Status>
"""

# TC7 layout: Call entries nested under a wrapper Call element, plus the
# two decoys the parser must skip when reading registration state:
# SIP/Proxy/Status precedes Registration in document order, and TC7 echoes
# a CUCM profile under Experimental with its own Registration element.
TC_IN_CALL_WITH_DECOYS = b"""<?xml version="1.0"?>
<Status>
  <SystemUnit>
    <ProductId>Cisco TelePresence Codec C40</ProductId>
    <Software><Version>TC7.3.21</Version></Software>
    <Uptime>99</Uptime>
  </SystemUnit>
  <Experimental>
    <SIP>
      <Profile item="1">
        <CUCM><Registration item="1"><Status>Failed</Status></Registration></CUCM>
      </Profile>
    </SIP>
  </Experimental>
  <SIP>
    <Proxy item="1"><Status>Active</Status></Proxy>
    <Registration item="1"><Status>Registered</Status></Registration>
  </SIP>
  <Call>
    <Call item="1">
      <RemoteNumber>18102@example.org</RemoteNumber>
      <Duration>1234</Duration>
      <Direction>Outgoing</Direction>
      <Status>Connected</Status>
      <Protocol>Sip</Protocol>
    </Call>
  </Call>
</Status>
"""

CE_UNREGISTERED_WITH_DIAG = b"""<?xml version="1.0"?>
<Status>
  <SystemUnit><ProductId>Cisco Webex Room Kit Mini</ProductId></SystemUnit>
  <SIP>
    <Registration item="1"><Status>Failed</Status></Registration>
  </SIP>
  <Diagnostics>
    <Message item="1"><Level>Warning</Level><Description>NTP not synced</Description></Message>
  </Diagnostics>
</Status>
"""

CE_DIAG_DETAILED = b"""<?xml version="1.0"?>
<Status>
  <SystemUnit><ProductId>Cisco Webex Room Kit</ProductId></SystemUnit>
  <Diagnostics>
    <Message item="1"><Type>NTP</Type><Level>Warning</Level>
      <Description>NTP not synchronized</Description><References>level:1</References></Message>
    <Message item="2"><Type>CameraDetected</Type><Level>Error</Level>
      <Description>no camera connected</Description></Message>
    <Message item="3"><Type>Cosmetic</Type><Level>Info</Level>
      <Description>nothing to see</Description></Message>
  </Diagnostics>
</Status>
"""

CE_DIAG_BARE = b"""<?xml version="1.0"?>
<Status>
  <SystemUnit><ProductId>Cisco TelePresence SX20</ProductId></SystemUnit>
  <Diagnostics>
    <Message item="1"><Level>Error</Level></Message>
  </Diagnostics>
</Status>
"""

H323_REGISTERED_ONLY = b"""<?xml version="1.0"?>
<Status>
  <SystemUnit><ProductId>Cisco TelePresence SX80</ProductId></SystemUnit>
  <H323>
    <Gatekeeper item="1"><Status>Registered</Status></Gatekeeper>
  </H323>
</Status>
"""

CE_ASSET_DECOYS_BEFORE_SYSTEM_UNIT = b"""<?xml version="1.0"?>
<Status xmlns="urn:cisco:codec">
  <Cameras><Camera item="1"><Model>Precision 60 Camera</Model></Camera></Cameras>
  <Network><CDP><Version>1</Version>
    <SoftwareVersion>Cisco IOS Software, C2960X</SoftwareVersion></CDP></Network>
  <SystemUnit>
    <ProductId>Cisco Webex Codec Plus</ProductId>
    <Software><Version>ce10.8.2.5.ed4f9434f88</Version></Software>
  </SystemUnit>
</Status>
"""

LEGACY_ASSET_LAYOUT_WITHOUT_SYSTEM_UNIT = b"""<?xml version="1.0"?>
<Status>
  <Product><Model>Cisco TelePresence Codec C20</Model></Product>
  <Software><SoftwareVersion>TC7.3.21</SoftwareVersion></Software>
</Status>
"""


class ParseStatusTests(unittest.TestCase):
    def test_wrong_root_is_unavailable_not_an_empty_call_list(self):
        from xml.etree.ElementTree import ParseError
        for body in (b"<html/>", b"<Configuration/>",
                     b"<Error>unauthorized</Error>",
                     b"<html><Status><Call/></Status></html>"):
            with self.subTest(body=body), self.assertRaises(ParseError):
                CodecClient.parse_status(body)

    def test_a_real_empty_status_is_a_valid_empty_call_list(self):
        for body in (b"<Status/>", b'<Status xmlns="urn:cisco:codec"/>'):
            with self.subTest(body=body):
                self.assertEqual(CodecClient.parse_status(body)["calls"], [])

    def test_ce_idle_registered(self):
        parsed = CodecClient.parse_status(CE_IDLE_REGISTERED)
        self.assertEqual(parsed["model"], "Cisco Webex Room Kit Plus")
        self.assertEqual(parsed["sw_version"], "ce9.15.3")
        self.assertEqual(parsed["uptime_sec"], 123456)
        self.assertEqual(parsed["calls"], [])
        self.assertIs(parsed["sip_registered"], True)
        self.assertEqual(parsed["sip_uri"], "18100@example.org")
        self.assertIsNone(parsed["h323_registered"])
        self.assertFalse(parsed["diagnostics_warning"])

    def test_tc_call_parsed_from_wrapper_layout(self):
        parsed = CodecClient.parse_status(TC_IN_CALL_WITH_DECOYS)
        self.assertEqual(len(parsed["calls"]), 1)
        call = parsed["calls"][0]
        self.assertEqual(call["remote"], "18102@example.org")
        self.assertEqual(call["duration"], "1234")
        self.assertEqual(call["direction"], "Outgoing")
        self.assertEqual(call["status"], "Connected")
        self.assertEqual(call["protocol"], "Sip")

    def test_registration_ignores_proxy_and_experimental_decoys(self):
        # Regression for commit 70653dc: the Experimental CUCM echo says
        # "Failed" and SIP/Proxy/Status says "Active"; the real
        # Registration/Status says "Registered" and must win.
        parsed = CodecClient.parse_status(TC_IN_CALL_WITH_DECOYS)
        self.assertIs(parsed["sip_registered"], True)

    def test_unregistered_and_diagnostics_warning(self):
        parsed = CodecClient.parse_status(CE_UNREGISTERED_WITH_DIAG)
        self.assertIs(parsed["sip_registered"], False)
        self.assertIsNone(parsed["sip_uri"])
        self.assertTrue(parsed["diagnostics_warning"])
        self.assertEqual(parsed["diagnostics_messages"],
                         [{"level": "Warning", "type": None,
                           "description": "NTP not synced"}])

    def test_diagnostics_messages_capture_type_and_level(self):
        parsed = CodecClient.parse_status(CE_DIAG_DETAILED)
        self.assertEqual(parsed["diagnostics_messages"], [
            {"level": "Warning", "type": "NTP", "description": "NTP not synchronized"},
            {"level": "Error", "type": "CameraDetected", "description": "no camera connected"},
        ])

    def test_diagnostics_without_description_degrades_gracefully(self):
        parsed = CodecClient.parse_status(CE_DIAG_BARE)
        self.assertTrue(parsed["diagnostics_warning"])
        self.assertEqual(parsed["diagnostics_messages"],
                         [{"level": "Error", "type": None, "description": None}])

    def test_ok_codec_has_no_diagnostics_messages(self):
        parsed = CodecClient.parse_status(CE_IDLE_REGISTERED)
        self.assertEqual(parsed["diagnostics_messages"], [])

    def test_h323_only_registration(self):
        parsed = CodecClient.parse_status(H323_REGISTERED_ONLY)
        self.assertIsNone(parsed["sip_registered"])
        self.assertIs(parsed["h323_registered"], True)

    def test_asset_identity_is_anchored_to_namespaced_system_unit(self):
        parsed = CodecClient.parse_status(CE_ASSET_DECOYS_BEFORE_SYSTEM_UNIT)
        self.assertEqual(parsed["model"], "Cisco Webex Codec Plus")
        self.assertEqual(parsed["sw_version"], "ce10.8.2.5.ed4f9434f88")

    def test_asset_identity_falls_back_for_legacy_layout_without_system_unit(self):
        parsed = CodecClient.parse_status(LEGACY_ASSET_LAYOUT_WITHOUT_SYSTEM_UNIT)
        self.assertEqual(parsed["model"], "Cisco TelePresence Codec C20")
        self.assertEqual(parsed["sw_version"], "TC7.3.21")

    def test_malformed_uptime_is_none(self):
        xml = b"<Status><SystemUnit><Uptime>soon</Uptime></SystemUnit></Status>"
        self.assertIsNone(CodecClient.parse_status(xml)["uptime_sec"])


if __name__ == "__main__":
    unittest.main()
