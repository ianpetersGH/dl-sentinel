"""Entry-point argument parsing.

app.py had 0% coverage (audit §4 item 10), and it showed: the
--check-config PR rewrote the parser and dropped --db while _serve still
read args.db, so a plain `python dl_sentinel.py` crashed at startup with
AttributeError — the exact "starts but exits immediately" failure the
one-pager troubleshooting table exists for. These tests pin every
attribute _serve and _check_config actually consume.
"""

import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from sentinel.app import build_parser, claim_port, main, source_checkout
from sentinel.config import load_config
from sentinel.constants import CONFIG_PATH, DB_PATH
from sentinel.web import run_server


class ParserDefaults(unittest.TestCase):
    def test_zero_argument_invocation_supplies_everything_serve_reads(self):
        args = build_parser().parse_args([])
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 8080)
        self.assertEqual(args.config, CONFIG_PATH)
        self.assertEqual(args.db, DB_PATH)
        self.assertFalse(args.check_config)
        self.assertFalse(args.allow_source_checkout)

    def test_overrides_parse(self):
        args = build_parser().parse_args(
            ["--host", "127.0.0.1", "--port", "9090",
             "--config", "alt.json", "--db", "alt.db"])
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 9090)
        self.assertEqual(args.config, Path("alt.json"))
        self.assertEqual(args.db, Path("alt.db"))


class CheckConfigTests(unittest.TestCase):
    """--check-config end to end (#177): the one entry-point mode that can
    run without a server, so it gets a real exercise rather than parser
    assertions alone."""

    def _write_config(self, payload):
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as tmp:
            self.addCleanup(Path(tmp.name).unlink)
            json.dump(payload, tmp)
        return tmp.name

    def test_a_valid_config_prints_the_effective_form_and_exits_0(self):
        path = self._write_config({
            "devices": [{"name": "Room A", "school": "Brookside",
                         "ip": "10.0.0.1"}],
            "unrecognised_key": True,
        })
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--check-config", "--config", path])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Config file OK", text)
        self.assertIn("Room A", text)
        # Warnings must be surfaced, not swallowed — a misspelled key that
        # silently does nothing is what the warning exists to catch.
        self.assertIn("unrecognised_key", text)

    def test_pattern_blocks_print_as_written_and_exit_0(self):
        """2.17.0's config patch adds fleet_policy.volatile_settings and a
        connection_types name_pattern. Both load as compiled patterns, which
        json.dumps cannot print: --check-config crashed, and the upgrader's
        config step failed every 2.15 -> 2.17.0 upgrade (2.17.1)."""
        volatile = r"^Audio(?: \d+)? Input(?: \d+)? HDMI \d+ Mode(?: \d+)?$"
        path = self._write_config({
            "devices": [{"name": "Room A", "school": "Brookside",
                         "ip": "10.0.0.1"}],
            "fleet_policy": {"volatile_settings": [volatile]},
            "connection_types": [
                {"key": "partner", "label": "Partner", "name_pattern": r"\bcollege\b"},
                {"key": "regional", "label": "REGIONAL", "domains": ["vc.regional.example"]}],
        })
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--check-config", "--config", path])
        self.assertEqual(code, 0)
        effective = json.loads(out.getvalue().split("Effective configuration:\n", 1)[1])
        self.assertEqual(effective["fleet_policy"]["volatile_settings"], [volatile])
        self.assertEqual([t["name_pattern"] for t in effective["connection_types"]],
                         [r"\bcollege\b", None])

    def test_a_broken_config_prints_the_error_and_exits_1(self):
        path = self._write_config({"devices": []})
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["--check-config", "--config", path])
        self.assertEqual(code, 1)
        self.assertIn("Config error", err.getvalue())

    def test_a_missing_file_exits_1_with_the_path_named(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["--check-config", "--config", "/nope/absent.json"])
        self.assertEqual(code, 1)
        self.assertIn("absent.json", err.getvalue())

    def test_short_api_token_refuses_before_database_or_workers_start(self):
        token = "short-startup-token"
        path = self._write_config({
            "devices": [{"name": "Room A", "school": "Brookside",
                         "ip": "192.0.2.1"}],
            "web": {"secret_key": "test-secret", "api_token": token,
                    "users": [{"username": "operator", "password_hash": "h",
                               "role": "admin"}]}})
        cfg = load_config(Path(path))
        service = mock.Mock(config=cfg)
        # No service, socket, database or web server is started in this test.
        with mock.patch("sentinel.app.source_checkout", return_value=None), \
                mock.patch("sentinel.app.claim_port"), \
                mock.patch("sentinel.service.SentinelService", return_value=service) as build, \
                mock.patch("sentinel.db.DB") as db, \
                mock.patch("sentinel.web.run_server"), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(main(["--config", path]), 1)
        self.assertEqual(len(cfg.warnings), 1)
        self.assertIn("rotate the live token", errors.getvalue())
        self.assertNotIn(token, errors.getvalue())
        db.assert_not_called()
        build.assert_not_called()
        service.start.assert_not_called()


class SourceCheckoutGuardTests(unittest.TestCase):
    """The service refuses to start from a git checkout (2026-10-14: a
    laptop run of the real service recreated a deleted VMR on the
    production Pexip node within a second). `_serve` is stubbed in every
    test here: these tests must never be able to start the real service,
    whatever the guard does."""

    def setUp(self):
        patcher = mock.patch("sentinel.app._serve", return_value=0)
        self.serve = patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, argv, marker):
        err = io.StringIO()
        with mock.patch("sentinel.app.source_checkout", return_value=marker), \
                redirect_stderr(err):
            code = main(argv)
        return code, err.getvalue()

    def test_a_checkout_refuses_and_never_reaches_serve(self):
        marker = Path("/repo/.git")
        code, err = self.run_main([], marker)
        self.assertEqual(code, 2)
        self.serve.assert_not_called()
        self.assertIn(str(marker), err)          # \repo\.git on Windows
        self.assertIn("tools/sandbox_server.py", err)
        self.assertIn("--allow-source-checkout", err)

    def test_the_flag_lets_a_deliberate_live_test_through(self):
        code, _ = self.run_main(
            ["--allow-source-checkout", "--port", "8081",
             "--config", "/tmp/live-test-config.json",
             "--db", "/tmp/live-test.db"], Path("/repo/.git"))
        self.assertEqual(code, 0)
        self.serve.assert_called_once()
        self.assertEqual(self.serve.call_args.args[0].port, 8081)

    def test_the_flag_still_refuses_the_checkouts_own_config_or_db(self):
        cases = (
            ([], "sentinel_config.json and sentinel_history.db"),
            (["--config", "/tmp/trimmed.json"], "sentinel_history.db"),
            (["--db", "/tmp/scratch.db"], "sentinel_config.json"),
            # The same files by another spelling are still the same files.
            (["--config", str(CONFIG_PATH.parent / "." / CONFIG_PATH.name),
              "--db", "/tmp/scratch.db"], "sentinel_config.json"),
        )
        for extra, named in cases:
            with self.subTest(extra=extra):
                code, err = self.run_main(["--allow-source-checkout", *extra],
                                          Path("/repo/.git"))
                self.assertEqual(code, 2)
                self.assertIn(f"checkout's own {named}", err)
        self.serve.assert_not_called()

    def test_the_packaged_install_starts_as_before(self):
        code, err = self.run_main([], None)
        self.assertEqual(code, 0)
        self.serve.assert_called_once()
        self.assertEqual(err, "")

    def test_check_config_still_works_in_a_checkout(self):
        with mock.patch("sentinel.app._check_config", return_value=0) as check:
            code, _ = self.run_main(["--check-config"], Path("/repo/.git"))
        self.assertEqual(code, 0)
        check.assert_called_once()
        self.serve.assert_not_called()


class SingleInstanceGuardTests(unittest.TestCase):
    """Only one copy may run: a second one polls, dials and syncs alongside
    the first. On the server Sentinel now starts from a scheduled task as
    SYSTEM, so a copy started in a window by hand is the likely second one.
    The service, its database and the web server are stubbed in every test
    here, and the ports are loopback-only and picked by the OS."""

    def claimed(self):
        sock = claim_port("127.0.0.1", 0)
        self.addCleanup(sock.close)
        return sock, sock.getsockname()[1]

    def reuseaddr_socket(self):
        """A socket set up the way waitress sets up its own, which is how
        a running 2.9.0 (and anything else that serves with waitress)
        holds the port."""
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return sock

    def run_main(self, port, service):
        from fixtures import make_config
        stubs = (mock.patch("sentinel.app.source_checkout", return_value=None),
                 mock.patch("sentinel.service.SentinelService", service),
                 mock.patch("sentinel.db.DB"),
                 mock.patch("sentinel.web.run_server"))
        err = io.StringIO()
        with stubs[0], stubs[1], stubs[2] as db, stubs[3] as run, \
                mock.patch("sentinel.config.load_config", return_value=make_config()), \
                redirect_stderr(err), redirect_stdout(io.StringIO()), \
                tempfile.TemporaryDirectory() as tmp:
            code = main(["--host", "127.0.0.1", "--port", str(port),
                         "--config", str(Path(tmp) / "c.json"),
                         "--db", str(Path(tmp) / "h.db")])
        return code, err.getvalue(), db, run

    def test_a_claim_listens(self):
        _, port = self.claimed()
        socket.create_connection(("127.0.0.1", port), timeout=2).close()

    def test_a_second_claim_on_the_same_port_is_refused(self):
        _, port = self.claimed()
        with self.assertRaises(OSError):
            claim_port("127.0.0.1", port)

    def test_a_port_held_the_way_waitress_holds_it_is_refused(self):
        old = self.reuseaddr_socket()
        old.bind(("127.0.0.1", 0))
        old.listen()
        with self.assertRaises(OSError):
            claim_port("127.0.0.1", old.getsockname()[1])

    def test_a_waitress_style_bind_cannot_take_a_claimed_port(self):
        """On Windows SO_REUSEADDR binds over a port another process holds
        unless that holder bound it exclusively, which is why the claim
        does."""
        _, port = self.claimed()
        with self.assertRaises(OSError):
            self.reuseaddr_socket().bind(("127.0.0.1", port))

    def test_a_taken_port_refuses_before_the_service_is_built(self):
        _, port = self.claimed()
        service = mock.Mock()
        code, err, db, run = self.run_main(port, service)
        self.assertEqual(code, 1)
        service.assert_not_called()
        db.assert_not_called()
        run.assert_not_called()
        self.assertIn(f"127.0.0.1:{port}", err)
        self.assertIn("STOP_DLSENTINEL.bat", err)

    def test_the_port_is_held_before_the_service_is_built(self):
        probe = claim_port("127.0.0.1", 0)
        port = probe.getsockname()[1]
        probe.close()

        def build(*args, **kwargs):
            # Building the service reconciles Pexip; by now a second copy
            # must already be shut out.
            with self.assertRaises(OSError):
                claim_port("127.0.0.1", port)
            built = mock.Mock()
            built.config.devices = []
            built.config.warnings = []
            return built

        code, err, _, run = self.run_main(port, mock.Mock(side_effect=build))
        self.assertEqual((code, err), (0, ""))
        sock = run.call_args.kwargs["sock"]
        self.addCleanup(sock.close)
        self.assertEqual(sock.getsockname()[1], port)

    def test_the_web_server_serves_the_claimed_socket_itself(self):
        """Handing waitress the socket, not the port: binding its own would
        let go of the claim, and its socket is the SO_REUSEADDR kind."""
        sock = object()
        with mock.patch("sentinel.web.create_app") as create, \
                mock.patch("waitress.serve") as serve:
            run_server(mock.Mock(), "127.0.0.1", 8090, sock=sock)
        from sentinel.web.limits import MAX_REQUEST_BODY, MAX_REQUEST_HEADERS
        serve.assert_called_once_with(create.return_value, sockets=[sock],
                                      max_request_body_size=MAX_REQUEST_BODY,
                                      max_request_header_size=MAX_REQUEST_HEADERS)

    def test_the_app_knows_the_port_it_serves(self):
        """The upgrade request carries it to the updater; a service on any
        port but 8090 was stopped and health-checked on 8090 (#583 C3)."""
        app = mock.Mock()
        app.config = {}
        with mock.patch("sentinel.web.create_app", return_value=app), \
                mock.patch("waitress.serve"):
            run_server(mock.Mock(), "127.0.0.1", 18090, sock=object())
        self.assertEqual(app.config["SERVICE_PORT"], 18090)


class SourceCheckoutDetectionTests(unittest.TestCase):
    def test_a_git_directory_or_a_worktree_file_is_a_checkout(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(source_checkout(root))
            (Path(root) / ".git").write_text("gitdir: /elsewhere\n")
            self.assertEqual(source_checkout(root), Path(root) / ".git")
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / ".git").mkdir()
            self.assertEqual(source_checkout(root), Path(root) / ".git")


if __name__ == "__main__":
    unittest.main()
