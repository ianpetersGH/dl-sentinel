"""Read-only HTTPS GET against one fleet codec, for diagnostics.

Uses the credentials in sentinel_config.json (device matched by name or IP)
and prints or saves the body. --session opens and always closes a web
session for the /web/ pages, which refuse Basic auth; those two POSTs are
the only non-GET requests it sends.

    python3 tools/dev/codec_get.py "ROOM NAME" "/getxml?location=/Status/Standby"
    python3 tools/dev/codec_get.py 192.0.2.10 "/web/logs/bundle?type=full" --session --out bundle.tar.gz
"""

import argparse
import base64
import json
import re
import sys
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sentinel.http import call  # noqa: E402


def find_device(cfg, target):
    wanted = target.strip().lower()
    for device in cfg.get("devices", []):
        if wanted in (str(device.get("ip", "")).lower(), str(device.get("name", "")).lower()):
            return device
    return None


def _open(method, url, headers, timeout):
    """(status, headers, body), an error status included. Codec
    certificates are never checked."""
    try:
        return call(method, url, headers=headers,
                    data=b"" if method == "POST" else None,
                    timeout=timeout, verify=False)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def begin_session(base, auth_header, timeout):
    """POST /xmlapi/session/begin; return the session cookie as "name=value".

    The codec names it SessionId over HTTP and SecureSessionId over HTTPS.
    """
    status, headers, _ = _open("POST", base + "/xmlapi/session/begin",
                               {"Authorization": auth_header}, timeout)
    for cookie in headers.get_all("Set-Cookie") or []:
        match = re.match(r"\s*((?:Secure)?SessionId=[^;]+)", cookie)
        if match:
            return match.group(1)
    raise RuntimeError(f"session/begin returned {status} with no session cookie")


def end_session(base, session_cookie, timeout):
    status, _, _ = _open("POST", base + "/xmlapi/session/end",
                         {"Cookie": session_cookie}, timeout)
    print(f"session closed ({status})", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("device", help="device name or IP from sentinel_config.json")
    parser.add_argument("path", help="path on the codec, starting with /")
    parser.add_argument("--out", help="save the body here instead of printing it")
    parser.add_argument("--config", default=str(ROOT / "sentinel_config.json"))
    parser.add_argument("--max-print", type=int, default=20000,
                        help="characters of a text body to print (default 20000)")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--session", action="store_true",
                        help="sign in with a web session first (needed for /web/ pages)")
    args = parser.parse_args(argv)

    if not args.path.startswith("/"):
        parser.error("path must start with /")
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    device = find_device(cfg, args.device)
    if device is None:
        parser.error(f"no device named or at {args.device!r} in {args.config}")

    port = device.get("port") or 443
    scheme = "http" if port == 80 else "https"
    base = f"{scheme}://{device['ip']}:{port}"
    url = base + args.path
    auth = f"{device.get('username', '')}:{device.get('password', '')}"
    auth_header = "Basic " + base64.b64encode(auth.encode()).decode("ascii")

    session_cookie = None
    try:
        if args.session:
            session_cookie = begin_session(base, auth_header, args.timeout)
            headers = {"Cookie": session_cookie}
        else:
            headers = {"Authorization": auth_header}
        status, headers, body = _open("GET", url, headers, args.timeout)
        ctype = headers.get("Content-Type", "")
    except (urllib.error.URLError, OSError, RuntimeError) as exc:
        print(f"GET {url} failed: {exc}", file=sys.stderr)
        return 2
    finally:
        if session_cookie:
            try:
                end_session(base, session_cookie, args.timeout)
            except (urllib.error.URLError, OSError) as exc:
                print(f"session/end failed: {exc}", file=sys.stderr)

    print(f"GET {url} -> {status} {ctype} {len(body)} bytes", file=sys.stderr)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(body)
        print(f"saved to {out}", file=sys.stderr)
    else:
        text = body.decode("utf-8", errors="replace")
        sys.stdout.write(text[: args.max_print])
        if len(text) > args.max_print:
            sys.stdout.write(f"\n... [{len(text) - args.max_print} more characters; use --out]\n")
    return 0 if 200 <= status < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
