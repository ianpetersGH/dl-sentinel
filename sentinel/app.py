"""Entrypoint: the headless web service."""

import argparse
import os
import socket
import sys
from pathlib import Path

from .constants import APP_DIR, CONFIG_PATH, DB_PATH


def build_parser():
    parser = argparse.ArgumentParser(
        prog="dl-sentinel",
        description="DL Sentinel — distance learning codec fleet monitor.",
    )
    parser.add_argument(
        "--host", default="0.0.0.0",
        help="web dashboard bind address (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port", type=int, default=8080,
        help="web dashboard port (default: 8080)",
    )
    parser.add_argument(
        "--config", type=Path, default=CONFIG_PATH,
        help="path to sentinel_config.json (default: next to dl_sentinel.py)",
    )
    parser.add_argument(
        "--db", type=Path, default=DB_PATH,
        help="path to the SQLite history database (default: next to dl_sentinel.py)",
    )
    parser.add_argument(
        "--allow-source-checkout", action="store_true",
        help="start the service even though this copy is a git checkout. "
             "Only for a deliberate live test, and only with a --config and "
             "--db other than the checkout's own (refused otherwise); "
             "production runs from the packaged install, and UI work belongs "
             "in tools/sandbox_server.py",
    )
    parser.add_argument(
        "--check-config", action="store_true",
        help="load config, print effective configuration with filled defaults and any warnings, then exit",
    )
    return parser


def source_checkout(root=APP_DIR):
    """The `.git` beside dl_sentinel.py (a directory, or a worktree's file)
    when this copy is a git checkout, else None. The package never has one."""
    marker = Path(root) / ".git"
    return marker if marker.exists() else None


SOURCE_CHECKOUT_REFUSAL = """\
Refusing to start: {marker} marks a git checkout, and this would run the real fleet.
UI: python tools/sandbox_server.py. Live test: --allow-source-checkout (docs/developer_guide.md).
"""

LIVE_TEST_DEFAULTS_REFUSAL = """\
Refusing to start: this live test would use the checkout's own {which}.
Pass a trimmed --config and a scratch --db (docs/developer_guide.md, "Running it").
"""


def _uses_checkout_defaults(args):
    """Which of the checkout's own config and database this run would use."""
    def same(a, b):
        return Path(a).expanduser().resolve() == Path(b).resolve()
    return [name for name, value, default in (
        ("sentinel_config.json", args.config, CONFIG_PATH),
        ("sentinel_history.db", args.db, DB_PATH)) if same(value, default)]


def main(argv=None):
    configure_output()
    args = build_parser().parse_args(argv)
    if args.check_config:
        return _check_config(args)
    marker = source_checkout()
    if marker is not None:
        if not args.allow_source_checkout:
            print(SOURCE_CHECKOUT_REFUSAL.format(marker=marker),
                  file=sys.stderr)
            return 2
        defaults = _uses_checkout_defaults(args)
        if defaults:
            print(LIVE_TEST_DEFAULTS_REFUSAL.format(
                which=" and ".join(defaults)), file=sys.stderr)
            return 2
    return _serve(args)


def configure_output(platform=os.name):
    """Keep retained boot wrappers' redirected Windows logs readable too."""
    if platform == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def _check_config(args):
    from .config import load_config, ConfigError
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 1

    print(f"Config file OK: {args.config}")
    if cfg.warnings:
        print("\nWarnings:")
        for w in cfg.warnings:
            print(f"  - {w}")
    print("\nEffective configuration:")
    print(cfg.format_effective())
    return 0


PORT_TAKEN_REFUSAL = """\
Refusing to start: cannot listen on {host}:{port} ({error}).
If DL Sentinel is already running (the 'DL Sentinel' scheduled task, or another
window), stop it first with STOP_DLSENTINEL.bat. A second copy would poll, dial
and sync alongside the first.
"""


def claim_port(host, port):
    """Listen on host:port, or raise OSError if something already does.

    This is the single-instance guard. It runs before the service is built,
    because building and starting it reconciles VMRs on Pexip, restores
    calls and starts the scheduler: a second copy did real work for the
    moment it took to reach the web server's bind and fail there.

    Exclusive on Windows: SO_REUSEADDR there would let this bind succeed on
    a port another process is listening on. Elsewhere SO_REUSEADDR only
    allows a quick restart over TIME_WAIT; a live listener still refuses."""
    family, socktype, proto, _, sockaddr = socket.getaddrinfo(
        host or None, port, type=socket.SOCK_STREAM,
        flags=socket.AI_PASSIVE)[0]
    sock = socket.socket(family, socktype, proto)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(sockaddr)
        sock.listen(1024)
    except OSError:
        sock.close()
        raise
    return sock


def _serve(args):
    try:
        from .web import run_server
    except ImportError:
        print("The web dashboard requires Flask (and optionally waitress):")
        print("    pip install -r requirements.txt")
        return 1

    from .config import ConfigError, load_config, require_web_config
    from .db import DB
    from .service import SentinelService

    try:
        sock = claim_port(args.host, args.port)
    except OSError as e:
        print(PORT_TAKEN_REFUSAL.format(host=args.host, port=args.port,
                                        error=e), file=sys.stderr)
        return 1

    try:
        config = load_config(args.config)
        require_web_config(config.web)
        service = SentinelService(config=config, db=DB(args.db))
    except ConfigError as e:
        sock.close()
        print(f"Config error: {e}", file=sys.stderr)
        return 1

    for warning in service.config.warnings:
        service.log(f"Config warning: {warning}")
    service.start()
    print(f"DL Sentinel headless service on http://{args.host}:{args.port} "
          f"({len(service.config.devices)} devices)")
    try:
        run_server(service, args.host, args.port, sock=sock)
    except ConfigError as e:
        sock.close()
        print(f"Config error: {e}", file=sys.stderr)
        return 1
    finally:
        service.stop()
    return 0
