"""CodecClient command building/response handling with a stubbed transport."""

import ssl
import traceback
import unittest
from unittest import mock
from urllib.error import HTTPError

from sentinel.codec import CodecClient, CodecCommandError
from sentinel.config import DeviceConfig

DIAL_OK_CE = b"""<?xml version="1.0"?>
<Command>
  <DialResult status="OK">
    <CallId>42</CallId>
    <ConferenceId>7</ConferenceId>
  </DialResult>
</Command>
"""

DIAL_ERROR = b"""<?xml version="1.0"?>
<Command>
  <DialResult status="Error">
    <Reason>Invalid number</Reason>
  </DialResult>
</Command>
"""

DISCONNECT_OK = b"""<?xml version="1.0"?>
<Command><DisconnectResult status="OK"/></Command>
"""

DISCONNECT_ERROR = b"""<?xml version="1.0"?>
<Command><DisconnectResult status="Error"><Reason>No such command</Reason></DisconnectResult></Command>
"""


class StubClient(CodecClient):
    """Records posted XML and plays back canned responses in order."""

    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)
        self.posted = []

    def post_command(self, device, xml_str):
        self.posted.append(xml_str)
        return self.responses.pop(0)


def make_device():
    return DeviceConfig(name="Room A", school="Brookside", ip="10.0.0.1")


class DialTests(unittest.TestCase):
    def test_dial_builds_command_and_parses_call_id(self):
        client = StubClient([DIAL_OK_CE])
        result = client.dial(make_device(), "70001@example.org")
        self.assertEqual(result["call_id"], "42")
        self.assertEqual(result["conference_id"], "7")
        xml = client.posted[0]
        self.assertIn('<Dial command="True">', xml)
        self.assertIn("<Number>70001@example.org</Number>", xml)
        self.assertIn("<Protocol>Sip</Protocol>", xml)

    def test_dial_error_raises_with_reason(self):
        client = StubClient([DIAL_ERROR])
        with self.assertRaises(CodecCommandError) as ctx:
            client.dial(make_device(), "bogus")
        self.assertIn("Invalid number", str(ctx.exception))

    def test_zoom_dial_sends_the_host_key_but_errors_hide_it(self):
        for passcode in ("4321", ""):
            number = f"81234567890.{passcode}..987654@eu01.zoomcrc.com:5060"
            responses = [DIAL_ERROR, b"not xml", (
                '<Command><DialResult status="Error"><Reason>Rejected '
                f'{number}</Reason></DialResult></Command>').encode()]
            for response in responses:
                with self.subTest(passcode=passcode, response=response):
                    client = StubClient([response])
                    try:
                        client.dial(make_device(), number)
                    except CodecCommandError as exc:
                        error = str(exc)
                        stack = traceback.format_exc()
                    else:
                        self.fail("rejected dial should fail")
                    self.assertIn(number, client.posted[0])
                    self.assertNotIn("987654", error)
                    self.assertNotIn("987654", stack)
                    self.assertIn(f"81234567890.{passcode}..[hidden]", error)

    def test_dial_escapes_xml_metacharacters(self):
        client = StubClient([DIAL_OK_CE])
        client.dial(make_device(), 'a&b<c>"d"@x.org')
        self.assertIn("a&amp;b&lt;c&gt;&quot;d&quot;@x.org", client.posted[0])

    def test_unparseable_response_is_command_error(self):
        client = StubClient([b"<html>login page</html> <"])
        with self.assertRaises(CodecCommandError):
            client.dial(make_device(), "70001@example.org")


class DisconnectTests(unittest.TestCase):
    def test_disconnect_with_call_id(self):
        client = StubClient([DISCONNECT_OK])
        self.assertTrue(client.disconnect_call(make_device(), "42"))
        self.assertIn("<CallId>42</CallId>", client.posted[0])

    def test_disconnect_all_falls_back_to_disconnectall(self):
        # First form rejected (older TC), fallback DisconnectAll accepted.
        client = StubClient([DISCONNECT_ERROR, DISCONNECT_OK])
        self.assertTrue(client.disconnect_call(make_device()))
        self.assertIn("<Disconnect command=\"True\">", client.posted[0])
        self.assertIn("<DisconnectAll", client.posted[1])

    def test_disconnect_with_call_id_does_not_fall_back(self):
        client = StubClient([DISCONNECT_ERROR])
        with self.assertRaises(CodecCommandError):
            client.disconnect_call(make_device(), "42")
        self.assertEqual(len(client.posted), 1)


class ProtocolFallbackAuthTests(unittest.TestCase):
    """An auth rejection must surface as itself, not as the fallback's error.

    With protocol "auto" a 401 on https used to fall through to plain http
    against port 443, whose "400 Bad Request — plain HTTP request was sent
    to HTTPS port" then overwrote the 401 as the reported error (the
    Yorkview incident: a wrong password reported as a mystery 400)."""

    def _client_with(self, per_protocol):
        client = CodecClient()
        attempts = []

        def fake_once(ip, port, protocol, username, password, path, data=None):
            attempts.append(protocol)
            outcome = per_protocol[protocol]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        client._request_once = fake_once
        return client, attempts

    def test_auth_rejection_raises_immediately_without_fallback(self):
        client, attempts = self._client_with({
            "https": HTTPError("https://10.0.0.9/putxml", 401, "Unauthorized", None, None),
            "http": HTTPError("http://10.0.0.9:443/putxml", 400, "Bad Request", None, None),
        })
        with mock.patch("sentinel.codec.socket.create_connection"):
            with self.assertRaises(HTTPError) as ctx:
                client._request(make_device(), "/putxml", data=b"<x/>")
        self.assertEqual(ctx.exception.code, 401)
        self.assertEqual(attempts, ["https"])   # no plain-http fallback

    def test_transport_failure_still_falls_back_to_http(self):
        client, attempts = self._client_with({
            "https": ssl.SSLError("handshake failure"),
            "http": b"<ok/>",
        })
        with mock.patch("sentinel.codec.socket.create_connection"):
            body, proto, _lat = client._request(make_device(), "/getxml")
        self.assertEqual(body, b"<ok/>")
        self.assertEqual(proto, "http")
        self.assertEqual(attempts, ["https", "http"])


if __name__ == "__main__":
    unittest.main()
