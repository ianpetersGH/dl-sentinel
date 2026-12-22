"""Zoom API client: Server-to-Server OAuth, errors and pagination.

The credentials come from the config's `zoom` block. The bearer token is
cached until shortly before expiry and re-requested once on a 401.

A 404 or a not-found code is `ZoomNotFound`; a 429 is `ZoomRateLimited`
with the Retry-After delay (the client never sleeps); anything else is
`ZoomError`. What a caller reads, and what it keeps of it, is the caller's:
the tutoring monitor's reads and data minimisation are in tutoring/zoom.py.
"""

import base64
import contextlib
import json
import math
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode

from .constants import USER_AGENT
from .http import ResponseTooLarge, call
from .zoom_coordination import account_coordinator, write_scope

TOKEN_URL = "https://zoom.us/oauth/token"
API_BASE = "https://api.zoom.us/v2"
ZOOM_TIMEOUT_SEC = 15
# Re-request the token this long before Zoom says it expires.
TOKEN_EXPIRY_MARGIN_SEC = 120
# Zoom's maximum page size for the participant lists.
PAGE_SIZE = 300
# A paginated read stops here whatever next_page_token says.
MAX_PAGES = 20
# When a 429 carries no Retry-After seconds.
DEFAULT_RETRY_AFTER_SEC = 60
# Zoom codes meaning "no such meeting here" whatever the HTTP status: 3001
# meeting does not exist, 1001 no such user, 1010 user not on this account.
NOT_FOUND_CODES = {3001, 1001, 1010}


class ZoomError(Exception):
    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


class ZoomNotFound(ZoomError):
    pass


class ZoomRateLimited(ZoomError):
    def __init__(self, message, retry_after_sec, quota=None):
        super().__init__(message, status=429)
        self.retry_after_sec = retry_after_sec
        self.quota = quota


class ZoomIncomplete(ZoomError):
    """An incomplete or malformed reply cannot establish absence."""


class ZoomNotLive(ZoomError):
    """The meeting ceased to be live during a multi-read observation."""


def parse_zoom_time(value):
    """Zoom's "YYYY-MM-DDTHH:MM:SSZ" as an aware UTC datetime, or None."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def encode_meeting_uuid(uuid):
    """A meeting instance UUID as a URL path segment: double-encoded when it
    starts with "/" or contains "//" (Zoom's rule), else encoded once."""
    once = quote(str(uuid), safe="")
    if str(uuid).startswith("/") or "//" in str(uuid):
        return quote(once, safe="")
    return once


def _retry_after(header, *, wall_now=None, reset=None):
    """Seconds, ISO/HTTP date, or Zoom's Unix reset header, with a bound."""
    wall_now = time.time() if wall_now is None else wall_now
    try:
        seconds = float(header)
    except (TypeError, ValueError):
        stamp = parse_zoom_time(header)
        if stamp is None and header:
            with contextlib.suppress(TypeError, ValueError, OverflowError):
                stamp = parsedate_to_datetime(header)
        if stamp is not None:
            seconds = stamp.timestamp() - wall_now
        else:
            try:
                seconds = float(reset) - wall_now
            except (TypeError, ValueError):
                return DEFAULT_RETRY_AFTER_SEC
    if not math.isfinite(seconds):
        return DEFAULT_RETRY_AFTER_SEC
    return max(1, min(7 * 86400, math.ceil(seconds)))


class ZoomClient:
    """S2S OAuth and the request/pagination every Zoom call goes through."""

    def __init__(self, account_id, client_id, client_secret, transport=call,
                 clock=time.monotonic, timeout=ZOOM_TIMEOUT_SEC,
                 coordinator=None, wall_clock=time.time):
        self.account_id = account_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.transport = transport
        self.clock = clock
        self.timeout = timeout
        self.wall_clock = wall_clock
        self.coordinator = coordinator or account_coordinator(
            account_id, transport, clock)
        self._token_state = self.coordinator.token_state(client_id, client_secret)
        self.token_requests = 0

    @classmethod
    def from_config(cls, zoom_config, **kwargs):
        return cls(zoom_config.account_id, zoom_config.client_id,
                   zoom_config.client_secret, **kwargs)

    # -- transport ------------------------------------------------------

    def _open(self, method, url, request_headers, data=None):
        """One HTTP exchange -> (status, headers, parsed JSON body)."""
        try:
            status, headers, raw = self.transport(
                method, url, headers=request_headers, data=data,
                timeout=self.timeout)
        except HTTPError as exc:
            raw = b""
            with contextlib.suppress(Exception):
                raw = exc.read() or b""
            return exc.code, exc.headers or {}, _json(raw)
        except (URLError, OSError, ResponseTooLarge) as exc:
            raise ZoomError(f"Zoom unreachable: {exc}") from exc
        return status, headers or {}, _json(raw)

    def _fetch_token(self):
        self._check_quota("oauth")
        basic = base64.b64encode(
            f"{self.client_id}:{self.client_secret}".encode()).decode()
        url = TOKEN_URL + "?" + urlencode(
            {"grant_type": "account_credentials",
             "account_id": self.account_id})
        self.token_requests += 1
        status, headers, body = self._open("POST", url, {
            "Authorization": f"Basic {basic}",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded"}, data=b"")
        if status == 429:
            self._rate_limited("Zoom token request rate-limited", headers,
                               "oauth")
        token = body.get("access_token") if isinstance(body, dict) else None
        if status != 200 or not token:
            reason = (body.get("reason") or body.get("error")
                      if isinstance(body, dict) else None)
            # Never echo the credentials; the reason Zoom gives is enough.
            raise ZoomError(
                f"Zoom refused the S2S token request (HTTP {status}"
                f"{': ' + str(reason) if reason else ''}). Check the zoom "
                "block's account_id, client_id and client_secret, and that "
                "the app is activated.", status=status)
        lifetime = body.get("expires_in")
        lifetime = lifetime if isinstance(lifetime, (int, float)) else 3600
        self._token_state.value = token
        self._token_state.expires = (self.clock() + lifetime
                                    - TOKEN_EXPIRY_MARGIN_SEC)
        self._token_state.generation += 1
        return token

    def _bearer(self):
        return self._authorization()[0]

    def _authorization(self):
        state = self._token_state
        with state.lock:
            if state.value is None or self.clock() >= state.expires:
                self._fetch_token()
            return state.value, state.generation

    def _check_quota(self, category):
        remaining = self.coordinator.remaining(category)
        if remaining:
            raise ZoomRateLimited("Zoom quota is backing off", remaining,
                                  quota=("meeting-write" if category.startswith(
                                      "meeting-write:") else category))

    def _rate_limited(self, message, headers, category, resource=None):
        delay = _retry_after(_header(headers, "Retry-After"),
                             wall_now=self.wall_clock(),
                             reset=_header(headers, "X-RateLimit-Reset"))
        daily = str(_header(headers, "X-RateLimit-Type") or "").lower() in (
            "daily-limit", "daily")
        kind = str(_header(headers, "X-RateLimit-Type") or "").lower()
        limit = str(_header(headers, "X-RateLimit-Limit") or "")
        # Zoom has a separate 100 creates/updates/day/host limit. When a
        # write's 429 gives no category/type, do not claim the account's
        # Light read quota is exhausted either. A stated QPS or a different
        # stated account limit remains account-wide.
        scoped = resource is not None and (limit == "100" and daily
                   or not kind or daily and not limit)
        quota = self.coordinator.defer(resource if scoped else category,
                                       delay, daily=daily and not scoped)
        label = "meeting-write" if scoped else quota
        raise ZoomRateLimited(message, delay, quota=label)

    def _get(self, path, params=None):
        """GET an API path -> parsed JSON."""
        return self.request("GET", path, params)

    def on_account(self, meeting_id):
        """Only the authenticated meeting read establishes account ownership.

        Past-instance listings have answered for external meetings. Missing
        scopes remain unauthorized evidence and must not be reinterpreted as
        account-external or a meeting that has not started.
        """
        body = self._get(f"/meetings/{quote(str(meeting_id), safe='')}")
        if str(body.get("id") or "") != str(meeting_id):
            raise ZoomIncomplete("Zoom meeting read returned no matching identity")
        return True

    def request(self, method, path, params=None, body=None):
        """One API call -> parsed JSON, refreshing the token once on 401.
        `body` goes as JSON; meeting scheduling (zoom_meetings.py) is the
        caller that writes."""
        url = API_BASE + path
        if params:
            url += "?" + urlencode(params)
        data = None if body is None else json.dumps(body).encode()
        for attempt in (1, 2):
            self._check_quota(self.coordinator.category(method, path))
            resource = write_scope(method, path)
            if resource:
                self._check_quota(resource)
            token, generation = self._authorization()
            send = {"Authorization": f"Bearer {token}",
                    "User-Agent": USER_AGENT, "Accept": "application/json"}
            if data is not None:
                send["Content-Type"] = "application/json"
            status, headers, answer = self._open(method, url, send, data=data)
            self.coordinator.learn_category(
                method, path, _header(headers, "X-RateLimit-Category"))
            code = answer.get("code") if isinstance(answer, dict) else None
            if status == 401 and attempt == 1:
                # A late 401 for the old token must not discard a refresh
                # another caller has already completed.
                with self._token_state.lock:
                    if self._token_state.generation == generation:
                        self._token_state.value = None
                continue
            break
        if 200 <= status < 300:
            if not isinstance(answer, dict):
                raise ZoomIncomplete(f"{method} {path}: invalid JSON object")
            return answer
        message = answer.get("message") if isinstance(answer, dict) else None
        detail = f"{method} {path} -> HTTP {status}" + (
            f" (code {code}: {message})" if code or message else "")
        if status == 429:
            self._rate_limited(detail, headers,
                               self.coordinator.category(method, path), resource)
        if status == 404 or code in NOT_FOUND_CODES:
            raise ZoomNotFound(detail, status=status, code=code)
        raise ZoomError(detail, status=status, code=code)

    def _paged(self, path, list_key, params=None):
        """Every record of a paginated list, following next_page_token."""
        params = dict(params or {})
        params["page_size"] = PAGE_SIZE
        records = []
        seen = set()
        for _ in range(MAX_PAGES):
            try:
                body = self._get(path, params)
            except ZoomNotFound as exc:
                if seen:
                    raise ZoomIncomplete(f"{path}: a later page disappeared") from exc
                raise
            page = body.get(list_key)
            if not isinstance(page, list):
                raise ZoomIncomplete(f"{path}: missing or invalid {list_key} list")
            records.extend(page)
            token = body.get("next_page_token")
            if token is None or token == "":
                return records
            if not isinstance(token, str) or token in seen:
                raise ZoomIncomplete(f"{path}: pagination token repeated or invalid")
            seen.add(token)
            params["next_page_token"] = token
        raise ZoomIncomplete(f"{path}: pagination exceeded {MAX_PAGES} pages")


def _json(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _header(headers, name):
    try:
        return next((value for key, value in headers.items()
                     if key.lower() == name.lower()), None)
    except AttributeError:
        return None
