"""Signed deploy requests: HMAC-SHA256 with `web.deploy_token`.

The token never crosses the wire. Each request carries

    X-Sentinel-Deploy: v1 ts=<unix> nonce=<32 hex> sig=<64 hex>

where sig = HMAC(token, METHOD \\n PATH \\n ts \\n nonce \\n sha256(body)).
A request older or newer than MAX_SKEW_SEC, or reusing a nonce seen in
the last NONCE_TTL_SEC, is refused.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

HEADER = "X-Sentinel-Deploy"
SCHEME = "v1"
MAX_SKEW_SEC = 300
NONCE_TTL_SEC = 600

_HEADER_RE = re.compile(
    r"^v1 ts=(?P<ts>\d{1,12}) nonce=(?P<nonce>[0-9a-f]{32}) "
    r"sig=(?P<sig>[0-9a-f]{64})$")


def body_digest(body):
    return hashlib.sha256(body or b"").hexdigest()


def signature(token, method, path, ts, nonce, digest):
    message = "\n".join((method.upper(), path, str(ts), nonce, digest))
    return hmac.new(token.encode("utf-8"), message.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def make_header(token, method, path, body, now=None, nonce=None):
    """The header value for one request. `path` excludes the query."""
    ts = int(now if now is not None else time.time())
    nonce = nonce or secrets.token_hex(16)
    sig = signature(token, method, path, ts, nonce, body_digest(body))
    return f"{SCHEME} ts={ts} nonce={nonce} sig={sig}"


class NonceStore:
    """Nonces seen in the last NONCE_TTL_SEC. Kept in a file as well, so a
    restart (the upgrade itself restarts the service) reopens no replay."""

    def __init__(self, path=None, ttl=NONCE_TTL_SEC):
        self.path = Path(path) if path else None
        self.ttl = ttl
        self._lock = threading.Lock()
        self._seen = {}
        if self.path and self.path.exists():
            try:
                self._seen = {str(k): float(v) for k, v in
                              json.loads(self.path.read_text("utf-8")).items()}
            except (OSError, ValueError, AttributeError):
                self._seen = {}

    def claim(self, nonce, now):
        """True the first time `nonce` is seen within the TTL."""
        with self._lock:
            self._seen = {n: t for n, t in self._seen.items()
                          if now - t < self.ttl}
            if nonce in self._seen:
                return False
            self._seen[nonce] = now
            if self.path:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(self._seen), "utf-8")
                    os.replace(tmp, self.path)
                except OSError:
                    pass        # in memory still refuses a replay
            return True


def verify(token, header_value, method, path, body, nonces, now=None):
    """(True, None) for a good request, else (False, reason)."""
    if not token:
        return False, "deploys are not enabled on this server"
    match, why = check_header(header_value, now)
    if why:
        return False, why
    now = time.time() if now is None else now
    ts = int(match["ts"])
    expected = signature(token, method, path, ts, match["nonce"],
                         body_digest(body))
    if not hmac.compare_digest(expected, match["sig"]):
        return False, "bad signature"
    if not nonces.claim(match["nonce"], now):
        return False, "replayed request (nonce already used)"
    return True, None


def check_header(header_value, now=None):
    """Reject invalid metadata before buffering a body; this is not auth."""
    match = _HEADER_RE.fullmatch((header_value or "").strip())
    if not match:
        return None, f"missing or malformed {HEADER} header"
    now = time.time() if now is None else now
    ts = int(match["ts"])
    if abs(now - ts) > MAX_SKEW_SEC:
        return None, ("request timestamp is more than "
                       f"{MAX_SKEW_SEC} s from the server's clock")
    return match, None
