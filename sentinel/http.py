"""One outbound HTTP exchange, shared by every client Sentinel runs.

Policy stays with the caller: Pexip's transport retries, the codec's
https->http fallback, Zoom's single token refresh.
"""

import functools
import io
import os
import ssl
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (HTTPRedirectHandler, HTTPSHandler, Request,
                            build_opener)

from . import trust_roots

MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.hostname, parts.port or (
        443 if parts.scheme.lower() == "https" else 80)


class _SameOriginRedirect(HTTPRedirectHandler):
    """Redirects stay on the requested origin; callers own any wider trust.

    This works for configured LAN/public-IP codecs as well as internet
    feeds. It neither makes all private addresses internet fetch targets nor
    sends an Authorization header to a host supplied in Location.
    """
    max_repeats = 2
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(req.full_url) != _origin(newurl):
            raise HTTPError(req.full_url, code,
                            "cross-origin redirect refused", headers, fp)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.sentinel_max_bytes = getattr(req, "sentinel_max_bytes",
                                                     MAX_RESPONSE_BYTES)
        return redirected

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib normally drains every redirect body with unbounded read().
        # Consume it under the same limit first, so its later drain is EOF.
        try:
            body = _read_body(fp, getattr(req, "sentinel_max_bytes", MAX_RESPONSE_BYTES))
            try:
                return super().http_error_302(req, fp, code, msg, headers)
            except HTTPError as exc:
                if exc.fp is fp:
                    raise HTTPError(exc.url, exc.code, exc.reason, exc.headers,
                                    io.BytesIO(body)) from exc
                raise
        finally:
            fp.close()

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def urlopen(request, data=None, timeout=None, context=None):
    """Patchable transport boundary, with an explicit redirect policy."""
    return build_opener(HTTPSHandler(context=context),
                        _SameOriginRedirect).open(request, data=data,
                                                  timeout=timeout)


@functools.cache
def unverified_context():
    """TLS without certificate checks, for codecs and a Pexip node whose
    certificates do not verify. One shared context; do not modify it."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def verified_context():
    """Full certificate and hostname checks against the system store plus
    the roots in sentinel/trust_roots.py. Built per call, as urllib's own
    default is, so a root the system fetches later is still seen."""
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cadata=trust_roots.PEM)
    bundle = _macos_bundle()
    if bundle:
        ctx.load_verify_locations(cafile=bundle)
    return ctx


MACOS_BUNDLE = "/etc/ssl/cert.pem"


def _macos_bundle():
    """python.org's Python on macOS ships with an empty CA store until its
    "Install Certificates" step runs, so the laptop could verify nothing
    (api.github.com for upgrade_prepare, #583). The OS's own bundle then
    stands in. Windows reads its system store and never gets here."""
    if sys.platform != "darwin":
        return None
    paths = ssl.get_default_verify_paths()
    if paths.cafile or paths.capath:
        return None
    return MACOS_BUNDLE if os.path.isfile(MACOS_BUNDLE) else None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ResponseTooLarge(OSError):
    """The response exceeded the caller's byte limit."""


def _read_body(response, max_bytes):
    if max_bytes is None:
        return response.read()
    # One extra byte distinguishes a response exactly at the limit from
    # an oversized one, without trusting Content-Length or reading it all.
    body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ResponseTooLarge(f"response exceeds {max_bytes} byte limit")
    return body


def call(method, url, *, headers=None, data=None, timeout, verify=True,
         follow_redirects=True, max_bytes=MAX_RESPONSE_BYTES):
    """One request -> (status, headers, body bytes).

    An error status raises HTTPError (its bounded body remains readable)
    and a transport failure raises URLError or OSError. Automatic redirects
    are limited to the same scheme, host and port; a caller such as the
    release downloader must explicitly approve any cross-origin hop.

    follow_redirects=False returns a 3xx as it came (its Location in the
    headers): urllib would follow it with every header, Authorization
    included, to whatever host it names.

    max_bytes bounds returned bodies and raises ResponseTooLarge when
    exceeded. The response is closed and no partial body is returned.
    """
    request = Request(url, method=method, headers=headers or {})
    request.sentinel_max_bytes = max_bytes
    context = verified_context() if verify else unverified_context()
    try:
        if follow_redirects:
            response = urlopen(request, data=data, timeout=timeout,
                               context=context)
        else:
            opener = build_opener(HTTPSHandler(context=context), _NoRedirect)
            response = opener.open(request, data=data, timeout=timeout)
        with response:
            return (getattr(response, "status", 200),
                    getattr(response, "headers", {}),
                    _read_body(response, max_bytes))
    except HTTPError as exc:
        with exc:
            body = _read_body(exc, max_bytes)
        if not follow_redirects and 300 <= exc.code < 400:
            return exc.code, exc.headers, body
        raise HTTPError(exc.url, exc.code, exc.reason, exc.headers,
                        io.BytesIO(body)) from exc
