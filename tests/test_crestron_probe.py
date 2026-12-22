"""Direct tests for the read-only Crestron CTP service boundary."""

import socket
import unittest
from unittest import mock

from sentinel import crestron

# Stonegate's DMPS, verbatim (2026-08-10). Identical at 2.5s and 12s read
# timeouts, which is what ruled timing out as the explanation.
STONEGATE = "REDIRECT:Connect to Secure Port 41797.\r\n"


class SecurePortTests(unittest.TestCase):
    def test_a_redirect_reply_yields_the_port(self):
        self.assertEqual(crestron._secure_port(STONEGATE), "41797")

    def test_matching_is_case_insensitive(self):
        self.assertEqual(
            crestron._secure_port("redirect:connect to secure port 41797."),
            "41797")

    def test_a_redirect_without_a_number_is_still_a_redirect(self):
        self.assertEqual(
            crestron._secure_port("REDIRECT:Connect to Secure Port."),
            "unknown")

    def test_ordinary_console_output_is_not_a_redirect(self):
        for text in ("DMPS3-300-C Cntrl Eng [v1.501.0013]", "", None,
                     "Bad Command"):
            with self.subTest(text=text):
                self.assertIsNone(crestron._secure_port(text))

    def test_the_word_redirect_alone_does_not_match(self):
        self.assertIsNone(
            crestron._secure_port("redirect logic for display routing"))


class FakeSocket:
    def __init__(self, recv_values=(), send_error=None, close_error=None):
        self.recv_values = list(recv_values)
        self.send_error = send_error
        self.close_error = close_error
        self.sent = []
        self.timeouts = []
        self.closed = False

    def settimeout(self, value):
        self.timeouts.append(value)

    def recv(self, _size):
        if not self.recv_values:
            raise socket.timeout()
        value = self.recv_values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def sendall(self, value):
        if self.send_error:
            raise self.send_error
        self.sent.append(value)

    def close(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


class ReceiveTests(unittest.TestCase):
    def test_recv_drains_available_chunks_then_stops_on_timeout(self):
        connection = FakeSocket([b"one", b"two"])
        self.assertEqual(
            crestron._recv_available(connection, 2.5), b"onetwo")
        self.assertEqual(connection.timeouts, [2.5, 0.4, 0.4])

    def test_recv_stops_on_eof(self):
        connection = FakeSocket([b"one", b""])
        self.assertEqual(
            crestron._recv_available(connection, 2.5), b"one")


class LivenessTests(unittest.TestCase):
    def test_open_connection_is_live_and_closed(self):
        connection = FakeSocket()
        with mock.patch.object(
                crestron.socket, "create_connection",
                return_value=connection) as connect:
            self.assertEqual(crestron.check_liveness("10.1.2.3"), "open")
        connect.assert_called_once_with(
            ("10.1.2.3", crestron.LIVENESS_PORT),
            timeout=crestron.CONNECT_TIMEOUT)
        self.assertTrue(connection.closed)

    def test_refused_timeout_and_os_errors_remain_distinct(self):
        cases = (
            (ConnectionRefusedError(), "refused"),
            (socket.timeout(), "timeout"),
            (TimeoutError(), "timeout"),
            (OSError("no route"), "error:no route"),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__), mock.patch.object(
                    crestron.socket, "create_connection", side_effect=error):
                self.assertEqual(
                    crestron.check_liveness("10.1.2.3"), expected)


class ProbeTests(unittest.TestCase):
    def run_probe(self, replies, connection=None):
        connection = connection or FakeSocket()
        with mock.patch.object(crestron, "check_liveness", return_value="open"), \
                mock.patch.object(crestron.socket, "create_connection",
                                  return_value=connection), \
                mock.patch.object(crestron, "_recv_available",
                                  side_effect=replies):
            result = crestron.probe_one("10.1.2.3")
        return result, connection

    def test_success_sends_only_the_fixed_read_only_allowlist(self):
        result, connection = self.run_probe([
            b"DMPS3 prompt", b"", b"version", b"program", b"dm config"])

        self.assertEqual(result["status"], "probed")
        self.assertEqual(result["commands"], {
            "ver": "version",
            "progcomments": "program",
            "dumpdmipconfig": "dm config",
        })
        self.assertEqual(connection.sent, [
            b"\r\n",
            b"ver\r\n",
            b"progcomments\r\n",
            b"dumpdmipconfig\r\n",
        ])
        self.assertTrue(connection.closed)

    def test_banner_auth_prompt_stops_without_sending_credentials(self):
        result, connection = self.run_probe([b"Password:"])
        self.assertEqual(result["status"], "auth_required")
        self.assertTrue(result["auth_required"])
        self.assertEqual(connection.sent, [])
        self.assertTrue(connection.closed)

    def test_nudge_auth_prompt_stops_before_commands(self):
        result, connection = self.run_probe([b"", b"Username:"])
        self.assertEqual(result["status"], "auth_required")
        self.assertEqual(connection.sent, [b"\r\n"])

    def test_secure_redirect_stops_before_commands(self):
        result, connection = self.run_probe([b"", STONEGATE.encode()])
        self.assertEqual(result["status"], "secure_ctp_required")
        self.assertEqual(result["secure_port"], "41797")
        self.assertEqual(connection.sent, [b"\r\n"])

    def test_secure_redirect_during_commands_stops_the_allowlist(self):
        result, connection = self.run_probe(
            [b"", b"", STONEGATE.encode()])
        self.assertEqual(result["status"], "secure_ctp_required")
        self.assertEqual(connection.sent, [b"\r\n", b"ver\r\n"])

    def test_auth_word_in_command_output_is_recorded_without_auth_attempt(self):
        result, connection = self.run_probe([
            b"", b"", b"version password policy", b"comments", b"dm"])
        self.assertEqual(result["status"], "probed")
        self.assertTrue(result["auth_required"])
        self.assertEqual(len(connection.sent), 4)

    def test_mid_probe_error_is_structured_and_socket_is_closed(self):
        connection = FakeSocket(send_error=OSError("write failed"))
        result, connection = self.run_probe([b""], connection)
        self.assertEqual(result["status"], "error_mid_probe")
        self.assertEqual(result["error"], "OSError: write failed")
        self.assertTrue(connection.closed)

    def test_close_failure_does_not_replace_probe_result(self):
        connection = FakeSocket(close_error=OSError("close failed"))
        result, _connection = self.run_probe(
            [b"", b"", b"version", b"comments", b"dm"], connection)
        self.assertEqual(result["status"], "probed")

    def test_connection_failures_are_structured(self):
        cases = (
            (ConnectionRefusedError(), "refused"),
            (socket.timeout(), "timeout"),
            (OSError("network down"), "error"),
        )
        for error, reason in cases:
            with self.subTest(reason=reason), \
                    mock.patch.object(crestron, "check_liveness",
                                      return_value="timeout"), \
                    mock.patch.object(crestron.socket, "create_connection",
                                      side_effect=error):
                result = crestron.probe_one("10.1.2.3")
            self.assertEqual(result["status"], "unreachable")
            self.assertEqual(result["ctp_fail_reason"], reason)
            if reason == "error":
                self.assertEqual(result["error"], "OSError: network down")


class FleetResultTests(unittest.TestCase):
    def test_inventory_identity_and_progress_are_structured(self):
        controllers = [{
            "asset_id": "DMPS-001",
            "school": "Brookside",
            "room": "DL Room",
            "model": "DMPS3-300-C",
            "ip": "10.1.2.3",
        }]
        progress = []
        with mock.patch.object(crestron, "probe_one", return_value={
                "ip": "10.1.2.3", "status": "probed",
                "liveness_443": "open"}):
            results = crestron.probe_controllers(
                controllers,
                progress_fn=lambda *args: progress.append(args))

        self.assertEqual(results[0]["asset_id"], "DMPS-001")
        self.assertEqual(results[0]["room"], "DL Room")
        self.assertEqual(progress[0][0:2], (1, 1))
        self.assertIs(progress[0][2], controllers[0])
        self.assertIs(progress[0][3], results[0])

    def test_progress_callback_is_optional(self):
        with mock.patch.object(crestron, "probe_one", return_value={
                "ip": "10.1.2.3", "status": "probed"}):
            results = crestron.probe_controllers([{
                "asset_id": "A", "school": "S", "room": "R",
                "model": "M", "ip": "10.1.2.3"}])
        self.assertEqual(len(results), 1)

    def test_host_alive_uses_ctp_or_the_independent_port(self):
        self.assertTrue(crestron.host_alive({
            "status": "probed", "liveness_443": "timeout"}))
        self.assertTrue(crestron.host_alive({
            "status": "auth_required", "liveness_443": "timeout"}))
        self.assertTrue(crestron.host_alive({
            "status": "unreachable", "liveness_443": "refused"}))
        self.assertFalse(crestron.host_alive({
            "status": "unreachable", "liveness_443": "timeout"}))


if __name__ == "__main__":
    unittest.main()
