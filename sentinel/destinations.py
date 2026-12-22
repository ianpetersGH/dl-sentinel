"""Dial destinations: building, parsing, comparing and resolving them (pure functions).
Pexip-only behaviour must only ever be aimed at a KIND_VMR destination."""

import contextlib
import json
import re


KIND_VMR = "vmr"                 # a conference on our Pexip Management Node
KIND_EXTERNAL = "external"       # someone else's bridge: Zoom, and the like

# Direct: every codec dials the bridge. Bridged: the class VMR is provisioned
# and Pexip dials the bridge out into it.
MODE_DIRECT = "direct"
MODE_BRIDGED = "bridged"

ZOOM_CRC_DOMAIN = "zoomcrc.com"

# Only free-text destinations in these domains are reclassified as external.
EXTERNAL_DOMAINS = (ZOOM_CRC_DOMAIN,)

MAX_FIELD_LEN = 32

# Schedule-view connection filters. Partner types (a partner's VMR domain,
# a partner named in the external room) are config.connection_types (#473).
CONN_LOCAL = "local"
CONN_ZOOM = "zoom"
# Unclassifiable far end; no filter hides it.
CONN_OTHER = "other"

# Zoom shows meeting IDs as "123 4567 8901" and people paste them that way.
_SEPARATORS = re.compile(r"[\s\-().]")


class DestinationError(ValueError):
    """Bad operator input. The message is shown to the technician as-is."""


def expects_outside_participant(row):
    """Whether a real outside site is expected, independent of bridge ownership.

    Missing values are pre-2.16 input: retain the external-class convention.
    New persisted rows always carry an explicit boolean.
    """
    value = row.get("outside_participant_expected")
    if value is not None:
        return bool(value)
    sites = row.get("external_sites")
    if isinstance(sites, str):
        try:
            sites = json.loads(sites)
        except (TypeError, ValueError):
            sites = None
    return row.get("destination_kind") == KIND_EXTERNAL or bool(
        sites if isinstance(sites, list) else [])


def _digits(value, field, required=True, min_len=1, max_len=MAX_FIELD_LEN,
            exact_len=None):
    """Normalize one numeric field (separators stripped), or raise DestinationError."""
    if value is None:
        value = ""
    if not isinstance(value, (str, int)):
        raise DestinationError(f"{field} must be a number.")
    cleaned = _SEPARATORS.sub("", str(value)).strip()
    if not cleaned:
        if required:
            raise DestinationError(f"{field} is required.")
        return ""
    if not cleaned.isdigit():
        raise DestinationError(f"{field} must be digits only.")
    if exact_len is not None and len(cleaned) != exact_len:
        raise DestinationError(
            f"{field} must be exactly {exact_len} digits "
            f"(got {len(cleaned)}).")
    if len(cleaned) < min_len or len(cleaned) > max_len:
        raise DestinationError(
            f"{field} must be {min_len}-{max_len} digits (got {len(cleaned)}).")
    return cleaned


def build_zoom_crc(meeting_id, passcode=None, host_key=None,
                   domain=ZOOM_CRC_DOMAIN):
    """The SIP URI that dials a Zoom meeting through the CRC.

        guest, no passcode    12345678901@zoomcrc.com
        guest, passcode       12345678901.6789@zoomcrc.com
        host,  no passcode    12345678901...123456@zoomcrc.com
        host,  passcode       12345678901.6789..123456@zoomcrc.com
    """
    meeting_id = _digits(meeting_id, "Meeting ID", min_len=8, max_len=12)
    passcode = _digits(passcode, "Passcode", required=False, max_len=16)
    host_key = _digits(host_key, "Host key", required=False, exact_len=6)

    if host_key:
        user = f"{meeting_id}.{passcode}..{host_key}"
    elif passcode:
        user = f"{meeting_id}.{passcode}"
    else:
        user = meeting_id
    return f"{user}@{domain}"


def _zoom_domain(host):
    """The CRC domain in `host` (subdomains allowed), lowercased without port, or ""."""
    host = (host or "").strip().lower().split(":", 1)[0]
    if host == ZOOM_CRC_DOMAIN or host.endswith("." + ZOOM_CRC_DOMAIN):
        return host
    return ""


def is_zoom_crc_address(uri):
    """Whether `uri` names a Zoom CRC host (`zoomcrc.com` or a regional
    subdomain), however malformed the rest: a refused one is a typo in a
    Zoom address, not some other bridge."""
    text = uri.strip() if isinstance(uri, str) else ""
    if text.lower().startswith("sip:"):
        text = text[4:].strip()
    return "@" in text and bool(_zoom_domain(text.rsplit("@", 1)[1]))


def parse_zoom_crc(uri):
    """Split a Zoom CRC address into `build_zoom_crc` kwargs (missing fields "").
    Raises DestinationError for any shape the builder cannot emit."""
    text = uri.strip() if isinstance(uri, str) else ""
    if not text:
        raise DestinationError("A Zoom address is required.")
    if text.lower().startswith("sip:"):
        text = text[4:].strip()
    if "@" not in text:
        raise DestinationError(
            "A Zoom address must look like 12345678901@zoomcrc.com.")

    user, host = text.rsplit("@", 1)
    domain = _zoom_domain(host)
    if not domain:
        raise DestinationError(
            f"{host.strip() or 'That address'} is not a Zoom CRC address "
            f"(expected {ZOOM_CRC_DOMAIN}).")

    # Only 1, 2 or 4 fields (4 = id.passcode..hostkey) are valid; reject
    # anything else rather than guess which field was lost.
    fields = user.split(".")
    if len(fields) == 4 and fields[2] == "" and fields[3] != "":
        meeting_id, passcode, host_key = fields[0], fields[1], fields[3]
    elif len(fields) == 2 and fields[1] != "":
        meeting_id, passcode, host_key = fields[0], fields[1], ""
    elif len(fields) == 1:
        meeting_id, passcode, host_key = fields[0], "", ""
    else:
        raise DestinationError(
            "A Zoom address carries a meeting ID, an optional passcode and "
            "an optional host key, as 12345678901.6789..123456@"
            f"{ZOOM_CRC_DOMAIN}.")

    return {
        "meeting_id": _digits(meeting_id, "Meeting ID", min_len=8,
                              max_len=12),
        "passcode": _digits(passcode, "Passcode", required=False,
                            max_len=16),
        "host_key": _digits(host_key, "Host key", required=False,
                            exact_len=6),
        "domain": domain,
    }


def classify(destination):
    """KIND_EXTERNAL for a known third-party bridge domain, KIND_VMR otherwise."""
    domain = (destination or "").rsplit("@", 1)[-1].strip().lower()
    domain = domain.split(":", 1)[0]          # tolerate a :port suffix
    for known in EXTERNAL_DOMAINS:
        if domain == known or domain.endswith("." + known):
            return KIND_EXTERNAL
    return KIND_VMR


def is_external(kind):
    return kind == KIND_EXTERNAL


def canonical_destination(destination):
    """The comparable form of a dial string; never raises. Zoom round-trips the
    parser; others lose scheme and port, and only the domain is lowercased."""
    text = destination.strip() if isinstance(destination, str) else ""
    if not text:
        return ""

    try:
        return build_zoom_crc(**parse_zoom_crc(text))
    except DestinationError:
        pass                    # not a CRC address; fall through

    if text.lower().startswith("sip:"):
        text = text[4:].strip()
    if "@" not in text:
        # A bare alias is compared exactly, as `destination_keys` does.
        return text
    user, host = text.rsplit("@", 1)
    return f"{user.strip()}@{host.strip().lower().split(':', 1)[0]}"


def mask_zoom_host_key(text):
    """Keep the meeting/passcode diagnostic, hiding the privileged CRC key.

    Used for codec dial error text only. Display labels (`describe`) show
    the key in full. Also handles regional CRC domains and port suffixes.
    Do not use this presentation form for dialling.
    """
    return re.sub(r"(\b[\d -]+\.[^@\s.]*\.\.)[^@\s]+"
                  r"(@(?:[a-z0-9-]+\.)*zoomcrc\.com\b)",
                  r"\1[hidden]\2", text, flags=re.IGNORECASE)


def describe(destination, kind=None):
    """A short human label for logs and the UI, including the full Zoom user
    part: passcode and host key are shown (#291, kept by the operator 2026-12-03)."""
    kind = kind or classify(destination)
    if kind != KIND_EXTERNAL:
        return f"VMR {destination}"
    if destination.lower().endswith("@" + ZOOM_CRC_DOMAIN):
        return f"Zoom meeting {destination.rsplit('@', 1)[0]}"
    return f"external {destination}"


def registry_row(lookup, dest_id):
    """The registry row for an id, accepting the id as int or numeric string."""
    if dest_id is None or not lookup:
        return None
    row = lookup.get(dest_id)
    if row is not None:
        return row
    try:
        return lookup.get(int(dest_id))
    except (TypeError, ValueError):
        return None


def resolve_series_destination(series, lookup):
    """What a series' rooms dial: `(destination, kind, needs_vmr)`; never raises.
    VMR and bridged: (alias, vmr, True). Direct: (row destination, external,
    False), or ("", external, False) when the registry row is missing."""
    kind = series.get("destination_kind") or KIND_VMR
    alias = series.get("vmr_alias") or ""

    if kind != KIND_EXTERNAL:
        return alias, KIND_VMR, True

    if (series.get("external_mode") or MODE_DIRECT) == MODE_BRIDGED:
        return alias, KIND_VMR, True

    row = registry_row(lookup, series.get("external_destination_id"))
    if row is None:
        return "", KIND_EXTERNAL, False
    # Always KIND_EXTERNAL, never row["kind"]: any other value would turn
    # Pexip-only behaviour on for a bridge that is not ours.
    return (row.get("destination") or ""), KIND_EXTERNAL, False


def destination_keys(series):
    """Everything this series occupies as `vmr:` / `ext:` keys (bridged: both).
    A row that occupies nothing yields the empty set, never an empty key."""
    keys = set()
    kind = series.get("destination_kind") or KIND_VMR
    external = kind == KIND_EXTERNAL

    if external:
        dest_id = series.get("external_destination_id")
        if dest_id is not None and dest_id != "":
            # Normalize so 7 and "7" give the same key.
            with contextlib.suppress(TypeError, ValueError):
                dest_id = int(dest_id)
            keys.add(f"ext:{dest_id}")
        # No id: the class dials nothing, so it blocks nothing.

    # Gated on a non-blank alias, not on kind or mode, matching what
    # materialize provisions. Not stripped: aliases compare exactly.
    alias = series.get("vmr_alias")
    if alias:
        keys.add(f"vmr:{alias}")

    return keys


def _domain(destination):
    domain = (destination or "").rsplit("@", 1)[-1].strip().lower()
    return domain.split(":", 1)[0]          # tolerate a :port suffix


def _in_domain(domain, known):
    return domain == known or domain.endswith("." + known)


def _precedence(types):
    """Configured types that match by name, then the rest, each in config
    order: a partner named in the room beats one inferred from a domain."""
    return ([t for t in types if t.name_pattern is not None]
            + [t for t in types if t.name_pattern is None])


def _far_end_type(name, destination, types=()):
    """One far end's connection type: a configured name match, then a
    configured domain, then a Zoom CRC."""
    ordered = _precedence(types)
    for conn in ordered:
        if conn.name_pattern is not None and conn.name_pattern.search(name or ""):
            return conn.key
    domain = _domain(destination)
    for conn in ordered:
        if any(_in_domain(domain, known) for known in conn.domains):
            return conn.key
    if _in_domain(domain, ZOOM_CRC_DOMAIN):
        return CONN_ZOOM
    return CONN_OTHER


def connection_type(series, lookup, types=()):
    """Which schedule-view filter a class falls under, derived from its far ends.

    No far end is CONN_LOCAL; otherwise the first configured type found
    (`types` is config.connection_types, name-matched types first), then
    CONN_ZOOM, wins.
    """
    far_ends = []
    if (series.get("destination_kind") or KIND_VMR) == KIND_EXTERNAL:
        row = registry_row(lookup, series.get("external_destination_id"))
        if row is None:
            return CONN_OTHER
        far_ends.append((row.get("name"), row.get("destination")))
    sites = series.get("external_sites")
    if isinstance(sites, str):
        try:
            sites = json.loads(sites)
        except ValueError:
            sites = None
    for site in sites or []:
        if isinstance(site, dict):
            far_ends.append((site.get("site"), site.get("destination")))
    if not far_ends:
        return CONN_LOCAL
    found = {_far_end_type(name, dest, types) for name, dest in far_ends}
    for conn in [t.key for t in _precedence(types)] + [CONN_ZOOM]:
        if conn in found:
            return conn
    return CONN_OTHER


def next_free_alias(taken, base):
    """The lowest numeric alias at or above `base` not in `taken`."""
    candidate = int(base)
    taken = {str(t) for t in taken}
    while str(candidate) in taken:
        candidate += 1
    return str(candidate)
