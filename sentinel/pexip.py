"""PexipClient: Pexip Infinity Management Node REST API (stdlib only).

A leg counts as verified only when Pexip sees the participant. Also dials
out and disconnects conferences. Endpoints live under /api/admin/, HTTPS +
Basic auth.
"""

import base64
import contextlib
import hashlib
import ipaddress
import json
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit

from .config import PexipConfig
from .constants import PEXIP_LAYOUT_FALLBACK, USER_AGENT
from .http import ResponseTooLarge, call

# Human names for layouts the schema reports without a display name.
_LAYOUT_LABELS = dict(PEXIP_LAYOUT_FALLBACK)

# "Leave this field alone" for partial conference updates — distinct from
# None, which clears the field (PATCHes it to null).
_UNSET = object()

PEXIP_TIMEOUT_SEC = 10
# Minimum interval between conference re-listings for alias->name resolution.
ALIAS_REFRESH_MIN_SEC = 30
# A 4xx is a config bug and is never retried; a timeout or dropped
# connection gets this many more tries.
PEXIP_TRANSPORT_RETRIES = 2
PEXIP_RETRY_DELAY_SEC = 1
# A complete listing must finish; this is a page budget, never a result cap.
PEXIP_MAX_LIST_PAGES = 100
CONFERENCE_CONFIG_PATH = "/api/admin/configuration/v1/conference/"


class PexipError(Exception):
    pass


class PexipUnreachable(PexipError):
    """No answer at all (refused, timed out, unresolvable), as distinct from
    a refusal or an answer of the wrong shape."""


_PARTICIPANT_IDENTITY_FIELDS = (
    "source_alias",
    "destination_alias",
    "participant_alias",
    "remote_alias",
    "remote_address",
)


def _normalize_participant_identity(value):
    """Return a comparable, casefolded SIP alias or IP address.

    Accepts a bare alias, a ``sip:`` URI, a display-name-wrapped address or
    an IP with a port; URI parameters are dropped.
    """
    text = str(value or "").strip().casefold()
    if "<" in text and ">" in text:
        text = text[text.find("<") + 1:text.find(">")].strip()
    text = text.strip(" \t\r\n<>\"'")
    for scheme in ("sip:", "sips:"):
        if text.startswith(scheme):
            text = text[len(scheme):]
            break
    text = text.split("?", 1)[0].split(";", 1)[0].strip()

    # Strip a port only when the host is an IPv4 address; colons in aliases
    # are kept.
    host = text
    if text.count(":") == 1:
        candidate, port = text.rsplit(":", 1)
        if port.isdigit():
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                pass
            else:
                host = candidate
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return text


def _participant_identity_score(participant, remote_hints):
    """Score exact participant identity matches; zero means no match.

    A full-URI match outranks a bare-user match; display name is an
    exact-only fallback that never beats an address or alias match.
    """
    hints = []
    for value in remote_hints or ():
        normalized = _normalize_participant_identity(value)
        if normalized:
            hints.append((normalized,
                          normalized.split("@", 1)[0] if "@" in normalized
                          else None))
    if not hints:
        return 0

    best = 0
    for key in _PARTICIPANT_IDENTITY_FIELDS:
        identity = _normalize_participant_identity(participant.get(key))
        if not identity:
            continue
        user = identity.split("@", 1)[0] if "@" in identity else None
        for hint, hint_user in hints:
            if identity == hint:
                # A full URI beats a bare alias (``guest`` vs ``guest@x``).
                best = max(best, 4 if user is not None else 3)
            elif hint_user is None and user == hint:
                # A caller supplied a bare alias and Pexip supplied its URI.
                best = max(best, 2)
            elif hint_user is not None and user is None and identity == hint_user:
                # Pexip supplied a bare alias for a caller's full URI.
                best = max(best, 2)

    display_name = _normalize_participant_identity(
        participant.get("display_name"))
    if display_name and any(display_name == hint for hint, _ in hints):
        best = max(best, 1)
    return best


def find_participant_by_identity(participants, remote_hints):
    """Return the best exact identity match, preserving order for ties."""
    best_participant = None
    best_score = 0
    for participant in participants or ():
        score = _participant_identity_score(participant, remote_hints)
        if score > best_score:
            best_participant = participant
            best_score = score
    return best_participant


def _matching(objects, key, value):
    """`objects` whose `key` equals `value` (casefolded). An object without
    the key is kept: its absence cannot prove it belongs elsewhere."""
    want = str(value or "").casefold()
    kept = []
    for obj in objects or ():
        have = obj.get(key)
        if have in (None, "") or str(have).casefold() == want:
            kept.append(obj)
    return kept


def _conference_id_from_location(headers):
    """The id in a create's ``Location`` (absolute or relative URI of a
    configuration/v1/conference object), or None."""
    location = None
    try:
        location = headers.get("Location") if headers else None
    except AttributeError:
        location = None
    if not location:
        return None
    try:
        path = urlsplit(str(location)).path
    except ValueError:
        return None
    if not path.startswith(CONFERENCE_CONFIG_PATH):
        return None
    tail = path[len(CONFERENCE_CONFIG_PATH):].strip("/")
    return int(tail) if tail.isdigit() else None


def dial_body(conference_alias, destination, role="guest",
              remote_display_name=None, system_location=None):
    """The participant/dial body Sentinel sends.

    `streaming` is always sent. The schema has declared it non-nullable with
    a default of False since at least 30.1, and Pexip's own v42 client
    always sends it; stating it means a release that stops filling in the
    default cannot refuse every dial (2.17.0, Pexip 42 upgrade).
    """
    body = {
        "conference_alias": conference_alias,
        "destination": destination,
        "role": role,
        "routing": "routing_rule",
        "streaming": False,
    }
    if remote_display_name:
        body["remote_display_name"] = remote_display_name
    if system_location:
        body["system_location"] = system_location
    return body


def dial_participant_id(payload):
    """The new leg's id from a dial response: ``data.participant_id``, or the
    first of ``data.participant_ids``; None when neither is present."""
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    pid = data.get("participant_id")
    if pid:
        return pid
    ids = data.get("participant_ids")
    if isinstance(ids, list) and ids and ids[0]:
        return ids[0]
    return None


class PexipClient:
    def __init__(self, cfg: PexipConfig, sleep_fn=time.sleep):
        self.cfg = cfg
        self.sleep = sleep_fn
        # alias -> conference name; status endpoints key on the name.
        self._alias_names = {}
        self._alias_refresh_at = None   # monotonic; throttles re-listing
        self._alias_refresh_failed = None   # why the last listing failed
        self._alias_lock = threading.Lock()
        # The node's layouts, once read; a reload builds a new client.
        self._layout_options = None
        auth = base64.b64encode(
            f"{cfg.username}:{cfg.password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {auth}"

    # -- transport ----------------------------------------------------

    def _request(self, method, path, params=None, body=None, retry=True):
        """One API call. A 4xx raises at once; a 5xx or transport error is
        retried PEXIP_TRANSPORT_RETRIES times.

        `retry=False` makes one attempt, for commands that may have taken
        effect without an answer (a replayed dial places a second call).
        """
        return self._request_with_headers(method, path, params=params,
                                          body=body, retry=retry)[0]

    def _request_with_headers(self, method, path, params=None, body=None,
                              retry=True):
        """`_request`, plus the response headers: a create answers 201 with
        an empty body and the new object's URI in `Location`."""
        url = self.cfg.address + path
        if params:
            url += "?" + urlencode(params)
        data = None
        headers = {"User-Agent": USER_AGENT, "Authorization": self._auth_header}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        raw = None
        response_headers = {}
        last_error = None
        total_attempts = PEXIP_TRANSPORT_RETRIES + 1 if retry else 1
        for attempt in range(1, total_attempts + 1):
            try:
                _status, response_headers, raw = call(
                    method, url, headers=headers, data=data,
                    timeout=PEXIP_TIMEOUT_SEC, verify=self.cfg.verify_tls)
                last_error = None
                break
            except HTTPError as e:
                detail = ""
                with contextlib.suppress(Exception):
                    detail = e.read().decode("utf-8", "replace")[:300]
                error = PexipError(f"{method} {path} -> HTTP {e.code} {detail}".strip())
                if 400 <= e.code < 500:
                    raise error from e
                last_error = error
            except (URLError, OSError) as e:
                # An oversized body is an answer, not an unreachable node.
                kind = (PexipError if isinstance(e, ResponseTooLarge)
                        else PexipUnreachable)
                last_error = kind(f"{method} {path} -> {e}")
            if attempt < total_attempts:
                self.sleep(PEXIP_RETRY_DELAY_SEC)
        if last_error is not None:
            raise last_error

        if not raw:
            return {}, response_headers or {}
        try:
            return json.loads(raw), response_headers or {}
        except json.JSONDecodeError as e:
            raise PexipError(f"{method} {path} -> non-JSON response") from e

    @staticmethod
    def _objects(payload):
        """The `objects` of a list response."""
        return payload.get("objects", [])

    def _list(self, path, params=None, max_results=None):
        """Every page of a Pexip list endpoint, following ``meta.next``.

        Cycles, missing progress, malformed pages and the page budget raise
        rather than returning a partial list. ``limit`` is a page size;
        ``max_results`` deliberately caps history results only.
        """
        def number(value, minimum=0):
            try:
                if isinstance(value, bool) or not isinstance(value, (int, str)):
                    raise ValueError
                value = int(value)
                if value < minimum:
                    raise ValueError
                return value
            except ValueError:
                raise PexipError(f"GET {path} -> invalid pagination number") from None

        base_params = dict(params or {})
        page_params = dict(base_params)
        objects = []
        seen_pages = set()
        if max_results is not None and max_results <= 0:
            return objects

        for _page in range(PEXIP_MAX_LIST_PAGES):
            offset = number(page_params.get("offset", 0))
            if "limit" in page_params:
                number(page_params["limit"], 1)
            payload = self._request("GET", path, params=page_params or None)
            if not isinstance(payload, dict) or not isinstance(payload.get("objects"), list):
                raise PexipError(f"GET {path} -> invalid list response")
            page_objects = payload["objects"]
            if any(not isinstance(obj, dict) for obj in page_objects):
                raise PexipError(f"GET {path} -> invalid list object")
            if page_objects:
                fingerprint = hashlib.sha256(json.dumps(page_objects, sort_keys=True).encode()).digest()
                if fingerprint in seen_pages:
                    raise PexipError(f"GET {path} -> repeated pagination page; listing incomplete")
                seen_pages.add(fingerprint)
            if max_results is not None:
                remaining = max_results - len(objects)
                objects.extend(page_objects[:remaining])
                if len(objects) >= max_results:
                    return objects
            else:
                objects.extend(page_objects)

            meta = payload.get("meta", {})
            if not isinstance(meta, dict):
                raise PexipError(f"GET {path} -> invalid pagination metadata")
            next_page = meta.get("next")
            if next_page is None or next_page == "":
                return objects
            if not isinstance(next_page, str) or not next_page.strip():
                raise PexipError(f"GET {path} -> invalid pagination link")
            if not page_objects:
                raise PexipError(f"GET {path} -> empty continuation page; listing incomplete")

            next_params = {key: value for key, value in base_params.items() if key != "offset"}
            try:
                parsed = urlsplit(next_page)
            except ValueError:
                raise PexipError(f"GET {path} -> invalid pagination link") from None
            if parsed.path and parsed.path != path:
                raise PexipError(f"GET {path} -> pagination changed resource")
            # Only limit/offset come from the link; host and filters stay ours.
            supplied = set()
            for key, value in parse_qsl(parsed.query, keep_blank_values=True):
                if key in ("limit", "offset"):
                    if key in supplied:
                        raise PexipError(f"GET {path} -> duplicate pagination parameter")
                    supplied.add(key)
                    number(value, 1 if key == "limit" else 0)
                    next_params[key] = value

            # A minimal next link may rely on this page's limit/offset.
            if "offset" not in next_params:
                next_params["offset"] = (number(meta.get("offset", offset))
                                         + number(meta.get("limit", len(page_objects)), 1))
            if number(next_params["offset"]) <= offset:
                raise PexipError(f"GET {path} -> pagination did not advance; listing incomplete")
            page_params = next_params

        raise PexipError(f"GET {path} -> exceeded {PEXIP_MAX_LIST_PAGES} pages; listing incomplete")

    # -- status -------------------------------------------------------

    def _conference_name_for(self, conference):
        """Resolve a dialed alias to the conference name the status endpoints
        key on; input a good listing does not carry passes through.

        A cache miss waits for any refresh in flight. A failed listing raises,
        as does every miss within ALIAS_REFRESH_MIN_SEC of it: "cannot tell"
        must not read as "not there".
        """
        if not conference:
            return conference
        name = self._alias_names.get(conference)
        if name:
            return name
        with self._alias_lock:
            name = self._alias_names.get(conference)
            if name:
                return name
            if (self._alias_refresh_at is not None
                    and time.monotonic() - self._alias_refresh_at
                    < ALIAS_REFRESH_MIN_SEC):
                if self._alias_refresh_failed:
                    raise PexipError(f"cannot resolve {conference!r}: "
                                     f"{self._alias_refresh_failed}")
                return conference
            try:
                confs = self.get_conferences()
            except Exception as e:
                # Stamped on failure too, so an outage costs one listing
                # per window rather than one per lookup.
                self._alias_refresh_at = time.monotonic()
                self._alias_refresh_failed = f"conference listing failed ({e})"
                raise PexipError(f"cannot resolve {conference!r}: "
                                 f"{self._alias_refresh_failed}") from e
            self._alias_refresh_failed = None
            for conf in confs:
                cname = conf.get("name")
                if not cname:
                    continue
                for alias in conf.get("aliases") or []:
                    value = (alias.get("alias") if isinstance(alias, dict)
                             else alias)
                    if value:
                        self._alias_names[str(value)] = cname
            self._alias_refresh_at = time.monotonic()
            return self._alias_names.get(conference, conference)

    def _forget_alias_names(self):
        """Drop the alias -> name cache and its throttle after changing a
        conference, so the next lookup re-lists."""
        with self._alias_lock:
            self._alias_names.clear()
            self._alias_refresh_at = None
            self._alias_refresh_failed = None

    def live_conference(self, name):
        """The live conference status object for a VMR name or alias, or
        None if nothing is currently running under it."""
        resolved = self._conference_name_for(name)
        objs = _matching(self._list("/api/admin/status/v1/conference/",
                                    params={"name": resolved}),
                         "name", resolved)
        return objs[0] if objs else None

    def participants(self, conference_name):
        """All current participants of the named (or aliased) conference.

        Filtered here as well as by the node: if a release stopped honouring
        the `conference` filter, every leg on the node would otherwise read
        as being in this class."""
        resolved = self._conference_name_for(conference_name)
        return _matching(self._list("/api/admin/status/v1/participant/",
                                    params={"conference": resolved}),
                         "conference", resolved)

    def participants_all(self, limit=100):
        """Every participant live on the node, across all conferences."""
        return self._list("/api/admin/status/v1/participant/",
                          params={"limit": limit})

    def get_participant(self, participant_id):
        """One participant by the id `dial_out` returned, or None on a 404
        (left or never connected). Any other failure raises."""
        if not participant_id:
            return None
        try:
            payload = self._request(
                "GET", f"/api/admin/status/v1/participant/{participant_id}/")
        except PexipError as e:
            if "HTTP 404" in str(e):
                return None
            raise
        return payload or None

    def find_participant(self, conference_name, remote_hints):
        """The participant matching `remote_hints` (SIP URIs, bare user
        parts, IPs), or None."""
        return find_participant_by_identity(
            self.participants(conference_name), remote_hints)

    # -- quality ------------------------------------------------------

    def participant_media_streams(self, participant_id):
        """Per-stream media statistics for one participant. The participant
        status itself carries no loss figures."""
        return self._list(
            f"/api/admin/status/v1/participant/{participant_id}/media_stream/")

    @staticmethod
    def packet_loss_pct(streams):
        """Worst receive packet loss (%) across a participant's media streams
        (`rx_packet_loss`), or None when no stream reports one: a missing
        stat is unknown, never zero."""
        readings = []
        for stream in streams or []:
            try:
                pct = float(stream.get("rx_packet_loss"))
            except (AttributeError, TypeError, ValueError):
                continue
            if 0 <= pct <= 100:
                readings.append(pct)
        return max(readings, default=None)

    # -- configuration ------------------------------------------------

    def get_conferences(self):
        """List all configured VMRs on the Management Node."""
        return self._list("/api/admin/configuration/v1/conference/")

    def get_layout_options(self):
        """The node's layouts as [(value, label), ...], read from the
        conference schema; PEXIP_LAYOUT_FALLBACK when that fails or is empty.
        The first real answer is kept; a fallback is not.
        """
        if self._layout_options is not None:
            return list(self._layout_options)
        try:
            payload = self._request(
                "GET", "/api/admin/configuration/v1/conference/schema/")
        except Exception:
            return list(PEXIP_LAYOUT_FALLBACK)
        # Tastypie schemas call the list `valid_choices` (30.1 and later);
        # `choices` is kept for any node that answers in that form.
        field = ((payload or {}).get("fields") or {}).get("host_view") or {}
        choices = field.get("valid_choices") or field.get("choices") or []
        options = []
        for choice in choices:
            if isinstance(choice, dict):
                value = choice.get("value")
                label = choice.get("display_name") or choice.get("label")
            else:
                value, label = choice, None
            if value in (None, ""):
                continue
            value = str(value)
            options.append((value, str(label) if label else
                            _LAYOUT_LABELS.get(value, value)))
        if not options:
            return list(PEXIP_LAYOUT_FALLBACK)
        self._layout_options = options
        return list(options)

    # Read-only routing-plane inventory; safe against production at any time.

    def get_system_locations(self):
        """All configured system locations. `system_location` in our config
        must name one of these or every dial-out is refused."""
        return self._list("/api/admin/configuration/v1/system_location/")

    def get_routing_rules(self):
        """All Call Routing Rules ("gateway routing rules"), in Pexip's own
        match order — ascending priority, first match wins."""
        rules = self._list(
            "/api/admin/configuration/v1/gateway_routing_rule/")
        return sorted(rules, key=lambda r: r.get("priority") or 0)

    def get_sip_proxies(self):
        """Configured SIP proxies. A rule (or location) with no proxy sends
        the call by DNS resolution of the destination domain instead."""
        return self._list("/api/admin/configuration/v1/sip_proxy/")

    def get_registrations(self):
        """Currently registered aliases. A registration-routed dial-out can
        reach only these, so absence is decisive and presence is not."""
        return self._list("/api/admin/status/v1/registration_alias/",
                          params={"limit": 1000})

    def get_worker_vms(self):
        """Configured worker nodes (the status resource has no address)."""
        return self._list("/api/admin/configuration/v1/worker_vm/",
                          params={"limit": 100})

    def live_registered_aliases(self):
        """Lowercased aliases registered on a currently configured node.

        A registration can outlive its node, and a dial to such an alias is
        refused. Absence proves a room cannot be dialled; presence proves
        nothing.
        """
        nodes = {str(w.get("address")) for w in self.get_worker_vms()
                 if w.get("address")}
        aliases = set()
        for reg in self.get_registrations():
            alias = str(reg.get("alias") or "").strip().lower()
            if alias and str(reg.get("node")) in nodes:
                aliases.add(alias)
        return aliases

    def get_devices(self):
        """Provisioned registration credentials (configuration/v1/device/)."""
        return self._list("/api/admin/configuration/v1/device/",
                          params={"limit": 1000})

    def node_versions(self):
        """{"management": [...], "workers": [...]}, each entry
        {"name", "version"} (plus `node_type`/`system_location` for workers),
        from the status API."""
        def rows(path, keys):
            return [{k: obj.get(k) for k in keys} for obj in self._list(path)]
        return {
            "management": rows("/api/admin/status/v1/management_vm/",
                               ("name", "version")),
            "workers": rows("/api/admin/status/v1/worker_vm/",
                            ("name", "version", "node_type",
                             "system_location")),
        }

    def get_schema(self, resource):
        """A resource's published schema, e.g. ``command/v1/participant/dial``
        (read-only; every list and command resource publishes one)."""
        resource = resource.strip("/")
        return self._request("GET", f"/api/admin/{resource}/schema/")

    def participant_history(self, limit=500, **filters):
        """Past participant records, newest first, at most `limit`."""
        params = {"limit": limit, "order_by": "-start_time"}
        params.update(filters)
        return self._list("/api/admin/history/v1/participant/",
                          params=params, max_results=limit)

    def create_conference(self, name, aliases, pin=None,
                          host_view=None, guest_view=None, tag=None):
        """Create a VMR. Unset views are not sent (guest inherits host).
        `tag` marks the VMR as ours, apart from hand-built rooms."""
        body = {
            "name": name,
            "service_type": "conference",
            "aliases": [{"alias": a} for a in aliases]
        }
        if pin:
            body["pin"] = pin
        if host_view:
            body["host_view"] = host_view
        if guest_view:
            body["guest_view"] = guest_view
        if tag:
            body["tag"] = tag

        payload, headers = self._request_with_headers(
            "POST", CONFERENCE_CONFIG_PATH, body=body, retry=False)
        self._forget_alias_names()
        payload = dict(payload) if isinstance(payload, dict) else {}
        if payload.get("id") is None:
            # Pexip answers 201 with an empty body and the new room's URI in
            # Location. Without that id a room retired before the next sync
            # could not be deleted.
            conf_id = _conference_id_from_location(headers)
            if conf_id is None:
                conf_id = self._conference_id_by_name(name)
            if conf_id is not None:
                payload["id"] = conf_id
        return payload

    def _conference_id_by_name(self, name):
        """The configured conference id for an exact name, or None. Never
        raises: it only backs up a create that already succeeded."""
        try:
            confs = self._list(CONFERENCE_CONFIG_PATH, params={"name": name})
        except Exception:
            return None
        for conf in _matching(confs, "name", name):
            if conf.get("id") is not None:
                return conf["id"]
        return None

    def conference_for_alias(self, alias):
        """The configured conference carrying `alias` (either form compares
        exactly), or None. Raises if the listing fails."""
        wanted = str(alias or "").strip()
        if not wanted:
            return None
        for conf in self.get_conferences():
            for item in conf.get("aliases") or []:
                value = item.get("alias") if isinstance(item, dict) else item
                if str(value or "") == wanted:
                    return conf
        return None

    def update_conference(self, conference_id, name=None, pin=_UNSET,
                          host_view=_UNSET, guest_view=_UNSET, tag=_UNSET):
        """PATCH a VMR. _UNSET leaves a field alone; None clears it."""
        body = {}
        if name is not None:
            body["name"] = name
        if pin is not _UNSET:
            # pin, like tag, is non-nullable in the schema (30.1 onward): a
            # null PATCH is refused, which once left a removed PIN on Pexip.
            body["pin"] = pin or ""
        for key, value in (("host_view", host_view),
                           ("guest_view", guest_view)):
            if value is not _UNSET:
                body[key] = value or None
        if tag is not _UNSET:
            # tag is non-nullable in the schema; clear it to "".
            body["tag"] = tag or ""
        if not body:
            return
        self._request("PATCH",
                      f"/api/admin/configuration/v1/conference/{conference_id}/",
                      body=body)
        self._forget_alias_names()

    def delete_conference(self, conference_id):
        """Delete a VMR; anything still connected is dropped."""
        self._request(
            "DELETE", f"/api/admin/configuration/v1/conference/{conference_id}/")
        self._forget_alias_names()

    def add_conference_aliases(self, conference, new_aliases):
        """Add aliases to a VMR (a get_conferences() object), keeping its
        existing ones: PATCH replaces the list wholesale."""
        conf_id = conference.get("id")
        if conf_id is None:
            raise PexipError("conference object has no id field")
        aliases = []
        for a in conference.get("aliases") or []:
            value = a.get("alias") if isinstance(a, dict) else a
            if value:
                aliases.append({"alias": str(value)})
        aliases.extend({"alias": str(a)} for a in new_aliases)
        self._request("PATCH", f"/api/admin/configuration/v1/conference/{conf_id}/",
                      body={"aliases": aliases})
        self._forget_alias_names()

    # -- commands -----------------------------------------------------

    def dial_out(self, conference_alias, destination, role="guest",
                 remote_display_name=None):
        """Dial from Pexip out to an endpoint; returns participant_id.

        Routed by the node's Call Routing Rules, which also supply the
        protocol (docs/decisions.md).
        """
        body = dial_body(conference_alias, destination, role=role,
                         remote_display_name=remote_display_name,
                         system_location=self.cfg.system_location)
        payload = self._request("POST", "/api/admin/command/v1/participant/dial/",
                                body=body, retry=False)
        pid = dial_participant_id(payload)
        if not pid:
            raise PexipError(f"dial_out to {destination}: no participant_id in response")
        return pid

    def disconnect_participant(self, participant_id):
        """Hang up one leg by the id `dial_out` returned; False if already
        gone (404, or 400 "Failed to find participant.")."""
        if not participant_id:
            return False
        try:
            self._request("POST",
                          "/api/admin/command/v1/participant/disconnect/",
                          body={"participant_id": participant_id})
        except PexipError as e:
            msg = str(e)
            if "HTTP 404" in msg or "Failed to find participant" in msg:
                return False
            if " -> HTTP 4" not in msg:
                raise
            # A refusal worded some other way (a release can reword it): ask
            # whether the leg is still there rather than trusting the text.
            try:
                still_there = self.get_participant(participant_id) is not None
            except PexipError:
                still_there = True   # cannot tell: report the refusal
            if still_there:
                raise
            return False
        return True

    def disconnect_conference(self, name):
        """End the whole conference; False if nothing was live.

        A refused command is checked against a second listing: a conference
        that has since ended (its last leg just left) is success.
        """
        conf = self.live_conference(name)
        if conf is None:
            return False
        conf_id = conf.get("id")
        if conf_id is None:
            raise PexipError(f"live conference {name!r} has no id field")
        try:
            self._request("POST", "/api/admin/command/v1/conference/disconnect/",
                          body={"conference_id": conf_id})
        except PexipError:
            try:
                ended = self.live_conference(name) is None
            except PexipError:
                ended = False  # cannot tell: report the refusal
            if not ended:
                raise
            return False
        return True
